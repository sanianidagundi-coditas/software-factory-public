"""CLI: python -m factory --requirement FILE|PDF [--repo PATH] [--repo-url URL] [--create-repo NAME] [options]"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import repo as R
from .agents import Agents, FakeAgents, OpenAgents
from .clock import Clock
from .config import Config
from .floor import Floor
from .pipeline import Inputs, Pipeline
from .requirement import find_repo_url, read_requirement
from .state import State


def read_opt(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8").strip() if path else ""


def load_dotenv(*paths: Path) -> None:
    """Minimal .env support (KEY=VALUE lines). Existing environment variables win."""
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="factory", description="Automated software factory")
    ap.add_argument("--repo", help="Path to the target git repository (with --repo-url: where to clone it; "
                    "default ./work/<name>)")
    ap.add_argument("--repo-url", help="Clone this repository first (HTTPS with GITHUB_TOKEN/GH_TOKEN, or SSH)")
    ap.add_argument("--requirement", required=True,
                    help="The requirement: a text/Markdown file or a PDF. Without --repo/--repo-url, the first "
                         "GitHub repository link in it is cloned")
    ap.add_argument("--create-repo", metavar="NAME",
                    help="After cloning, create NAME in the logged-in GitHub account (gh), push the code there and "
                         "deliver every task to it as a pull request; the original becomes remote 'upstream'")
    ap.add_argument("--visibility", choices=["private", "public"], default="private",
                    help="Visibility of the repo made by --create-repo (GitHub Pages on a private repo needs a "
                         "paid plan)")
    ap.add_argument("--issues-from", choices=["origin", "upstream"],
                    help="Which repo's GitHub issues are new stories (default: upstream with --create-repo, "
                         "else origin)")
    ap.add_argument("--no-pages", action="store_true", help="Don't publish the report page with GitHub Pages")
    ap.add_argument("--change-request-file", help="File watched between tasks; when it appears or changes, the plan is updated")
    ap.add_argument("--minutes", type=float, default=180, help="Time budget for the whole run")
    ap.add_argument("--watch-minutes", type=float, default=0,
                    help="After delivering, keep polling GitHub issues this long before sending `done` "
                         "(new issues are always picked up between tasks)")
    ap.add_argument("--no-issues", action="store_true", help="Ignore GitHub issues")
    ap.add_argument("--hands-off", action="store_true",
                    help="Never wait for a human: open questions take the planner's default at once "
                         "(still recorded in decisions.json and FACTORY.md)")
    ap.add_argument("--standards", help="File with code standards from the organizers")
    ap.add_argument("--report-format", help="File describing the required FACTORY.md / report format")
    ap.add_argument("--config", help="TOML config (models, endpoint, PR settings); see factory.example.toml")
    ap.add_argument("--pr-mode", choices=["auto", "push", "github", "local"], help="Override pr.mode from the config")
    ap.add_argument("--base-branch", help="Branch PRs merge into (default: the current branch)")
    ap.add_argument("--fake-agents", help="Directory of canned agent responses (dry run, no model calls)")
    ap.add_argument("--floor-url", help="Factory Floor server, e.g. http://10.0.0.5:8787 "
                    "(default: FACTORY_FLOOR_URL; the token comes from FACTORY_TOKEN)")
    ap.add_argument("--fresh", action="store_true",
                    help="Ignore the saved state in .factory/ (plan, baseline, finished tasks). Without it, a "
                         "restart on the same repo and requirement carries on where the last run stopped")
    ap.add_argument("--no-floor", action="store_true", help="Don't report to the Factory Floor")
    args = ap.parse_args(argv)

    load_dotenv(Path.cwd() / ".env", Path(__file__).resolve().parent.parent / ".env")
    if os.environ.get("GH_TOKEN") and not os.environ.get("GITHUB_TOKEN"):
        os.environ["GITHUB_TOKEN"] = os.environ["GH_TOKEN"]
    try:
        requirement = read_requirement(args.requirement)
    except (OSError, RuntimeError) as e:
        print(f"error: cannot read the requirement: {e}", file=sys.stderr)
        return 2
    if not args.repo and not args.repo_url:
        args.repo_url = find_repo_url(requirement)
        if not args.repo_url:
            ap.error("give --repo or --repo-url (no GitHub repository link found in the requirement)")
        print(f"repository from the requirement: {args.repo_url}")
    if args.repo_url:
        name = args.create_repo or args.repo_url.rstrip("/").split("/")[-1].removesuffix(".git") or "repo"
        dest = Path(args.repo or Path.cwd() / "work" / name).resolve()
        try:
            R.clone(args.repo_url, dest, os.environ.get("GITHUB_TOKEN", ""))
        except R.GitError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        args.repo = str(dest)
    repo = Path(args.repo).resolve()
    if not R.is_git_repo(repo):
        print(f"error: {repo} is not a git repository", file=sys.stderr)
        return 2
    R.exclude_factory_dir(repo)  # before .factory/ exists, so the tree stays clean
    if args.create_repo:
        try:
            R.create_own_repo(repo, args.create_repo, args.visibility)
        except (R.GitError, OSError) as e:
            print(f"error: could not set up the GitHub repo {args.create_repo}: {e}", file=sys.stderr)
            return 2

    config = Config.load(Path(args.config) if args.config else None)
    if args.pr_mode:
        config.pr.mode = args.pr_mode
    elif args.create_repo and not args.fake_agents:
        # Push mode: the factory's own bot identity authors every commit and merge. (`github` mode merges
        # through the logged-in account, which can look like a person saved work.) Ask for it with --pr-mode github.
        config.pr.mode = "push"
    if args.base_branch:
        config.pr.base_branch = args.base_branch
    if args.hands_off:
        config.hands_off, config.ask_human = True, False
    R.set_identity(repo, config.git_name, config.git_email)  # only the factory commits
    state = State(repo)
    state.save_text("requirement.md", requirement)
    clock = Clock(args.minutes, config.reserve_minutes, config.first_task_estimate_minutes)
    if args.fake_agents:
        agents = FakeAgents(repo, Path(args.fake_agents).resolve(), state)
    elif config.backend == "claude":
        agents = Agents(repo, config, state)
    else:
        agents = OpenAgents(repo, config, state)
    inputs = Inputs(
        requirement=requirement,
        standards=read_opt(args.standards),
        report_format=read_opt(args.report_format),
        change_request_file=Path(args.change_request_file).resolve() if args.change_request_file else None,
        watch_minutes=args.watch_minutes,
    )
    # A dry run never reports to the real floor (a stray `done` would set our finish time),
    # unless a floor URL is given explicitly on the command line.
    if args.no_floor or (args.fake_agents and not args.floor_url):
        floor = Floor(log=state.log)
    else:
        floor = Floor.from_env(args.floor_url, log=state.log, usage=state.usage_report)
    issues_from = args.issues_from or ("upstream" if args.create_repo else "origin")
    report = Pipeline(repo, inputs, config, agents, state, clock, floor, issues=not args.no_issues,
                      issues_remote=issues_from, pages=not args.no_pages, fresh=args.fresh).run()
    print(f"report: {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
