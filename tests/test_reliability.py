"""Reliability: `stuck` vs `done`, broken setup, fresh clone, regressions undone, browser never silent,
resume after a restart, whole UI rules, issues polled in the background."""

import json
import sys
import threading
import time

import pytest

from factory import repo as R
from factory.__main__ import main
from factory.agents import FakeAgents
from factory.clock import Clock
from factory.config import Config
from factory.floor import Floor
from factory.issues import IssueWatcher
from factory.pipeline import Inputs, Pipeline
from factory.runner import CommandResult, new_failures, setup_problems
from factory.state import State
from factory.vcs import PushFlow
from tests.test_e2e_fake import git, make_repo, make_responses
from tests.test_floor import Recorder

PY = f'"{sys.executable}"'


def run_main(tmp_path, repo, extra=()):
    req = tmp_path / "req.md"
    req.write_text("Add subtract, multiply and divide to calc.py")
    return main(["--repo", str(repo), "--requirement", str(req), "--minutes", "60", *extra])


# ------------------------------------------------------------ 1. stuck, not done
def test_floor_stuck_sends_blocked_and_never_done():
    rec = Recorder()
    try:
        f = Floor(rec.url, "tok", log=lambda m: None, interval_s=600)
        f.start()
        f.stuck("crashed")
        f.done("should be ignored after stuck")
    finally:
        rec.close()
    assert "done" not in rec.types()
    last = rec.events[-1]
    assert last["type"] == "heartbeat" and last["status"] == "blocked" and "STUCK: crashed" in last["now"]


def test_crashed_run_says_stuck_not_done(tmp_path, monkeypatch):
    rec = Recorder()
    monkeypatch.setenv("FACTORY_TOKEN", "ft")
    try:
        repo = make_repo(tmp_path)
        (repo / "calc.py").write_text("dirty")  # preflight refuses a dirty tree: the run stops early
        assert run_main(tmp_path, repo, ["--fake-agents", str(make_responses(tmp_path)),
                                         "--floor-url", rec.url]) == 0
    finally:
        rec.close()
    assert "done" not in rec.types()
    assert rec.events[-1]["status"] == "blocked" and "STUCK" in rec.events[-1]["now"]


def test_clean_run_still_says_done(tmp_path, monkeypatch):
    rec = Recorder()
    monkeypatch.setenv("FACTORY_TOKEN", "ft")
    try:
        repo = make_repo(tmp_path)
        run_main(tmp_path, repo, ["--fake-agents", str(make_responses(tmp_path)), "--floor-url", rec.url])
    finally:
        rec.close()
    assert rec.types().count("done") == 1
    fc = json.loads((repo / ".factory" / "fresh_clone.json").read_text())
    assert fc["problems"] == [] and fc["commands"]["test_all"]["exit_code"] == 0
    assert "## Checks run by the factory itself" in (repo / "FACTORY.md").read_text()


# ------------------------------------------------------------- 2. bot, not you
def test_toml_accepts_push_mode(tmp_path):
    f = tmp_path / "f.toml"
    f.write_text('[pr]\nmode = "push"\n')
    assert Config.load(f).pr.mode == "push"


# ------------------------------------------------- 4. existing tests must not break
def cr(code, output="", failed=None):
    return CommandResult("t", code, 1.0, output, failed or [])


def test_setup_problems_detects_a_broken_environment_only():
    ok = {"install": {"command": "npm ci", "exit_code": 0}, "test_all": {"command": "t", "exit_code": 0}}
    assert setup_problems(ok) == []
    red = {"test_all": {"command": "t", "exit_code": 1, "output": "FAILED tests/a.py::t - assert 1 == 2"}}
    assert setup_problems(red) == []  # a genuinely red suite is a usable baseline
    db = {"test_all": {"command": "t", "exit_code": 1, "output": "Error: connect ECONNREFUSED 127.0.0.1:5432"}}
    assert "environment" in setup_problems(db)[0]
    bad = {"install": {"command": "pnpm i", "exit_code": 1, "output": "boom"}}
    assert "install" in setup_problems(bad)[0]


def test_new_failures_compares_counts_when_names_are_unknown():
    base = {"exit_code": 1, "failed_tests": [], "output": "3 failed, 40 passed in 2s"}
    assert new_failures(base, cr(1, "5 failed, 38 passed in 2s"))[0] is True
    assert new_failures(base, cr(1, "3 failed, 40 passed in 2s"))[0] is False


