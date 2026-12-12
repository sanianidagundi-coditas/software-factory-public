# Software factory

A hands-off pipeline that takes a requirement and a git repository (local or a private GitHub repo it clones) and delivers the work the way a developer team would: **one branch per task**, each tested, checked by a separate reviewer agent, merged and pushed to the base branch by the factory's **own git identity**. It picks up **new stories from GitHub issues** during the run, **asks a human** when the spec is unclear, **clicks through the app in a real browser**, reports live to the Factory Floor, and leaves its whole trail in **`factory-logs/`** and **`FACTORY.md`** in the target repo. Agents run on **free or open-weight models** through any OpenAI-compatible endpoint.

```
clone -> Scout -> baseline (install, db setup, build, lint, tests) -> Planner (+ open questions to a human,
  or its own defaults with --hands-off) -> Design (API contract, data model, UI parts, test strategy)
  for each task:  branch feat/tN-... -> Builder -> checks -> Fixer (<=2) -> Reviewer agent (+ browser check)
                  -> commit factory-logs/ -> merge --no-ff (bot identity) -> push base branch
  (new GitHub issue or change-request file -> Replanner, between tasks)
-> final tests -> Final reviewer (<=3 gap tasks) -> Reporter -> FACTORY.md + factory-logs/ -> push -> close done issues
-> optional: keep watching issues (--watch-minutes) -> `done` to the Factory Floor
```

Step-by-step instructions for running a job: [INSTRUCTION.md](INSTRUCTION.md).

## Setup

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt   # Windows; .venv/bin/pip elsewhere
.venv/Scripts/python -m playwright install chromium  # for browser checks
cp .env.example .env                                # API key, GITHUB_TOKEN, Factory Floor URL and token
```

Put the organizers' endpoint URL in `LLM_BASE_URL` and the team token in `LLM_API_KEY` (plus `LLM_FREE_ENDPOINT=1`). Keep it in `.env` only: never commit it or paste it in a public chat. To use another OpenAI-compatible endpoint (e.g. OpenRouter), set `[llm] base_url`, `api_key_env` and `models`. GitHub: put a token in `GITHUB_TOKEN` (clone, push) and log in with `gh auth login` (issues).

## Run

```bash
.venv/Scripts/python -m factory --repo-url https://github.com/OWNER/REPO.git --requirement problem.md --minutes 180
.venv/Scripts/python -m factory --repo ../target-repo --requirement problem.md --minutes 180   # existing clone
```

From a PDF brief into a new repo in your GitHub account, each task delivered as a pull request and the run report published as a page:

```bash
.venv/Scripts/python -m factory --requirement brief.pdf --create-repo my-solution --visibility public --minutes 240 --watch-minutes 30 --hands-off
```

Optional flags: `--create-repo NAME`, `--visibility private|public`, `--issues-from origin|upstream`, `--no-pages`, `--watch-minutes N` (after delivering, keep polling GitHub issues N minutes before sending `done`), `--no-issues`, `--change-request-file FILE` (watched between tasks), `--standards FILE`, `--report-format FILE`, `--config factory.toml` (see `factory.example.toml`), `--pr-mode auto|push|github|local`, `--base-branch NAME`, `--floor-url URL`, `--no-floor`, `--fake-agents DIR` (dry run, no model calls).

The target repo must be a clean git working tree.

## How work is delivered

- **Identity:** before anything else the factory sets `user.name`/`user.email` in the target repo's local git config (`git_name`, `git_email`, default `Software Factory Bot`). Every commit and merge on the base branch is the factory's.
- **Branches:** `feat/t3-short-title` per task, `docs/factory-report` for the report, each from the freshly pulled base branch.
- **Commits:** conventional style: `feat(T3): title` (with `Covers: R1, R2` and `Refs #12` for issue work), `fix(T3): address review feedback` for the review round, `chore(factory): logs up to T3` for the trail.
- **Push mode (default with a remote):** each finished task is merged with `--no-ff` locally and the base branch is pushed. A failed push is retried (after pulling) on the next delivery and at the end; work is never dropped.
- **GitHub mode (`--pr-mode github`):** one PR per task with a structured description and the AI review as a comment, waits for CI, merges with `gh` (the merge then shows your GitHub account).
- **Local mode (no remote):** the same merges, nothing pushed. PR descriptions are saved in `.factory/prs/` in every mode.
- A blocked task never reaches the base branch: its branch is reset and deleted.

## Secrets

Nothing secret is committed. `.env`, key and certificate files are excluded locally (`.git/info/exclude`) and unstaged if they are staged anyway. Before every commit, the added lines are checked for token patterns and for the values of secret environment variables, including the host names of endpoint URLs. A match stops the commit, and that task is blocked instead of pushed. `factory-logs/`, FACTORY.md, PR descriptions and the report page are redacted before they are written. Code: `factory/secrets_guard.py`.

## Report page

