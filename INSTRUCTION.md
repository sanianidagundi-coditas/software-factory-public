# How to run the software factory

This guide takes you from a fresh machine to a finished job: how to install the factory, start a job and follow it through each stage. A command line is all you need.

## 1. Install (once)

You need Python 3.11+, git, Node 22+ and pnpm 10 (or whatever the target project uses), Docker (if the project has a database), and the GitHub CLI `gh`. If the project installs packages from a private npm registry, put that registry's token in your user-level `~/.npmrc`; never in the repository.

```bash
git clone <this repository> software-factory
cd software-factory
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt      # macOS/Linux: .venv/bin/pip
.venv/Scripts/python -m playwright install chromium     # real-browser checks
cp .env.example .env
```

Fill in `.env`:

| Key | What |
|---|---|
| `LLM_BASE_URL`, `LLM_API_KEY` | Any OpenAI-compatible endpoint and its key. `LLM_MODELS=a,b` sets the model chain, `LLM_FREE_ENDPOINT=1` reports cost 0. Switching models is one line. |
| `GITHUB_TOKEN` | Token with access to the target repository: clone, push. |
| `FACTORY_FLOOR_URL`, `FACTORY_TOKEN` | Live status screen. Leave empty to turn reporting off. |

Then run `gh auth login` so the factory can read and close GitHub issues.

Check that everything works before a real job:

```bash
.venv/Scripts/python -m pytest -q          # the factory's own tests, no model calls
.venv/Scripts/python -m factory.models     # lists the free tool-capable models right now
```

## 2. Start a job

Put the problem statement in a file, for example `problem.md`, then:

```bash
.venv/Scripts/python -m factory \
  --repo-url https://github.com/OWNER/REPO.git \
  --requirement problem.md \
  --minutes 240 \
  --watch-minutes 30 \
  --hands-off
```

`--hands-off` means nobody needs to be at the keyboard. The factory never waits for an answer: each unclear point takes the planner's default at once, and is still recorded in `factory-logs/decisions.json` and FACTORY.md as decided by the factory. Leave it out if someone will watch the console and may answer questions (each waits up to 5 minutes). In `factory.toml` the same setting is `hands_off = true`.

**From a PDF brief, into your own GitHub repo (fully hands-off):**

```bash
.venv/Scripts/python -m factory \
  --requirement brief.pdf \
  --create-repo my-solution --visibility public \
  --minutes 240 --watch-minutes 30 --hands-off
```

- `--requirement` takes a text/Markdown file or a **PDF**. Without `--repo`/`--repo-url`, the first GitHub repository link in the document (text or clickable link) is cloned.
- `--create-repo NAME` creates `NAME` in the GitHub account `gh` is logged in to and pushes the cloned code there. The original repo stays as remote `upstream`. Every task then goes to the new repo as a **pull request** (`--pr-mode github`), with a structured description (summary, requirement points, acceptance criteria, coding standards, tests, changes) and the AI review as a comment. The PR is then merged. PRs and merges show your GitHub account, and the commits inside them show the factory's git identity.
- New stories: with `--create-repo` the factory watches GitHub issues on the **upstream** repo, where organizers post them. Use `--issues-from origin` to watch your own repo instead.
- The **report page** `docs/report/index.html` (tasks, PRs, coverage, tests, decisions, screenshots, the full FACTORY.md) is merged with the report and published with GitHub Pages from `main:/docs`, at `https://<you>.github.io/<NAME>/report/`. On a private repo, Pages needs a paid plan; otherwise the page stays in the repo. Use `--no-pages` to skip publishing.
- **Secrets:** `.env`, `*.pem`, `*.key` and similar files are never staged. Every commit is checked for tokens and for the values of secret environment variables (`*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `*_BASE_URL`, …, plus their host names). A match stops that commit. `factory-logs/`, FACTORY.md, PR descriptions and the report page are redacted before they are written.

**Or with a repository you name:**

- `--repo-url` clones the repository into `work/REPO` (or `--repo PATH`). With an existing clone, pass only `--repo PATH`.
- `--minutes` is the time budget. The factory keeps 12 minutes in reserve for the final review and report.
- `--watch-minutes` keeps polling GitHub issues after the main work is pushed, before sending `done`. New issues are always picked up between tasks anyway.
- `--config factory.toml` for models, endpoint, git identity and delivery mode.

From here the factory works alone. Do not edit files or commit in the target repository: every commit comes from the factory's own git identity (`Software Factory Bot`).

## 3. Follow the job

**Console.** Every step is printed with a timestamp. Stages, in order:

| Stage | What happens | Where to look |
|---|---|---|
| preflight | Clean tree check, git identity set, delivery mode chosen, open GitHub issues read | `factory-logs/run.json` |
| scout | An agent finds the stack and the install, database, build, lint, test and serve commands | `factory-logs/repo_profile.json` |
| baseline | Those commands run before any change, so later failures can be told apart | `factory-logs/baseline.json` |
| plan | Requirement split into points and small tasks; unclear points become questions (answered by default with `--hands-off`) | `factory-logs/plan.json`, `decisions.json` |
| design | One contract for backend and frontend: API endpoints with request/response shapes, data model changes, UI parts and their states, test strategy. Builder, Fixer and Reviewer all work to it; the Reviewer blocks code that breaks it | `factory-logs/design.md` |
| build / fix | Per task: Builder writes code and tests, checks run, Fixer repairs failures | `factory-logs/agents/` |
| review | A separate reviewer agent reads the diff (and clicks through the screen in a browser) | `factory-logs/prs/`, `screenshots/` |
| pull-request | Task merged into the base branch and pushed | `git log` on GitHub |
| replan | A new GitHub issue or change request updates the plan | issue comments, `plan.json` |
| final-review | Full test run and requirement coverage check; up to 3 gap tasks | `coverage.json` |
| report | FACTORY.md written and pushed; finished issues closed; `done` sent | `FACTORY.md` |

**Questions.** With `--hands-off` there are none: skip this paragraph. Without it, when the spec is unclear, the console shows a framed `THE FACTORY HAS A QUESTION` with a default answer, and the status screen shows `waiting_on_human`. Type an answer and press Enter, or just press Enter (or wait 5 minutes) to accept the default. Answering is the only input the factory needs from you.

**Status screen.** With `FACTORY_FLOOR_URL` and `FACTORY_TOKEN` set, the factory sends its stages at the start, a heartbeat every minute (stage, what it is doing, tests, tokens) and `done` at the end only when the work really finished (after a crash or a failed final check it sends a `blocked` heartbeat `STUCK: <reason>` instead, so the finish time is not locked in wrongly; fix and restart, the factory resumes where it stopped).

**Git.** Each finished task is a merge commit `Merge branch 'feat/tN-...'` on the base branch, followed by a `chore(factory): logs up to TN` commit, so the trail on GitHub grows with the work.

## 4. If something goes wrong

- **Stopped early:** the console prints `run stopped early: ...`. A report is still written and `done` is still sent. Fix the cause (for example a missing token, or Docker not running) and start the same command again: the factory continues from the repository as it is.
- **Every model failing:** the status shows `blocked`. Wait for rate limits, or switch the model chain in `factory.toml` (one line: `[llm] models`) and restart.
- **Push failed:** the factory keeps the work on the local base branch and retries on the next delivery and at the end. The log says `push of main failed`.
- **Dry run without models:** `--fake-agents tests/fixtures/<dir>` replays canned answers. It never reports to the status screen unless `--floor-url` is given.