def test_broken_setup_stops_the_run(tmp_path):
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    scout = json.loads((responses / "scout.json").read_text())
    scout["commands"]["install"] = f'{PY} -c "import sys; sys.exit(3)"'
    (responses / "scout.json").write_text(json.dumps(scout))
    run_main(tmp_path, repo, ["--fake-agents", str(responses)])
    problems = json.loads((repo / ".factory" / "setup_problems.json").read_text())
    assert "install" in problems[0]
    assert not (repo / ".factory" / "plan.json").exists()  # nothing was built on a broken start


def make_pipeline(tmp_path, repo=None, **kw):
    repo = repo or make_repo(tmp_path)
    state = State(repo)
    R.exclude_factory_dir(repo)
    cfg = Config.load(None)
    R.set_identity(repo, cfg.git_name, cfg.git_email)
    responses = tmp_path / "responses"
    agents = FakeAgents(repo, responses if responses.exists() else make_responses(tmp_path), state)
    pl = Pipeline(repo, Inputs(requirement="x"), cfg, agents, state, Clock(60, 1, 1), issues=False, **kw)
    return pl, repo


def test_a_task_that_breaks_the_existing_tests_is_undone(tmp_path):
    pl, repo = make_pipeline(tmp_path)
    pl.preflight()
    pl.profile = {"commands": {"test_all": f"{PY} -m pytest -q -p no:cacheprovider"}}
    pl.baseline = {"test_all": {"command": "t", "exit_code": 0, "failed_tests": [], "output": ""}}
    flow = pl.flow
    start = flow.start("feat/t9-break")
    (repo / "calc.py").write_text("def add(a, b):\n    return 0\n")  # breaks tests/test_add.py
    R.commit_all(repo, "feat(T9): break add")
    done = flow.deliver("feat/t9-break", "feat(T9): break add", "", "")
    pl.plan = {"requirement_points": [], "assumptions": [], "tasks": [
        {"id": "T9", "title": "break add", "status": "done", "commit": done.merge_sha, "files": [],
         "test_files": [], "covers": [], "acceptance_criteria": [], "depends_on": []}]}
    pl.final_tests = pl.final_tests or __import__("factory.runner", fromlist=["run"]).run(
        pl.profile["commands"]["test_all"], repo, 120)
    assert not pl.final_tests.ok
    pl.undo_regressions()
    assert pl.final_tests.ok
    assert pl.plan["tasks"][0]["status"] == "blocked" and pl.reverted == ["T9"]
    assert "return a + b" in (repo / "calc.py").read_text()
    assert git(repo, "log", "-1", "--format=%an", "main").strip() == "Software Factory Bot"
    assert start  # branch started from main


def test_stuck_when_final_tests_are_worse(tmp_path):
    pl, _ = make_pipeline(tmp_path)
    pl.completed = True
    pl.plan = {"tasks": [{"id": "T1", "status": "done"}]}
    pl.baseline = {"test_all": {"command": "t", "exit_code": 0}}
    pl.final_tests = cr(1, "FAILED tests/a.py::x", ["tests/a.py::x"])
    assert "worse" in pl.stuck_reason()
    pl.final_tests = cr(0)
    assert pl.stuck_reason() == ""
    pl.fresh_clone = {"problems": ["install fails"]}
    assert "clean clone" in pl.stuck_reason()


# ----------------------------------------------------------- 3. stranger's clone
def test_fresh_clone_catches_what_the_working_folder_hides(tmp_path):
    repo = make_repo(tmp_path)
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\nsecret_data.py\n")
    (repo / "tests" / "test_hidden.py").write_text("from secret_data import X\n\n\ndef test_x():\n    assert X == 1\n")
    (repo / "secret_data.py").write_text("X = 1\n")  # exists here, never committed: a stranger lacks it
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tests rely on an ignored file")
    pl, _ = make_pipeline(tmp_path, repo)
    pl.preflight()
    pl.profile = {"commands": {"test_all": f"{PY} -m pytest -q -p no:cacheprovider"}}
    pl.baseline = {"test_all": {"command": "t", "exit_code": 0, "failed_tests": [], "output": ""}}
    pl.verify_fresh_clone()
    assert pl.fresh_clone["problems"], pl.fresh_clone
    pl.completed = True
    pl.plan = {"tasks": [{"id": "T1", "status": "done"}]}
    assert "clean clone" in pl.stuck_reason()