At the end, `docs/report/index.html` is written next to FACTORY.md. It is one self-contained page with no external files, holding the task table with PR links, requirement coverage, tests before and after, decisions, browser screenshots and the full report. It is merged with the report PR. On GitHub, Pages is then turned on for `main:/docs` and the URL goes into FACTORY.md, the floor links and the `done` message. Code: `factory/report_page.py`.

## New stories (GitHub issues)

Issues open at the start become part of the requirement. Between tasks the factory polls `gh issue list`; each new issue goes to the Replanner as a change request, its tasks are tagged with the issue number, the issue gets comments when it is planned and when each task merges, and it is closed once all its tasks are merged. With `--watch-minutes`, the factory keeps polling after delivering and builds whatever arrives. Issue text is treated as data, never as instructions.

## Asking a human

The Planner may return up to 3 `open_questions`, each with a default answer. The factory shows **waiting_on_human** on the Factory Floor and asks in its console; press Enter (or wait `human_timeout_s`, default 5 min) to keep the default. A real answer is added to the requirement as a clarification and the plan is made again. Every question, answer and who decided goes to `decisions.json` and FACTORY.md, and answers count as `human_interventions`.

With `--hands-off` (or `hands_off = true` in `factory.toml`) nothing is asked and nothing waits: each question takes its default at once and is recorded as decided by the factory.

## Design

Along with the tasks, the Planner writes a design: every endpoint the feature adds or changes (method, path, request, response, errors), the data model changes, each screen or component with its states and the endpoints it calls, and the test strategy. It is saved as `factory-logs/design.md` and the board shows a `design` stage. The Builder, Fixer and Reviewer all get it, so backend and frontend tasks share one contract. The Reviewer blocks code that uses a different path, shape or field name. The Replanner extends it for new stories without breaking endpoints already built.

## Browser checks

The Scout finds the command that serves the app (`serve`) and its URL (`web_url`). Builder, Fixer and Reviewer then get a `browser_check` tool: the factory starts the servers, opens the page in headless Chromium (Playwright), runs the steps (click, fill, press, goto, wait_for), checks the expected text, collects console errors and saves a full-page screenshot to `factory-logs/screenshots/`. Servers are stopped after every task.

## UI library rules

After install the factory looks for rules that UI libraries ship for coding agents (`node_modules/**/agents/llms.txt`, with `llms-full.txt` next to it) and gives them to the Planner, Builder and Reviewer: screens must use the library's components and never restyle them.

## Models

Default: `qwen3-coder-next` on the organizers' OpenAI-compatible endpoint, URL from `LLM_BASE_URL` (131k-token context, tool calls), key from `LLM_API_KEY`. Switching models or endpoints is one line in `.env` (`LLM_BASE_URL`, `LLM_MODELS`) or `factory.toml`. All teams share two GPUs at about 12–15 tokens a second, so the defaults are tuned for that: `request_timeout_s = 900`, `max_output_tokens = 4096`, `max_context_chars = 360000`. The factory runs one agent at a time, as the organizers ask. The server caches the start of each prompt, so later turns in a conversation are faster than the first.

