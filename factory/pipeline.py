"""The factory: discover -> plan -> build loop (with replans) -> final check -> report."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from . import plan as P
from . import repo as R
from . import report_page
from . import secrets_guard
from .agents import AgentError
from .browser import Browser, BrowserError
from .clock import Clock
from .config import Config
from .floor import STAGES, Floor, https_repo_url
from .human import Human
from .issues import IssueWatcher, as_change_request
from .runner import CommandResult, new_failures, parse_counts, run, setup_problems
from .state import State
from .vcs import DeliveryError, LocalFlow, PushFlow, branch_name, make_flow

LOGS_DIR = "factory-logs"  # committed copy of .factory/: the run's trail for the judges


class AgentRunner(Protocol):
    def run(self, role: str, values: dict[str, object]) -> object: ...


@dataclass
class Inputs:
    requirement: str
    standards: str = ""
    report_format: str = ""
    change_request_file: Path | None = None
    watch_minutes: float = 0.0  # after the work is delivered, keep polling GitHub issues this long


class TaskFailed(Exception):
    pass


class SetupBroken(RuntimeError):
    """The starting point (install, database, ...) is broken, so no later check can be trusted."""


def _force_remove(func, path, _exc) -> None:  # Windows: git leaves read-only files
    os.chmod(path, stat.S_IWRITE)
    func(path)


class Pipeline:
    def __init__(self, repo: Path, inputs: Inputs, config: Config, agents: AgentRunner,
                 state: State, clock: Clock, floor: Floor | None = None,
                 issues: IssueWatcher | None | bool = True, human: Human | None = None,
                 issues_remote: str = "origin", pages: bool = True, gh=None, fresh: bool = False):
        self.repo = repo
        self.inp = inputs
        self.cfg = config
        self.agents = agents
        self.state = state
        self.clock = clock
        self.profile: dict = {}
        self.baseline: dict = {}
        self.plan: dict = {"requirement_points": [], "tasks": [], "assumptions": []}
        self.coverage: list = []
        self.final_tests: CommandResult | None = None
        self.change_request = ""
        self._cr_hash = ""
        self.base_sha = ""
        self.flow: LocalFlow | None = None
        self.current_branch = ""  # feature branch being worked on, if any
        self.floor = floor or Floor(log=state.log)  # disabled unless given
        self.stopped = ""  # why the run stopped early, if it did
        self.models_down = False  # every model failing: shown as `blocked` on the floor
        # True = find GitHub issues from the origin remote; False = off; or a ready watcher (tests).
        self._issues_arg = issues
        self.issues: IssueWatcher | None = None
        self.issue_tasks: dict[int, list[str]] = {}  # issue number -> tasks planned for it
        self.issues_closed: set[int] = set()
        self.human = human or Human(self.floor, state, timeout_s=config.human_timeout_s,
                                    enabled=config.ask_human)
        self.ui_rules = ""  # agent rules shipped inside UI library packages, found after install
        self.issues_remote = issues_remote  # remote whose GitHub issues are the new stories
        self.pages = pages  # publish docs/report/ with GitHub Pages when the repo is on GitHub
        self.page_url = ""
        self._gh = gh  # injectable `gh` for tests
        self.fresh = fresh  # True = ignore the saved state of an earlier run in this repo
        self.resumed = False  # True = carried on from .factory/ of an earlier run
        self.req_hash = hashlib.sha256(inputs.requirement.encode()).hexdigest()
        self.completed = False  # the pipeline ran to its end (not crashed, not interrupted)
        self.browser: Browser | None = None
        self.browser_status = ""  # what the browser checks are doing; never left empty after discover
        self.browser_final = ""  # result of the factory's own click-through at the end
        self.fresh_clone: dict | None = None  # result of the clean download-and-run check
        self._saved_issues_seen: set[int] = set()
        self.reverted: list[str] = []  # tasks undone because they made the tests worse

    # ------------------------------------------------------------------ run
    def run(self) -> Path:
        self.floor.start(STAGES)
        report = self.state.dir / "FACTORY.md"
        try:
            try:
                self.try_resume()
                self.preflight()
                self.discover()
                self.make_plan()
                self.build_loop()
                self.final_check()
            except Exception as e:  # always leave a report behind
                self.stopped = f"{type(e).__name__}: {e}"
                self.floor.set(status="blocked", now=f"stopped early: {self.stopped}")
                self.state.log(f"run stopped early: {self.stopped}", milestone=True)
                self.cleanup_after_crash()
            report = self.write_report()
            if not self.stopped:
                try:
                    report = self.watch_for_issues() or report
                except Exception as e:
                    self.state.log(f"issue watch stopped: {type(e).__name__}: {e}", milestone=True)
            self.completed = True
            self.save_resume("complete")
        finally:
            self.stop_servers()
            if self.issues:
                self.issues.stop_polling()
            # `done` only when the work really finished; otherwise `stuck` (a last `blocked` heartbeat).
            # The organisers take the finish time from the first `done`, so a wrong one cannot be undone.
            try:
                problem = self.stuck_reason()
            except Exception as e:
                problem = f"{type(e).__name__} while checking the result: {e}"
            if problem:
                self.state.log(f"NOT DONE: {problem}", milestone=True)
                self.floor.stuck(problem)
            else:
                try:
                    message = self.done_message()
                except Exception as e:
                    message = f"finished ({type(e).__name__} while summarising)"
                self.floor.done(message)
        return report

    def stuck_reason(self) -> str:
        """Empty when the work is really finished; otherwise why the factory must not say `done`."""
        if self.stopped:
            return f"stopped early: {self.stopped}"[:180]
        if not self.completed:
            return "the run was interrupted before it finished"
        tasks = self.plan.get("tasks", [])
        if not tasks:
            return "no tasks were planned"
        if P.count(self.plan, "done") == 0:
            return f"no task could be merged ({P.count(self.plan, 'blocked')} blocked)"
        if self.final_tests and self.final_tests.command:
            regressed, names = new_failures(self.baseline.get("test_all"), self.final_tests)
            if regressed:
                return f"the final test run is worse than before the run: {', '.join(names[:3])}"[:180]
        if self.fresh_clone and self.fresh_clone.get("problems"):
            return f"a clean clone does not install/build/test: {self.fresh_clone['problems'][0]}"[:180]
        return ""

    # --------------------------------------------------------------- resume
    def save_resume(self, phase: str = "running") -> None:
        """What a restart needs besides plan.json, repo_profile.json and baseline.json."""
        try:
            self.state.save_json("resume.json", {
                "phase": phase, "req_hash": self.req_hash, "requirement": self.inp.requirement,
                "change_request": self.change_request, "cr_hash": self._cr_hash, "base_sha": self.base_sha,
                "issue_tasks": {str(k): v for k, v in self.issue_tasks.items()},
                "issues_seen": sorted(self.issues.seen | {i["number"] for i in self.issues._queue}) if self.issues else [],
                "issues_closed": sorted(self.issues_closed), "coverage": self.coverage,
                "reverted": self.reverted,
            })
        except Exception as e:
            self.state.log(f"could not save resume state: {e}")

    def try_resume(self) -> None:
        """A restart carries on from .factory/: finished tasks stay finished, discovery is not repeated."""
        if self.fresh:
            self.state.log("--fresh: ignoring the saved state of an earlier run")
            return
        saved = self.state.load_json("resume.json")
        plan = self.state.load_json("plan.json")
        profile = self.state.load_json("repo_profile.json")
        baseline = self.state.load_json("baseline.json")
        if not (saved and plan and plan.get("tasks") and profile and baseline):
            return
        if saved.get("req_hash") != self.req_hash:
            self.state.log("a saved run exists but for a different requirement; starting fresh", milestone=True)
            return
        for t in plan["tasks"]:
            if t.get("status") not in ("done", "blocked"):  # todo, half-done, deferred for time: try again
                t["status"] = "todo"
                t.pop("deferred_reason", None)
        self.plan, self.profile, self.baseline = plan, profile, baseline
        self.inp.requirement = saved.get("requirement") or self.inp.requirement
        self.change_request = saved.get("change_request", "")
        self._cr_hash = saved.get("cr_hash", "")
        self.base_sha = saved.get("base_sha", "")
        self.issue_tasks = {int(k): v for k, v in (saved.get("issue_tasks") or {}).items()}
        self.issues_closed = set(saved.get("issues_closed") or [])
        self.coverage = saved.get("coverage") or []
        self.reverted = saved.get("reverted") or []
        self._saved_issues_seen = set(saved.get("issues_seen") or [])
        self.state.restore()
        self.resumed = True
        done = P.count(plan, "done")
        self.state.log(f"RESUMING the earlier run: {done}/{len(plan['tasks'])} tasks already merged, "
                       "scout/baseline/plan are not repeated", milestone=True)

    def cleanup_after_crash(self) -> None:
        """Don't leave half-done task changes or branches behind."""
        if not self.flow:
            return
        try:
            if self.current_branch:
                self.flow.abandon(self.current_branch, R.head(self.repo))
            else:
                R.reset_to(self.repo, R.head(self.repo))
        except Exception as ge:
            self.state.log(f"cleanup failed: {ge}")

    def stage(self, name: str, now: str) -> None:
        self.state.log(f"stage {name}: {now}")
        self.floor.set(stage=name, now=now)

    def _agent(self, role: str, values: dict[str, object]):
        """Every agent call goes through here, so the floor knows when agents are busy."""
        self.floor.agent_started()
        try:
            out = self.agents.run(role, values)
        except AgentError as e:
            if "all models failed" in str(e):
                self.models_down = True
                self.floor.set(status="blocked", now=f"{role}: every model failing ({str(e)[:120]})")
            raise
        finally:
            self.floor.agent_finished()
        if self.models_down and not self.stopped:
            self.models_down = False
            self.floor.set(status="working")
        return out

    def report_tests(self, res: CommandResult | None) -> None:
        if res is None or not res.command:
            return
        passed, failed = parse_counts(res.output)
        if passed is None and failed is None and res.failed_tests:
            failed = len(res.failed_tests)
        self.floor.tests(passed, failed)

    # ------------------------------------------------------------ preflight
    def preflight(self) -> None:
        self.stage("preflight", "Preflight: checking the repo, git identity and delivery mode")
        if self.resumed:  # a crash can leave half a task behind: discard it, finished work is committed
            R.reset_to(self.repo, R.head(self.repo))
        if not R.is_clean(self.repo):
            raise RuntimeError("Working tree is not clean; commit or stash your changes first.")
        secrets_guard.exclude_secret_files(self.repo)  # .env, keys: never staged by `git add -A`
        self.flow = make_flow(self.repo, self.cfg.pr, self.state.dir / "prs", log=self.state.log)
        self.flow.sync_base()
        self.base_sha = self.base_sha if self.resumed and self.base_sha else R.head(self.repo)
        self.state.save_json("run.json", {"base_branch": self.flow.base, "base_sha": self.base_sha,
                                          "delivery": self.flow.name})
        if self.flow.name == "github":
            self.state.log("WARNING: delivery mode 'github' merges pull requests through the logged-in GitHub "
                           "account, so merges show that person. Use pr.mode = push (the default with a remote) "
                           "when only the factory may save work.", milestone=True)
        self.state.log(f"preflight ok: {self.flow.name} PR flow into '{self.flow.base}' "
                       f"from {self.base_sha[:8]}", milestone=True)
        self.record_environment()
        repo_url = https_repo_url(R.git(self.repo, "remote", "get-url", "origin", check=False))
        if repo_url:
            self.floor.add_link("repo", repo_url)
        if self._issues_arg is True:
            self.issues = (IssueWatcher.for_repo(self.repo, self.state.log) if self.issues_remote == "origin"
                           else IssueWatcher.for_repo(self.repo, self.state.log, remote=self.issues_remote))
        elif isinstance(self._issues_arg, IssueWatcher):
            self.issues = self._issues_arg
        if self.issues and self.resumed:
            self.issues.seen |= self._saved_issues_seen  # new ones are planned by the build loop
            existing = []
        elif self.issues:
            existing = self.issues.new_issues()
        if self.issues:
            if existing:
                self.inp.requirement += ("\n\n## GitHub issues already open (part of this work)\n\n"
                                         + as_change_request(existing))
                self.state.save_text("requirement_with_issues.md", self.inp.requirement)
                for i in existing:
                    self.issue_tasks[i["number"]] = []
                    self.issues.comment(i["number"], "The software factory picked this up as part of the main "
                                        "requirement. Progress: `factory-logs/plan.json` on the base branch.")
            self.state.log(f"issues: watching GitHub issues ({len(existing)} open at start)", milestone=True)
            self.issues.start_polling(self.cfg.issue_poll_s, self.on_new_issues)

    def record_environment(self) -> None:
        """Tool versions for the trail; warnings for what the JS stack needs. Never fails the run."""
        tools = {"node": "node -v", "pnpm": "pnpm -v", "docker": "docker --version", "git": "git --version"}
        env = {}
        for name, cmd in tools.items():
            try:
                res = run(cmd, self.repo, 30)
                env[name] = res.output.strip().splitlines()[-1] if res.ok and res.output.strip() else "missing"
            except Exception:
                env[name] = "missing"
        self.state.save_json("environment.json", env)
        self.state.log(f"environment: {env}")
        if (self.repo / "package.json").exists():
            major = env["node"].lstrip("v").split(".")[0]
            if not major.isdigit() or int(major) < 22:
                self.state.log(f"WARNING: Node 22+ expected, found {env['node']}", milestone=True)
            if (self.repo / "pnpm-lock.yaml").exists() and env["pnpm"] == "missing":
                self.state.log("WARNING: the repo uses pnpm but pnpm is not installed", milestone=True)

    # ------------------------------------------------------------- discover
    def on_new_issues(self, fresh: list[dict]) -> None:
        """Called from the issue poller thread: a new issue turned up while the factory was busy."""
        nums = ", ".join(f"#{i['number']}" for i in fresh)
        self.state.log(f"issues: new {nums} found while working; queued for the next safe point", milestone=True)
        self.floor.set(now=f"new GitHub issue {nums} queued: planned right after the current step")
        if self.issues:
            for i in fresh:
                self.issues.comment(i["number"], "Seen by the software factory. It is queued and will be planned "
                                    "at the next safe point (when the current step is merged).")

    def discover(self) -> None:
        if self.resumed:
            self.stage("scout", "Resuming: scout and baseline from the earlier run are reused")
            self.after_baseline()
            return
        self.state.log("phase 1: discover", milestone=True)
        self.stage("scout", "Scout: finding the stack and the build/test commands")
        profile = self._agent("scout", {
            "FILE_TREE": R.file_tree(self.repo),
            "STACK_HINTS": R.stack_hints(self.repo),
            "KEY_FILES": R.key_files(self.repo),
            "REQUIREMENT": self.inp.requirement,
        })
        cmds = profile["commands"]
        if cmds.get("test_one") and not any(ph in cmds["test_one"] for ph in ("{file}", "{pkg_file}")):
            self.state.log(f"test_one has no {{file}}/{{pkg_file}} placeholder, ignoring it: {cmds['test_one']}")
            cmds["test_one"] = ""
        self.profile = profile
        self.state.save_json("repo_profile.json", profile)
        self.state.add_assumptions("scout", profile.get("assumptions"))

        t = self.cfg.command_timeout_s
        self.stage("baseline", "Baseline: running install, build, lint and tests before any change")
        for name in ("install", "db_setup", "build", "typecheck", "lint", "test_all"):
            res = run(cmds.get(name, ""), self.repo, t)
            self.baseline[name] = res.to_dict()
            self.state.log(f"baseline {name}: {res.summary()}")
            if name == "test_all":
                self.report_tests(res)
        self.state.save_json("baseline.json", self.baseline)
        self.after_baseline()
        self.check_setup()

    def check_setup(self) -> None:
        """A broken starting point (install fails, database not running) makes every later "no new failures"
        check meaningless: the tests are already failing, so breakage looks normal. Stop and say so."""
        problems = setup_problems(self.baseline)
        if not problems:
            return
        self.state.save_json("setup_problems.json", problems)
        banner = "SETUP IS BROKEN: " + " | ".join(problems)
        self.state.log("WARNING: " + banner, milestone=True)
        if self.cfg.stop_on_broken_setup:
            raise SetupBroken(banner[:600] + ". Fix the environment (start the database, install tools) and "
                              "restart: the factory resumes where it stopped.")
        self.state.log("stop_on_broken_setup is off: carrying on, but 'no new failures' checks are unreliable",
                       milestone=True)

    def after_baseline(self) -> None:
        self.setup_browser()
        self.ui_rules = R.ui_rules(self.repo)
        if self.ui_rules:
            self.state.save_text("ui_rules.md", self.ui_rules)
            self.state.log(f"found UI library rules for agents ({len(self.ui_rules)} chars, whole files); "
                           "every planner/builder/fixer/reviewer gets them", milestone=True)
        if self.resumed:
            return
        # Installs can create files (venvs, caches, lockfile updates) - keep them out of task commits.
        untracked = R.git(self.repo, "ls-files", "--others", "--exclude-standard", "--directory").splitlines()
        if untracked:
            R.exclude_paths(self.repo, untracked)
            self.state.log(f"excluded {len(untracked)} untracked paths created by install/build: {untracked[:10]}")
        if not R.is_clean(self.repo):
            # Tracked files changed by install (e.g. lockfiles): restore them; nothing lands on the
            # base branch except through a pull request.
            self.state.log("install/build changed tracked files; restoring them")
            R.reset_to(self.repo, R.head(self.repo))
        self.state.log("baseline recorded: " + self.baseline_summary(), milestone=True)

    def setup_browser(self) -> None:
        """Turn the real-browser check on. Never skipped silently: a skip is logged as a WARNING, shown on
        the floor, saved in .factory/browser.json and written into FACTORY.md."""
        cmds = self.profile.get("commands", {})
        serve, url = (cmds.get("serve") or "").strip(), (cmds.get("web_url") or "").strip()
        how = "scout"
        if not (serve and url.startswith("http")):
            g_serve, g_url = R.guess_serve(self.repo)
            if g_serve:
                serve, url, how = g_serve, g_url, "guessed from package.json"
        if not (serve and url.startswith("http")):
            return self.browser_skipped("the scout found no serve command / web URL and none could be guessed "
                                        "(if this project has no web UI, ignore this)")
        if importlib.util.find_spec("playwright") is None:
            return self.browser_skipped("Playwright is not installed "
                                        "(pip install playwright && python -m playwright install chromium)")
        self.browser = Browser(self.repo, [serve], url, self.state.dir / "screenshots", log=self.state.log)
        toolbox = getattr(getattr(self.agents, "agent", None), "toolbox", None)
        if toolbox is not None:
            toolbox.browser = self.browser
        self.browser_status = f"on: `{serve}` -> {url} ({how})"
        self.state.save_json("browser.json", {"enabled": True, "serve": serve, "url": url, "source": how,
                                              "agents_can_use_it": toolbox is not None})
        self.state.log(f"browser checks on: `{serve}` -> {url} ({how})", milestone=True)

    def browser_skipped(self, reason: str) -> None:
        self.browser = None
        self.browser_status = f"SKIPPED: {reason}"
        self.state.save_json("browser.json", {"enabled": False, "reason": reason})
        self.state.log(f"WARNING: BROWSER CHECKS ARE OFF: {reason}", milestone=True)
        self.floor.set(now=f"WARNING: browser checks off: {reason}")

    def stop_servers(self) -> None:
        toolbox = getattr(getattr(self.agents, "agent", None), "toolbox", None)
        browsers = [b for b in (self.browser, getattr(toolbox, "browser", None)) if b is not None]
        for b in {id(b): b for b in browsers}.values():
            try:
                b.stop()
            except Exception as e:
                self.state.log(f"could not stop the app servers: {e}")

    def baseline_summary(self) -> str:
        parts = []
        for name in ("install", "db_setup", "build", "typecheck", "lint", "test_all"):
            b = self.baseline.get(name) or {}
            if not b.get("command"):
                continue
            ok = "pass" if b.get("exit_code") == 0 else ("timeout" if b.get("timed_out") else "FAIL")
            parts.append(f"{name}={ok}")
        return ", ".join(parts) or "no commands"

    def baseline_failures(self) -> str:
        lines = []
        for name in ("build", "typecheck", "lint", "test_all"):
            b = self.baseline.get(name) or {}
            if b.get("command") and b.get("exit_code") != 0:
                tests = b.get("failed_tests") or []
                lines.append(f"{name} (`{b['command']}`) already failing"
                             + (": " + ", ".join(tests[:50]) if tests else "") )
                if not tests:
                    lines.append(R.tail_lines(b.get("output", ""), 30))
        return "\n".join(lines) or "(none: everything passed before we started)"

    # ----------------------------------------------------------------- plan
    def make_plan(self) -> None:
        if self.resumed:
            self.stage("plan", "Resuming: the saved plan is reused")
            self.save_plan()
            self.save_design()
            return
        self.state.log("phase 2: plan", milestone=True)
        self.stage("plan", "Planner: splitting the requirement into tasks")
        raw = self._agent("planner", self.planner_values())
        answered = self.ask_open_questions(raw.get("open_questions") or [])
        if answered:
            # A human changed a default: plan again with the answers as part of the requirement.
            self.inp.requirement += "\n\n## Clarifications from the product owner\n\n" + "\n".join(
                f"- Q: {q}\n  A: {a}" for q, a in answered)
            self.state.save_text("requirement_clarified.md", self.inp.requirement)
            self.stage("plan", "Planner: re-planning with the human's answers")
            try:
                raw = self._agent("planner", self.planner_values())
            except AgentError as e:
                self.state.log(f"re-plan with answers failed, keeping the first plan: {e}", milestone=True)
        raw.pop("open_questions", None)
        for t in raw.get("tasks", []):
            t["status"] = "todo"
        plan, notes = P.repair(raw, max_tasks=self.cfg.max_tasks)
        self.state.add_assumptions("planner", plan.get("assumptions"))
        self.state.add_assumptions("script", notes)
        if not plan["tasks"]:
            raise RuntimeError("Planner returned no tasks.")
        self.plan = plan
        self.save_plan()
        self.state.log(f"plan: {len(plan['requirement_points'])} requirement points, "
                       f"{len(plan['tasks'])} tasks", milestone=True)
        d = plan["design"]
        self.stage("design", f"Design: {len(d['api'])} endpoints, {len(d['data_model'])} data changes, "
                             f"{len(d['ui'])} UI parts; every task follows this contract")
        self.save_design()

    def save_design(self) -> None:
        self.state.save_text("design.md", P.design_md(self.plan))

    def planner_values(self) -> dict[str, object]:
        rel = [p for p in self.profile.get("relevant_files", []) if isinstance(p, str)]
        return {
            "REQUIREMENT": self.inp.requirement,
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "REPO_PROFILE": json.dumps(self.profile, indent=2),
            "RELEVANT_FILE_CONTENTS": R.files_contents(self.repo, rel[:15], self.cfg.max_prompt_file_chars),
            "BASELINE_FAILURES": self.baseline_failures(),
            "UI_RULES": self.ui_rules or "(none found)",
        }

    def ask_open_questions(self, questions: list) -> list[tuple[str, str]]:
        """Ask the planner's questions. Returns the ones a human answered (question, answer)."""
        answered = []
        for q in questions[:3]:
            if not isinstance(q, dict) or not str(q.get("question", "")).strip():
                continue
            default = str(q.get("default_answer", "")).strip() or "(planner's choice)"
            answer, by_human = self.human.ask(q["question"].strip(), default, str(q.get("why", "")).strip())
            if by_human and answer.strip().lower() not in (default.lower(), "ok", "yes", "default"):
                answered.append((q["question"].strip(), answer))
        return answered

    def save_plan(self) -> None:
        self.state.save_json("plan.json", self.plan)
        tasks = self.plan.get("tasks", [])
        self.floor.progress(sum(t.get("status") == "done" for t in tasks), len(tasks))
        self.save_resume("running")

    # ----------------------------------------------------------- build loop
    def build_loop(self) -> None:
        self.state.log("phase 3: build", milestone=True)
        while True:
            self.check_change_request()
            self.check_issues()
            task = P.next_runnable(self.plan)
            self.save_plan()
            if task is None:
                break
            if not self.clock.can_start_task():
                self.defer_remaining("Not enough time left before the deadline.")
                break
            started = time.monotonic()
            self.run_task(task)
            self.clock.record_task(time.monotonic() - started)
            self.save_plan()
            self.write_fallback_report()

    def defer_remaining(self, reason: str) -> None:
        for t in self.plan["tasks"]:
            if t["status"] == "todo":
                t["status"] = "deferred"
                t["deferred_reason"] = reason
        self.save_plan()
        self.state.log(f"deferred remaining tasks: {reason}", milestone=True)

    def run_task(self, task: dict) -> None:
        tid = task["id"]
        assert self.flow is not None
        branch = branch_name("feat", tid, task["title"])
        self.state.log(f"{tid} start: {task['title']} (branch {branch})", milestone=True)
        start_sha = self.flow.start(branch)
        self.current_branch = branch
        try:
            self.stage("build", f"{tid} build: {task['title']}")
            build = self._agent("builder", self.builder_values(task, feedback=""))
            self.state.add_assumptions(f"builder {tid}", build.get("assumptions"))
            outside = build.get("files_outside_plan", [])
            ensure_log = self.ensure_green(task, start_sha)

            self.stage("review", f"{tid} review: AI code review of the diff")
            review = self._agent("review_task", self.review_values(task, start_sha, outside))
            changes = review.get("required_changes", [])
            blocking = [c for c in changes if c.get("severity") == "blocking"]
            minor = [c for c in changes if c.get("severity") != "blocking"]
            title = f"feat({tid}): {task['title']}"
            refs = "".join(f"\nRefs {self.issue_ref(n)}" for n in task.get("issues", []))
            if R.commit_all(self.repo, f"{title}\n\nCovers: {', '.join(task.get('covers', []))}{refs}",
                            log=self.state.log) is None:
                raise TaskFailed("Builder made no changes.")

            round_note = ""
            if review.get("verdict") == "changes_requested" and blocking:
                self.state.log(f"{tid} review requested {len(blocking)} blocking changes")
                round_note = self.review_round(task, blocking)
            task["notes"] = [f"minor review note: {c['file']}: {c['change']}" for c in minor]

            body = self.pr_body(task, outside, ensure_log, start_sha, review, round_note)
            comment = self.review_comment(review, round_note)
            self.commit_logs(f"chore(factory): logs up to {tid}")
            self.stage("pull-request", f"{tid} deliver: {self.flow.name} merge of {branch}")
            done = self.flow.deliver(branch, title, body, comment)
            self.current_branch = ""
            task["status"] = "done"
            task["commit"] = done.merge_sha
            task["pr"] = done.pr_url
            self.state.log(f"{tid} merged: {done.pr_url} ({done.merge_sha[:8]})", milestone=True)
            self.save_plan()
            self.floor.add_link(f"pr-{tid}", done.pr_url)
            self.floor.artifact(f"{tid} merged: {task['title']}", done.pr_url)
            if self.issues:
                for n in task.get("issues", []):
                    self.issues.comment(n, f"{tid} ({task['title']}) is merged into `{self.flow.base}`: "
                                           f"{done.merge_sha[:10]}.")
        except (TaskFailed, AgentError, R.GitError, DeliveryError) as e:
            self.flow.abandon(branch, start_sha)
            self.current_branch = ""
            task["status"] = "blocked"
            task["blocked_reason"] = str(e)[:500]
            self.state.log(f"{tid} blocked: {task['blocked_reason']}", milestone=True)
            self.floor.set(now=f"{tid} blocked, moving on: {task['blocked_reason']}")
        finally:
            self.stop_servers()

    def commit_logs(self, message: str) -> None:
        """Copy .factory/ into factory-logs/ and commit only that folder. Never fails the run."""
        try:
            dest = self.repo / LOGS_DIR
            shutil.copytree(self.state.dir, dest, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("*.tmp"))
            n = secrets_guard.redact_tree(dest)
            if n:
                self.state.log(f"redacted secret values in {n} file(s) under {LOGS_DIR}/")
            R.git(self.repo, "add", "--", LOGS_DIR)
            R.commit_staged(self.repo, message, log=self.state.log)
        except Exception as e:
            self.state.log(f"could not commit {LOGS_DIR}/: {e}")

    def review_round(self, task: dict, blocking: list[dict]) -> str:
        """One round of review changes as a follow-up commit. Dropped if it breaks the checks."""
        sha = R.head(self.repo)
        feedback = "\n".join(f"- {c['file']}: {c['change']} (why: {c['why']})" for c in blocking)
        self.floor.set(now=f"{task['id']} review: applying {len(blocking)} blocking review changes")
        try:
            self._agent("builder", self.builder_values(task, feedback=feedback))
            self.ensure_green(task, sha)
        except (TaskFailed, AgentError) as e:
            R.reset_to(self.repo, sha)
            task.setdefault("notes", []).append(f"review changes not applied: {e}")
            self.state.log(f"{task['id']} review round failed, keeping pre-review commit: {e}")
            return f"Review round failed and was dropped: {e}"
        R.commit_all(self.repo, f"fix({task['id']}): address review feedback\n\n{feedback}", log=self.state.log)
        return "Blocking review points were addressed in a follow-up commit:\n" + feedback

    def pr_body(self, task: dict, outside: list, checks_log: list[str], start_sha: str,
                review: dict | None = None, round_note: str = "") -> str:
        files = R.git(self.repo, "diff", "--stat", start_sha, "HEAD")
        crit = "\n".join(f"- [x] {c}" for c in task.get("acceptance_criteria", []))
        out = "\n".join(f"- `{o.get('path')}`: {o.get('reason')}" for o in outside) or "None."
        checks = "\n".join(f"- {c}" for c in checks_log) or "- (no test commands available)"
        points = {p["id"]: p.get("text", "") for p in self.plan.get("requirement_points", []) if "id" in p}
        covers = "\n".join(f"- **{c}**: {points.get(c, '')}" for c in task.get("covers", [])) or "- (none listed)"
        refs = "".join(f"\nRefs {self.issue_ref(n)}" for n in task.get("issues", []))
        return secrets_guard.redact(
            f"## Summary\n{task.get('description', '')}\n\n"
            f"Task **{task['id']}** · priority {task.get('priority', '-')}\n\n"
            f"## Requirement points covered\n{covers}\n\n"
            f"## Acceptance criteria\n{crit or '- (none listed)'}\n\n"
            f"## Coding standards\n{self.standards_section(review or {}, round_note)}\n\n"
            f"## Tests\n{task.get('tests', '')}\n\nChecks run before opening this PR:\n{checks}\n\n"
            f"## Files outside the plan\n{out}\n\n"
            f"## Changes\n```\n{files}\n```\n"
            f"{refs}\n\n"
            "_Opened automatically by the software factory._"
        )

    def issue_ref(self, number: int) -> str:
        """#12, or owner/repo#12 when the issues live in another repository (e.g. the upstream one)."""
        slug = getattr(self.issues, "slug", "") if self.issues else ""
        origin = R.github_slug(R.git(self.repo, "remote", "get-url", "origin", check=False))
        return f"{slug}#{number}" if slug and origin and slug.lower() != origin.lower() else f"#{number}"

    def standards_section(self, review: dict, round_note: str) -> str:
        """What this PR was checked against, and how: only claims the run can back up."""
        cmds = self.profile.get("commands", {})
        source = ("the organizers' code standards (given to the builder and the reviewer)" if self.inp.standards
                  else "the repository's own conventions found by the scout")
        lines = [f"- Standards used: {source}."]
        conv = [c for c in self.profile.get("conventions", []) if isinstance(c, str)][:6]
        if conv:
            lines.append("- Repository conventions followed: " + "; ".join(conv) + ".")
        for name in ("lint", "typecheck"):
            base = self.baseline.get(name) or {}
            if cmds.get(name):
                state = ("passed before merge" if base.get("exit_code") == 0
                         else "already failing before the run, so not used as a gate")
                lines.append(f"- {name.capitalize()} `{cmds[name]}`: {state}.")
        if self.ui_rules:
            lines.append("- UI library rules shipped with the installed packages were given to the builder and "
                         "the reviewer.")
        changes = review.get("required_changes", [])
        blocking = sum(c.get("severity") == "blocking" for c in changes)
        verdict = review.get("verdict", "?")
        lines.append(f"- Separate AI reviewer verdict: **{verdict}** ({blocking} blocking, "
                     f"{len(changes) - blocking} minor points; the full review is a comment on this PR).")
        if round_note:
            lines.append("- " + round_note.splitlines()[0])
        return "\n".join(lines)

    @staticmethod
    def review_comment(review: dict, round_note: str) -> str:
        lines = [f"### AI code review: **{review.get('verdict', '?')}**"]
        for c in review.get("required_changes", []):
            lines.append(f"- **{c.get('severity')}** `{c.get('file')}`: {c.get('change')} ({c.get('why')})")
        if len(lines) == 1:
            lines.append("No issues found.")
        if round_note:
            lines += ["", round_note]
        return "\n".join(lines)

    # -------------------------------------------------------------- checks
    def checks(self, task: dict) -> CommandResult | None:
        """Run build, lint, the task's tests and the full suite. Returns the first failure."""
        self.passed_checks: list[str] = []
        cmds = self.profile["commands"]
        t = self.cfg.command_timeout_s
        for name in ("build", "typecheck", "lint"):
            base = self.baseline.get(name) or {}
            if cmds.get(name) and base.get("exit_code") == 0:
                self.floor.set(now=f"{task['id']} checks: {name}")
                res = run(cmds[name], self.repo, t)
                if not res.ok:
                    return res
                self.passed_checks.append(res.summary())
        if cmds.get("test_one"):
            for f in task.get("test_files", []):
                if (self.repo / f).exists():
                    self.floor.set(now=f"{task['id']} checks: test {f}")
                    res = run(self.test_one_command(cmds["test_one"], f), self.repo, t)
                    self.state.log(f"{task['id']} test_one {f}: {res.summary()}")
                    if not res.ok:
                        return res
                    self.passed_checks.append(res.summary())
                else:
                    self.state.log(f"{task['id']} planned test file missing: {f}")
        if cmds.get("test_all"):
            self.floor.set(now=f"{task['id']} checks: full test suite")
            res = run(cmds["test_all"], self.repo, t)
            regressed, names = new_failures(self.baseline.get("test_all"), res)
            self.report_tests(res)
            self.state.log(f"{task['id']} test_all: {res.summary()}"
                           + (f" new failures: {names[:10]}" if regressed else ""))
            if regressed:
                return res
            self.passed_checks.append(res.summary() + ("" if res.ok else " (same failures as before the run)"))
        return None

    def test_one_command(self, template: str, rel_file: str) -> str:
        """Fill {file} (repo-relative), {pkg_dir} and {pkg_file} (inside the nearest package)."""
        pkg_dir, pkg_file = R.package_of(self.repo, rel_file)
        return template.replace("{pkg_dir}", pkg_dir).replace("{pkg_file}", pkg_file).replace("{file}", rel_file)

    def ensure_green(self, task: dict, start_sha: str) -> list[str]:
        failure = self.checks(task)
        attempts: list[str] = []
        n = 0
        while failure is not None:
            n += 1
            if n > self.cfg.fixer_attempts:
                raise TaskFailed(f"Checks still failing after {self.cfg.fixer_attempts} fix attempts: "
                                 f"{failure.summary()}")
            self.stage("fix", f"{task['id']} fix attempt {n}/{self.cfg.fixer_attempts}: {failure.summary()}")
            fix = self._agent("fixer", {
                "TASK_JSON": P.for_agent(task),
                "DIFF": R.trim(R.diff_since(self.repo, start_sha), self.cfg.max_diff_chars),
                "FAILED_COMMAND": failure.command,
                "ERROR_OUTPUT": failure.output,
                "BASELINE_FAILURES": self.baseline_failures(),
                "ATTEMPT": n,
                "MAX_ATTEMPTS": self.cfg.fixer_attempts,
                "PREVIOUS_ATTEMPTS": "\n".join(attempts) or "(none)",
                "DESIGN": P.design_md(self.plan),
                "UI_RULES": self.ui_rules or "(none found)",
            })
            if fix.get("environment_issue", "").strip():
                raise TaskFailed(f"Environment issue: {fix['environment_issue']}")
            for c in fix.get("test_changes", []):
                self.state.log(f"{task['id']} fixer changed its own test {c.get('path')}: {c.get('reason')}")
            attempts.append(f"Attempt {n}: cause: {fix.get('root_cause')} | fix: {fix.get('fix')} "
                            f"| still failing: {failure.command}")
            failure = self.checks(task)
        return [f"{c}" for c in self.passed_checks] + (
            [f"(needed {n} fix attempt{'s' if n != 1 else ''})"] if n else [])

    # -------------------------------------------------------------- values
    def builder_values(self, task: dict, feedback: str) -> dict[str, object]:
        cmds = self.profile["commands"]
        return {
            "TASK_JSON": P.for_agent(task),
            "REPO_PROFILE": json.dumps(self.profile, indent=2),
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "DONE_TASKS_SUMMARY": P.done_summary(self.plan),
            "TASK_FILE_CONTENTS": R.files_contents(self.repo, P.task_paths(task), self.cfg.max_prompt_file_chars),
            "REVIEW_FEEDBACK": feedback or "(none)",
            "TEST_ONE_COMMAND": cmds.get("test_one") or cmds.get("test_all") or "(no test command found)",
            "LINT_COMMAND": " && ".join(c for c in (cmds.get("typecheck"), cmds.get("lint")) if c) or "(none)",
            "TASK_ID": task["id"],
            "UI_RULES": self.ui_rules or "(none found)",
            "DESIGN": P.design_md(self.plan),
        }

    def review_values(self, task: dict, start_sha: str, outside: list) -> dict[str, object]:
        return {
            "TASK_JSON": P.for_agent(task),
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "CONVENTIONS": "\n".join(f"- {c}" for c in self.profile.get("conventions", [])) or "(none)",
            "FILES_OUTSIDE_PLAN": json.dumps(outside, indent=2) if outside else "(none)",
            "DIFF": R.trim(R.diff_since(self.repo, start_sha), self.cfg.max_diff_chars),
            "UI_RULES": self.ui_rules or "(none found)",
            "DESIGN": P.design_md(self.plan),
        }

    # ------------------------------------------------------- change request
    def check_change_request(self) -> None:
        f = self.inp.change_request_file
        if not f or not f.is_file():
            return
        text = f.read_text(encoding="utf-8", errors="replace").strip()
        h = hashlib.sha256(text.encode()).hexdigest()
        if not text or h == self._cr_hash:
            return
        self._cr_hash = h
        self.state.log("change request detected; replanning", milestone=True)
        self.replan(text, "change request file")

    def check_issues(self) -> None:
        if not self.issues:
            return
        new = self.issues.new_issues()
        if not new:
            return
        nums = [i["number"] for i in new]
        self.state.log(f"new GitHub issues {', '.join('#' + str(n) for n in nums)}; replanning", milestone=True)
        ids = self.replan(as_change_request(new), "GitHub issues " + ", ".join(f"#{n}" for n in nums))
        for n in nums:
            self.issue_tasks[n] = list(ids)
            note = (f"Planned as {', '.join(ids)}. Each task is tested, reviewed and merged by the software factory."
                    if ids else "Read by the software factory; no new tasks were needed (see FACTORY.md).")
            self.issues.comment(n, note)
        for t in self.plan["tasks"]:
            if t["id"] in ids:
                t["issues"] = sorted(set(t.get("issues", [])) | set(nums))
        self.save_plan()

    def replan(self, text: str, source: str) -> list[str]:
        """Hand a change (file or issues) to the replanner. Returns the ids of the tasks it added."""
        self.change_request = (self.change_request + "\n\n" + text).strip() if self.change_request else text
        self.state.save_text("change_request.md", self.change_request)
        self.stage("replan", f"Replanner: updating the plan for {source}")
        before = {t["id"] for t in self.plan["tasks"]}
        try:
            new = self._agent("replanner", {
                "REQUIREMENT": self.inp.requirement,
                "CHANGE_REQUEST": text,
                "PLAN_WITH_STATUS": P.with_status(self.plan),
                "GIT_LOG": R.log_oneline(self.repo, self.base_sha),
                "MINUTES_LEFT": self.clock.minutes_left(),
                "AVG_TASK_MINUTES": round(self.clock.avg_task() / 60, 1),
                "NEXT_TASK_ID": P.next_task_id(self.plan["tasks"]),
            })
        except AgentError as e:
            self.state.log(f"replanner failed, keeping the old plan: {e}", milestone=True)
            return []
        summary = new.get("change_summary", "")
        merged, notes = P.merge_replan(self.plan, new)
        merged, notes2 = P.repair(merged, max_tasks=self.cfg.max_tasks)
        self.state.add_assumptions("replanner", new.get("assumptions"))
        self.state.add_assumptions("script", notes + notes2)
        self.plan = merged
        self.plan.setdefault("change_summaries", []).append(summary)
        self.save_plan()
        self.save_design()
        self.state.log(f"replanned ({source}): {summary}", milestone=True)
        return [t["id"] for t in self.plan["tasks"] if t["id"] not in before]

    # --------------------------------------------------------- issue watch
    def watch_for_issues(self) -> Path | None:
        """After delivery, keep polling for new issues for `watch_minutes` (never past the deadline
        reserve). Each batch is planned, built and reported like the main work."""
        if not self.issues or self.inp.watch_minutes <= 0:
            return None
        end = time.monotonic() + min(self.inp.watch_minutes * 60, self.clock.remaining() - self.clock.reserve)
        report = None
        self.state.log(f"watching GitHub issues for up to {self.inp.watch_minutes:g} minutes", milestone=True)
        while time.monotonic() < end:
            self.floor.set(stage="replan", now=f"Watching GitHub for new issues "
                                                f"({max(0, int((end - time.monotonic()) // 60))} min left)")
            before = len(self.plan["tasks"])
            self.check_issues()
            if len(self.plan["tasks"]) > before:
                self.build_loop()
                report = self.write_report()
                continue
            time.sleep(min(max(5.0, self.cfg.issue_poll_s / 2), max(0.0, end - time.monotonic())))
        return report

    def close_finished_issues(self) -> None:
        if not self.issues:
            return
        by_id = {t["id"]: t for t in self.plan["tasks"]}
        for n, ids in self.issue_tasks.items():
            if n in self.issues_closed or not ids:
                continue
            tasks = [by_id[i] for i in ids if i in by_id]
            if tasks and all(t["status"] == "done" for t in tasks):
                shas = ", ".join(f"{t['id']} {str(t.get('commit', ''))[:10]}" for t in tasks)
                self.issues.close(n, f"Done by the software factory: {shas}. Details in FACTORY.md.")
                self.issues_closed.add(n)

    # ---------------------------------------------------------------- final
    def final_check(self) -> None:
        self.state.log("phase 4: final check", milestone=True)
        before = len(self.plan["tasks"])
        self.check_issues()  # anything that arrived while the last task ran
        if len(self.plan["tasks"]) > before:
            self.build_loop()
        self.review_everything()
        self.undo_regressions()
        self.save_resume("final")
        self.verify_fresh_clone()
        self.browser_click_through()

    def review_everything(self) -> None:
        self.stage("final-review", "Final review: full test run and requirement coverage check")
        cmd = self.profile.get("commands", {}).get("test_all", "")
        self.final_tests = run(cmd, self.repo, self.cfg.command_timeout_s)
        self.report_tests(self.final_tests)
        self.state.log(f"final tests: {self.final_tests.summary()}", milestone=True)
        try:
            out = self._agent("review_final", self.final_values())
        except AgentError as e:
            self.state.log(f"final review failed: {e}", milestone=True)
            return
        self.coverage = out.get("coverage", [])
        self.state.save_json("coverage.json", self.coverage)
        new_tasks = out.get("new_tasks", [])[:3]
        if not new_tasks:
            return
        new_ids = []
        for t in new_tasks:
            t["id"] = P.next_task_id(self.plan["tasks"])
            new_ids.append(t["id"])
            t["status"] = "todo"
            t["depends_on"] = [d for d in t.get("depends_on", []) if any(x["id"] == d for x in self.plan["tasks"])]
            self.plan["tasks"].append(t)
        self.plan, notes = P.repair(self.plan, max_tasks=self.cfg.max_tasks)
        self.state.add_assumptions("script", notes)
        self.state.log(f"final review added {len(new_tasks)} gap tasks", milestone=True)
        self.build_loop()  # one extra round only; no second final review
        self.stage("final-review", "Final review: test run after the gap tasks")
        self.final_tests = run(cmd, self.repo, self.cfg.command_timeout_s)
        self.report_tests(self.final_tests)
        self.state.log(f"final tests after gap tasks: {self.final_tests.summary()}", milestone=True)
        # Coverage from the review is now possibly stale; say so in the report.
        if any(t["status"] == "done" for t in self.plan["tasks"] if t["id"] in new_ids):
            self.coverage.append({"id": "-", "status": "partly_met",
                                  "evidence": "Gap tasks ran after this coverage check; see plan status."})

    # ------------------------------------------------- tests must not get worse
    def undo_regressions(self) -> None:
        """If the final test run is worse than the baseline, undo the newest merged tasks one by one
        (re-running the tests each time) until it is no longer worse. A task that breaks the existing
        tests costs more than the task is worth."""
        cmd = self.profile.get("commands", {}).get("test_all", "")
        if not (self.cfg.revert_on_regression and cmd and self.final_tests and self.flow):
            return
        for _ in range(3):
            regressed, names = new_failures(self.baseline.get("test_all"), self.final_tests)
            if not regressed:
                return
            self.state.log(f"final tests are worse than the baseline: {names[:5]}", milestone=True)
            culprit = next((t for t in reversed(self.plan["tasks"])
                            if t["status"] == "done" and t.get("commit") and t["id"] not in self.reverted), None)
            if culprit is None or not self.revert_task(culprit):
                return
            self.stage("final-review", f"Final review: tests again after undoing {culprit['id']}")
            self.final_tests = run(cmd, self.repo, self.cfg.command_timeout_s)
            self.report_tests(self.final_tests)
            self.state.log(f"final tests after undoing {culprit['id']}: {self.final_tests.summary()}",
                           milestone=True)

    def revert_task(self, task: dict) -> bool:
        """Undo one merged task through a delivered revert commit. False when it could not be undone."""
        assert self.flow is not None
        tid, sha = task["id"], task["commit"]
        branch = branch_name("revert", tid, task["title"])
        start_sha = self.flow.start(branch)
        self.current_branch = branch
        try:
            parents = R.git(self.repo, "rev-list", "--parents", "-n", "1", sha).split()
            args = ["revert", "--no-edit"] + (["-m", "1"] if len(parents) > 2 else []) + [sha]
            R.git(self.repo, *args)
            done = self.flow.deliver(branch, f"revert({tid}): {task['title']}",
                                     f"Undoes {tid}: it made the existing tests fail "
                                     f"(final run was worse than the baseline).\n\n"
                                     "_Opened automatically by the software factory._", "")
        except (R.GitError, DeliveryError) as e:
            self.flow.abandon(branch, start_sha)
            self.current_branch = ""
            self.state.log(f"could not undo {tid}: {e}", milestone=True)
            return False
        self.current_branch = ""
        task["status"] = "blocked"
        task["blocked_reason"] = "undone after the merge: it made the existing tests fail"
        task["revert_commit"] = done.merge_sha
        self.reverted.append(tid)
        self.save_plan()
        self.state.log(f"{tid} undone ({done.merge_sha[:8]}): it made the existing tests fail", milestone=True)
        self.floor.set(now=f"{tid} undone: it broke the existing tests")
        return True

    # ------------------------------------------- what a stranger would see
    def verify_fresh_clone(self) -> None:
        """Download the delivered repo like a judge, then install, build and test it in an empty folder.
        The working folder has leftovers (node_modules, caches, .env) that can hide a broken setup."""
        if not (self.cfg.fresh_clone_check and self.flow):
            self.state.log("fresh-clone check is off in the config", milestone=True)
            return
        if self.clock.remaining() < 120:
            self.state.log("WARNING: no time left for the fresh-clone check; it was NOT run", milestone=True)
            self.fresh_clone = {"skipped": "no time left"}
            return
        self.stage("final-review", "Fresh clone: downloading the repo into an empty folder, then install/build/test")
        if isinstance(self.flow, PushFlow):
            self.flow.push_base()  # a stranger gets what is on the remote
        origin = R.git(self.repo, "remote", "get-url", "origin", check=False)
        source = origin if origin and self.flow.name != "local" else str(self.repo)
        tmp = Path(tempfile.mkdtemp(prefix="factory-fresh-"))
        dest = tmp / "clone"
        result: dict = {"source": "origin" if source == origin else "local repository", "commands": {}, "problems": []}
        try:
            try:
                R.clone(source, dest, os.environ.get("GITHUB_TOKEN", ""))
                R.git(dest, "checkout", "-q", self.flow.base)
            except R.GitError as e:
                result.pop("problems")
                result["skipped"] = f"could not download the repo: {str(e)[:200]}"
                self.state.log(f"WARNING: fresh-clone check NOT run: {result['skipped']}", milestone=True)
                return
            cmds = self.profile.get("commands", {})
            t = self.cfg.command_timeout_s
            for name in ("install", "db_setup", "build", "test_all"):
                if not cmds.get(name):
                    continue
                res = run(cmds[name], dest, t)
                if not res.ok and name != "test_all":
                    res = run(cmds[name], dest, t)  # once more: a flaky download is not a broken repo
                result["commands"][name] = res.to_dict()
                base = self.baseline.get(name) or {}
                self.state.log(f"fresh clone {name}: {res.summary()}")
                if name == "test_all":
                    regressed, names = new_failures(base, res)
                    if regressed:
                        result["problems"].append(f"tests fail in a clean clone: {names[:3]}")
                elif not res.ok and base.get("exit_code") == 0:
                    result["problems"].append(f"`{cmds[name]}` fails in a clean clone: "
                                              f"{R.tail_lines(res.output, 4).strip()[:200]}")
        finally:
            shutil.rmtree(tmp, onerror=_force_remove)
            self.state.save_json("fresh_clone.json", result)
            self.fresh_clone = result
        ok = not result.get("problems")
        self.state.log("fresh clone check: " + ("PASSED" if ok else "FAILED: " + "; ".join(result["problems"])),
                       milestone=True)

    def browser_click_through(self) -> None:
        """The factory opens the app in a browser itself at the end (agents may not have). Never silent."""
        if self.browser is None:
            self.browser_final = f"NOT RUN: {self.browser_status or 'browser checks were never set up'}"
            self.state.log(f"WARNING: final browser check {self.browser_final}", milestone=True)
            return
        self.stage("final-review", "Browser: opening the app in a real browser and taking a screenshot")
        try:
            out = self.browser.check("/")
        except Exception as e:  # app would not start, Chromium missing, ...
            out = f"BROWSER CHECK FAILED\n{type(e).__name__}: {str(e)[:600]}"
        finally:
            self.stop_servers()
        self.state.save_text("browser_final_check.txt", out)
        self.browser_final = out.splitlines()[0] if out else "no output"
        self.state.log(f"final browser check: {self.browser_final}", milestone=True)
        if "FAILED" in self.browser_final:
            self.state.log("WARNING: the app did not pass a real-browser check; see "
                           "factory-logs/browser_final_check.txt", milestone=True)

    def checks_section(self) -> str:
        """What the factory itself verified at the end, in plain words, for FACTORY.md."""
        lines = ["## Checks run by the factory itself", ""]
        fc = self.fresh_clone
        if fc is None:
            lines.append("- Fresh clone (download, install, build, test in an empty folder): not run.")
        elif fc.get("skipped"):
            lines.append(f"- Fresh clone: NOT run ({fc['skipped']}).")
        else:
            ran = ", ".join(f"{k} {'pass' if v.get('exit_code') == 0 else 'FAIL'}" for k, v in fc["commands"].items())
            lines.append(f"- Fresh clone from the {fc['source']}: " + ("PASSED" if not fc["problems"] else
                         "FAILED (" + "; ".join(fc["problems"]) + ")") + f" [{ran or 'no commands'}].")
        lines.append(f"- Real browser: setup {self.browser_status or 'not set up'}; "
                     f"final click-through {self.browser_final or 'not run'}.")
        if self.reverted:
            lines.append(f"- Undone because they broke the existing tests: {', '.join(self.reverted)}.")
        base = self.state.load_json("setup_problems.json")
        if base:
            lines.append("- Setup problems found at the start: " + " | ".join(base))
        if self.resumed:
            lines.append("- This run was resumed after a restart; finished tasks were kept, not redone.")
        return "\n".join(lines)

    def final_values(self) -> dict[str, object]:
        stat = R.git(self.repo, "diff", "--stat", self.base_sha, "HEAD")
        full = R.git(self.repo, "diff", self.base_sha, "HEAD", "--", ".", ":(exclude).factory")
        return {
            "REQUIREMENT": self.inp.requirement,
            "CHANGE_REQUEST": self.change_request or "(none)",
            "PLAN_WITH_STATUS": P.with_status(self.plan),
            "FULL_DIFF": stat + "\n\n" + R.trim(full, self.cfg.max_diff_chars),
            "TEST_RESULTS": self.test_results_text(self.final_tests),
            "NEXT_TASK_ID": P.next_task_id(self.plan["tasks"]),
        }

    def test_results_text(self, res: CommandResult | None) -> str:
        if res is None:
            return "(not run)"
        regressed, names = new_failures(self.baseline.get("test_all"), res)
        extra = f"\nNew failures vs baseline: {names}" if regressed else "\nNo new failures vs baseline."
        return res.summary() + extra + "\n" + R.tail_lines(res.output, 40)

    # --------------------------------------------------------------- report
    def report_values(self) -> dict[str, object]:
        b = self.baseline.get("test_all") or {}
        before = (f"`{b.get('command')}` exit {b.get('exit_code')}; failing tests: {b.get('failed_tests') or 'none parsed'}"
                  if b.get("command") else "(no test command)")
        timeline = "\n".join(f"- {e['time']} {e['event']}" for e in self.state.timeline)
        return {
            "REPORT_FORMAT": self.inp.report_format or "(none given)",
            "REQUIREMENT": self.inp.requirement,
            "CHANGE_REQUEST": self.change_request or "(none)",
            "PLAN_WITH_STATUS": P.with_status(self.plan),
            "DESIGN": P.design_md(self.plan) if self.plan else "(no plan)",
            "COVERAGE": json.dumps(self.coverage, indent=2) if self.coverage else "(none)",
            "BASELINE_RESULTS": before,
            "FINAL_RESULTS": self.test_results_text(self.final_tests),
            "GIT_LOG": R.log_oneline(self.repo, self.base_sha) if self.base_sha else "(none)",
            "TIMELINE": timeline or "(none)",
            "ASSUMPTIONS": "\n".join(f"- [{a['source']}] {a['assumption']}" for a in self.state.assumptions) or "(none)",
            "DECISIONS": "\n".join(f"- Q: {d['question']} -> A: {d['answer']} (decided by {d['decided_by']})"
                                   for d in self.state.decisions) or "(no open questions)",
            "HOW_IT_WORKS": self.how_it_works(),
            "USAGE": json.dumps(self.state.usage_report() or {"note": "no model calls recorded"}),
        }

    def how_it_works(self) -> str:
        flow = self.flow.name if self.flow else "none"
        models = ", ".join(self.cfg.llm.models[:4]) if self.cfg.backend == "openai" else "Claude Agent SDK"
        return "\n".join([
            "Plain-Python pipeline; only the agent steps use a model. Stages: scout (find stack and commands) -> "
            "baseline (install/build/lint/test before any change) -> planner (requirement points and small tasks, "
            "open questions to a human, or its own defaults when hands-off) -> design (API contract, data model, UI "
            "parts and test strategy that every later agent works to; factory-logs/design.md) -> per task: builder -> checks (build, lint, task tests, full suite) -> "
            "fixer (up to %d attempts) -> separate reviewer agent (blocking points get one rework round) -> "
            "merge -> replanner when a change request or GitHub issue arrives -> final review -> reporter." % self.cfg.fixer_attempts,
            f"Delivery: '{flow}' flow into '{self.flow.base if self.flow else '-'}'; one branch per task; every "
            f"commit and merge by the factory's own git identity ({self.cfg.git_name}).",
            f"Models: {'an OpenAI-compatible endpoint' if self.cfg.backend == 'openai' else '-'}; "
            f"fallback chain: {models}.",
            "Secrets: .env and key files are never staged; every commit is checked for tokens and for the values "
            "of secret environment variables; factory-logs/ and the report are redacted before they are committed.",
            "Trail: factory-logs/ holds run.log, plan.json, decisions.json, assumptions.json, timeline.json, "
            "baseline.json and one transcript per agent call (factory-logs/agents/).",
        ])

    def write_fallback_report(self) -> str:
        """Mechanical report (no AI) so a crash or timeout still leaves something honest."""
        v = self.report_values()
        lines = ["# Factory report (automatic fallback)", "",
                 "## Summary",
                 f"Tasks: {P.count(self.plan, 'done')} done, {P.count(self.plan, 'blocked')} blocked, "
                 f"{P.count(self.plan, 'deferred')} deferred, {P.count(self.plan, 'todo')} not started.", "",
                 "## Tasks"]
        for t in self.plan["tasks"]:
            extra = t.get("pr", "") or t.get("blocked_reason") or t.get("deferred_reason", "")
            lines.append(f"- {t['id']} [{t['status']}] {t['title']} {('— ' + extra) if extra else ''}")
        lines += ["", "## Test results", f"Before: {v['BASELINE_RESULTS']}", "",
                  f"After: {self.final_tests.summary() if self.final_tests else '(final run not reached)'}",
                  "", "## Commits", "```", str(v["GIT_LOG"]), "```",
                  "", "## How the factory works", str(v["HOW_IT_WORKS"]),
                  "", "## Decisions", str(v["DECISIONS"]),
                  "", "## Assumptions", str(v["ASSUMPTIONS"]),
                  "", "## Timeline", str(v["TIMELINE"])]
        text = "\n".join(lines) + "\n"
        self.state.save_text("REPORT.fallback.md", text)
        return text

    def write_report(self) -> Path:
        self.state.log("phase 5: report", milestone=True)
        self.stage("report", "Reporter: writing FACTORY.md")
        fallback = self.write_fallback_report()
        try:
            text = self._agent("reporter", self.report_values())
        except AgentError as e:
            self.state.log(f"reporter failed, using fallback report: {e}")
            text = fallback
        text = secrets_guard.redact(str(text).rstrip() + "\n\n" + self.checks_section() + "\n")
        slug = R.github_slug(R.git(self.repo, "remote", "get-url", "origin", check=False))
        if self.pages and slug and self.flow and self.flow.name != "local":
            self.page_url = report_page.pages_url(slug)
            text = text.rstrip() + f"\n\nReport page: {self.page_url}\n"
        out = self.repo / "FACTORY.md"
        if not self.flow:  # preflight failed: leave the report in .factory only
            self.state.save_text("FACTORY.md", str(text))
            self.state.log("report written to .factory/FACTORY.md (nothing delivered)", milestone=True)
            return self.state.dir / "FACTORY.md"
        branch = "docs/factory-report"
        start_sha = self.flow.start(branch)
        out.write_text(str(text).rstrip() + "\n", encoding="utf-8")
        try:
            self.write_report_page(text)
            R.commit_all(self.repo, "docs: add FACTORY.md, the software factory run report", log=self.state.log)
            tokens = f"tokens in/out {self.state.tokens_in}/{self.state.tokens_out}"
            self.state.log(f"report ready. {tokens}", milestone=True)
            self.commit_logs("chore(factory): final logs")
            done = self.flow.deliver(branch, "docs: software factory run report",
                                     "Final report of the automated run: plan, PRs, tests, assumptions "
                                     "and known gaps.\n\n_Opened automatically by the software factory._", "")
            self.state.log(f"report merged: {done.pr_url}", milestone=True)
            self.floor.add_link("report", done.pr_url)
            self.publish_page(slug)
        except (R.GitError, DeliveryError) as e:
            self.state.log(f"could not deliver the report: {e}")
            self.state.save_text("FACTORY.md", str(text))
            self.flow.abandon(branch, start_sha)
        self.close_finished_issues()
        if isinstance(self.flow, PushFlow) and not self.flow.push_base():
            self.state.log(f"WARNING: final push of {self.flow.base} failed; main on GitHub is behind", milestone=True)
        tokens = f"tokens in/out {self.state.tokens_in}/{self.state.tokens_out}"
        cost = f", Claude cost ~${self.state.total_cost_usd:.2f}" if self.state.total_cost_usd else ""
        self.state.log(f"done. {tokens}{cost}", milestone=True)
        return out

    def write_report_page(self, report_md: str) -> None:
        """docs/report/index.html: the run at a glance plus the full report. Never fails the report."""
        try:
            page_dir = self.repo / report_page.PAGE_DIR
            page_dir.mkdir(parents=True, exist_ok=True)
            shots = report_page.copy_screenshots(self.state.dir / "screenshots", page_dir)
            tests = ""
            if self.final_tests and self.final_tests.command:
                passed, failed = parse_counts(self.final_tests.output)
                tests = (f"{passed} passed / {failed or 0} failed" if passed is not None
                         else ("pass" if self.final_tests.ok else "FAIL"))
            origin = R.git(self.repo, "remote", "get-url", "origin", check=False)
            html_text = report_page.render(
                title=self.repo.name, report_md=report_md, plan=self.plan, coverage=self.coverage,
                tests=tests, baseline=self.baseline_summary(), timeline=self.state.timeline,
                decisions=self.state.decisions, repo_url=https_repo_url(origin) if origin else "",
                screenshots=shots, generated=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                human_answers=sum(d.get("decided_by") == "human" for d in self.state.decisions))
            (page_dir / "index.html").write_text(secrets_guard.redact(html_text), encoding="utf-8")
        except Exception as e:
            self.state.log(f"could not write the report page: {type(e).__name__}: {e}")

    def publish_page(self, slug: str) -> None:
        """Serve docs/ with GitHub Pages so docs/report/ is a public page. Never fails the run."""
        if not (self.page_url and slug and self.flow):
            return
        err = report_page.enable_pages(slug, self.flow.base, self._gh or self._run_gh)
        if err:
            self.state.log(f"GitHub Pages not turned on ({err}); the page is in {report_page.PAGE_DIR}/ "
                           "in the repository", milestone=True)
            return
        self.state.log(f"report page: {self.page_url} (GitHub Pages builds it in a minute or two)", milestone=True)
        self.floor.add_link("report-page", self.page_url)

    def _run_gh(self, *args: str) -> str:
        import subprocess
        p = subprocess.run(["gh", *args], cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip()[:300])
        return p.stdout.strip()

    # ---------------------------------------------------------------- floor
    def done_message(self) -> str:
        tasks = self.plan.get("tasks", [])
        if not tasks:
            return f"stopped before any task: {self.stopped}" if self.stopped else "no tasks planned"
        n = {k: P.count(self.plan, k) for k in ("done", "blocked", "deferred", "todo")}
        parts = [f"{n['done']}/{len(tasks)} tasks merged"]
        parts += [f"{n[k]} {k}" for k in ("blocked", "deferred") if n[k]]
        msg = ", ".join(parts)
        if self.final_tests and self.final_tests.command:
            passed, failed = parse_counts(self.final_tests.output)
            if passed is not None:
                msg += f" · tests {passed} passed / {failed or 0} failed"
            else:
                msg += f" · tests {'pass' if self.final_tests.ok else 'FAIL'}"
        if self.page_url:
            msg += f" · report {self.page_url}"
        if self.stopped:
            msg = f"stopped early ({self.stopped[:80]}); " + msg
        return msg