# ------------------------------------------------------ 5. browser never silent
def test_browser_skip_is_loud_and_recorded(tmp_path):
    pl, repo = make_pipeline(tmp_path)
    pl.profile = {"commands": {"serve": "", "web_url": ""}}
    pl.setup_browser()
    assert pl.browser is None and pl.browser_status.startswith("SKIPPED")
    saved = json.loads((repo / ".factory" / "browser.json").read_text())
    assert saved["enabled"] is False and saved["reason"]
    assert "WARNING: BROWSER CHECKS ARE OFF" in (repo / ".factory" / "run.log").read_text()
    pl.browser_click_through()
    assert pl.browser_final.startswith("NOT RUN")
    assert "NOT RUN" in pl.checks_section()


def test_serve_command_is_guessed_from_package_json(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"dev": "vite --port 4000"}}))
    assert R.guess_serve(tmp_path) == ("npm run dev", "http://localhost:4000")
    (tmp_path / "pnpm-lock.yaml").write_text("")
    assert R.guess_serve(tmp_path)[0] == "pnpm run dev"
    empty = tmp_path / "x"
    empty.mkdir()
    assert R.guess_serve(empty) == ("", "")


# ------------------------------------------------------------------- 6. resume
def test_restart_carries_on_instead_of_redoing_finished_tasks(tmp_path):
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    run_main(tmp_path, repo, ["--fake-agents", str(responses)])
    plan = json.loads((repo / ".factory" / "plan.json").read_text())
    done_before = {t["id"]: t["commit"] for t in plan["tasks"] if t["status"] == "done"}
    merges_before = git(repo, "log", "--merges", "--format=%H", "main").split()
    assert done_before

    # Second start: only the final reviewer and reporter answer; a scout/planner/builder call would fail.
    second = tmp_path / "second"
    second.mkdir()
    for name in ("review_final.json", "reporter.md"):
        (second / name).write_text((responses / name).read_text())
    run_main(tmp_path, repo, ["--fake-agents", str(second)])

    plan2 = json.loads((repo / ".factory" / "plan.json").read_text())
    assert {t["id"]: t["commit"] for t in plan2["tasks"] if t["status"] == "done"} == done_before
    log = (repo / ".factory" / "run.log").read_text()
    assert "RESUMING the earlier run" in log
    new_merges = git(repo, "log", "--merges", "--format=%s", "main").splitlines()[: -len(merges_before)]
    assert all("feat/" not in m for m in new_merges)  # nothing was built twice


def test_fresh_flag_ignores_saved_state(tmp_path):
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    run_main(tmp_path, repo, ["--fake-agents", str(responses)])
    pl, _ = make_pipeline(tmp_path, repo, fresh=True)
    pl.try_resume()
    assert not pl.resumed


def test_resume_skipped_for_a_different_requirement(tmp_path):
    repo = make_repo(tmp_path)
    run_main(tmp_path, repo, ["--fake-agents", str(make_responses(tmp_path))])
    pl, _ = make_pipeline(tmp_path, repo)  # requirement "x" differs from the saved one
    pl.try_resume()
    assert not pl.resumed


# ------------------------------------------------------- 7. whole design rules
def test_ui_rules_are_given_whole(tmp_path):
    d = tmp_path / "node_modules" / "@acme" / "ui" / "agents"
    d.mkdir(parents=True)
    body = "RULE-START\n" + "x" * 40_000 + "\nRULE-LAST-LINE"
    (d / "llms.txt").write_text(body)
    out = R.ui_rules(tmp_path)
    assert "RULE-START" in out and "RULE-LAST-LINE" in out and "[trimmed" not in out


def test_fixer_prompt_carries_the_ui_rules():
    from factory import prompts
    assert "UI_RULES" in prompts.placeholders("fixer")


# ------------------------------------------------ 8. new tasks checked more often
def test_background_poller_queues_issues_while_busy():
    issues = [{"number": 1, "title": "a", "body": "", "labels": []}]
    calls = []

    def gh(*args):
        calls.append(args)
        return json.dumps(issues)

    w = IssueWatcher(None, log=lambda m: None, gh=gh)
    got = []
    w.start_polling(0.05, lambda fresh: got.extend(i["number"] for i in fresh))
    deadline = time.monotonic() + 5
    while not got and time.monotonic() < deadline:
        time.sleep(0.05)
    w.stop_polling()
    assert got == [1] and w.pending() == 1  # found and acknowledged, not yet handed to the replanner
    assert [i["number"] for i in w.new_issues()] == [1]  # the build loop takes it at the next safe point
    assert w.new_issues() == [] and w.pending() == 0
    assert threading.active_count() >= 1