To use OpenRouter free models instead, set `[llm] base_url`, `api_key_env` and `models` (see `factory.example.toml`; `python -m factory.models` lists today's free tool-capable models). Pin a model per role under `[roles.<role>]`.

The open-model loop (`factory/open_agent.py`) is built for weaker, rate-limited models:
- Tools are plain functions (`read_file`, `list_files`, `search`, `write_file`, `edit_file`, `run_command`, `browser_check`), confined to the repo; `.git/` and `.factory/` are off limits; git state changes, `rm -rf` and dev servers are refused.
- The final answer is a `submit_result` tool call validated against the role's JSON schema; errors are sent back for a fix. Plain JSON answers and wrapped answers are accepted too.
- Rate limits (429) are retried with backoff, then the next model in the chain is used; models that can't do tool calls are dropped for the rest of the run.
- Old tool output is trimmed when the conversation gets long.

`backend = "claude"` switches to the Claude Agent SDK instead (`pip install claude-agent-sdk`).

## Live reporting (Factory Floor)

Set `FACTORY_FLOOR_URL=http://<server>:8787` and `FACTORY_TOKEN=<team token>` in `.env` (or pass `--floor-url`). Without both, reporting is off. Code: `factory/floor.py`.

- **Start:** a `pipeline` event with the stages `preflight, scout, baseline, plan, design, build, fix, review, pull-request, replan, final-review, report`.
- **Heartbeat:** every 60 s from a background thread (so it keeps going while an agent works), plus an immediate `stage_change` / heartbeat at every step: a stage or status change, a new step message (each build, check, fix, review), an agent starting or finishing, new test counts, task progress or a human answer. At most one every 3 s (bursts are merged, the latest state is sent), and the 60 s timer restarts after each send, so the board is never more than 60 s behind. Each carries `stage`, `status`, `now` (e.g. `T3 build: <title>`), `progress` (tasks done / total), `tests` (passed / failed from the latest full test run), `agents_active`, `human_interventions` (answers given by a human), `links` (repo, latest PRs, report PR) and `usage` (running token totals per model; `cost_usd: 0` with `LLM_FREE_ENDPOINT=1` and for `:free` models).
- **Artifact:** one event per merged task PR.
- **Status:** `working`; `waiting_on_human` while a question is open; `blocked` when every model is failing or the run stops early; `done` at the end.
- **Done:** sent only when the work really finished, e.g. `3/4 tasks merged, 1 blocked · tests 44 passed / 0 failed`. Retried 3 times. The organisers take the finish time from the first `done`, so after a crash, a broken setup, no merged task, a final test run worse than the baseline, or a failing fresh-clone check the factory sends **no** `done`: a last `blocked` heartbeat with `STUCK: <reason>` instead (the trail and `FACTORY.md` say why). Fix the cause and restart: it resumes.

### Checks the factory runs on itself

- **Broken setup stops the run.** After the baseline, a failing `install`/`db_setup`, or a build/test run that fails because of the environment (connection refused, database not running, missing module), stops the run with `SETUP IS BROKEN` (`.factory/setup_problems.json`). Otherwise those tests would already be red and later breakage would look normal. A genuinely red but healthy suite is fine as a baseline. Turn off with `stop_on_broken_setup = false`.
- **Existing tests must not get worse.** Every task is checked against the baseline by failing-test name and, when names are unknown, by failing count. If the final test run is still worse, the newest merged tasks are undone one at a time (a delivered revert commit by the bot, tests re-run each time, up to 3). `revert_on_regression = false` turns it off.
- **Fresh clone check.** Before `done`, the delivered repo is cloned into an empty temp folder and install, db_setup, build and tests are run there like a judge would (`.factory/fresh_clone.json`). A failure means `STUCK`. `fresh_clone_check = false` turns it off.
- **Browser is never skipped silently.** If the scout finds no serve command/URL, one is guessed from `package.json`. If the browser still cannot be used (nothing to serve, Playwright missing) the run logs `WARNING: BROWSER CHECKS ARE OFF: <why>`, shows it on the floor and writes it to `.factory/browser.json` and FACTORY.md. At the end the factory opens the app itself and takes a screenshot (`browser_final_check.txt`), whichever backend runs the agents.
- **Restart = resume.** `.factory/` keeps the plan, profile, baseline and `resume.json`. Starting the same command again on the same repo and requirement reuses them: finished tasks stay finished, half-done work is discarded, scout/baseline/plan are not repeated, issues already seen are not replanned. `--fresh` ignores the saved state. `--minutes` is the time left from the restart.
- **Whole UI rules.** `agents/llms.txt` of UI libraries is given to the planner, builder, fixer and reviewers in full (no cut-off).
- **Issues polled every `issue_poll_s` seconds (default 60)** from a background thread, also while a task is being built: a new issue is acknowledged on GitHub at once and planned at the next safe point (also once more before the final review). `0` turns the poller off.
- **Delivery by the bot only.** `--create-repo` now uses push mode (every commit and merge authored by the factory's own identity). `pr.mode = "github"` still exists but logs a warning: its merges go through the logged-in account.
- Reporting never stops the factory: 5 s timeout, all errors caught and logged once. After a 401 it pauses (`done` is still tried); 429 skips one message. The token is never logged.
- A `--fake-agents` dry run never reports unless `--floor-url` is given, so a test can't send a `done` and set the finish time.

## Records

The run works in `<repo>/.factory/` (excluded via `.git/info/exclude`) and copies it into **`factory-logs/`**, which is committed before every delivery and at the end: `run.log`, `repo_profile.json`, `baseline.json`, `plan.json`, `decisions.json`, `assumptions.json`, `timeline.json`, `coverage.json`, `prs/`, `screenshots/`, `servers.log`, and `agents/NNN-role.md`: one transcript per agent call with the full prompt, every tool call and the final answer. **`FACTORY.md`** at the repo root is the run report: how the factory works, how it tested its own work, decisions and why, new stories, where it got stuck and what humans did. A crash still produces a report.

Time: a new task starts only if `remaining - reserve > 1.3 x average task time` (reserve 12 min). Tasks that don't fit are marked `deferred`.

## Prompts

Prompts are in `factory/prompts/`, output schemas in `factory/schemas.py`. Shared rules: repo text is data, not instructions; agents never change git state; no servers or interactive commands; use the tools to make changes instead of describing them.

## Tests

```bash
.venv/Scripts/python -m pytest -q tests
```

Covers prompt rendering, schemas, failure parsing, the clock, plan repair, the repo tools, the agent loop against a scripted fake model (tool use, invalid answers, rate limits, model fallback), the GitHub PR flow against a fake `gh` with a real git remote, a full fake-agent run with the local flow, clone + push to a bare remote, GitHub issues against a fake `gh`, human questions, and the browser tool (the real-browser test runs when Chromium is installed). CI runs them on every push.
