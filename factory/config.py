"""Run configuration. Defaults can be overridden by a TOML file (see factory.example.toml)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from .open_agent import LLMSettings

# The organizers' endpoint serves one model. To use OpenRouter free models instead, set [llm]
# base_url / api_key_env / models in factory.toml (see factory.example.toml; `python -m factory.models`).
DEFAULT_MODELS = ["qwen3-coder-next"]

# Only used with backend = "claude" (Claude Agent SDK).
CLAUDE_STRONG = "claude-opus-5-5"
CLAUDE_ROUTINE = "claude-sonnet-5-5"

# Tools per role for the Claude backend (the open-model backend uses factory/tools.py).
READ_TOOLS = ["Read", "Glob", "Grep"]
WRITE_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Bash"]
ROLE_TOOLS: dict[str, list[str]] = {
    "scout": READ_TOOLS + ["Bash"],
    "planner": READ_TOOLS,
    "builder": WRITE_TOOLS,
    "fixer": WRITE_TOOLS,
    "review_task": READ_TOOLS,
    "review_final": READ_TOOLS,
    "replanner": [],
    "reporter": [],
}
DENIED_COMMANDS = [
    "Bash(git commit*)", "Bash(git push*)", "Bash(git reset*)", "Bash(git checkout*)",
    "Bash(git switch*)", "Bash(git stash*)", "Bash(git rebase*)", "Bash(git merge*)",
    "Bash(git clean*)", "Bash(rm -rf*)",
]
STRONG_ROLES = ("planner", "replanner", "review_final")


@dataclass
class RoleConfig:
    model: str | None = None  # open backend: tried first, then llm.models; claude backend: the model
    effort: str | None = None  # claude backend only
    max_turns: int = 40
    max_budget_usd: float | None = None  # claude backend only


@dataclass
class PRConfig:
    # push: merge each task branch locally (as the factory's own git identity) and push the base
    #       branch to origin, so no commit or merge is ever authored by a person's GitHub account.
    # github: one GitHub pull request per task, merged with `gh` (merges show the gh account).
    # local: local merges only, nothing pushed.  auto: push if there is an 'origin' remote, else local.
    mode: str = "auto"
    base_branch: str = ""  # empty = the branch checked out when the run starts
    merge_method: str = "squash"  # squash | merge | rebase
    checks_timeout_s: int = 600  # wait this long for GitHub checks on each PR
    admin_merge: bool = False  # use `gh pr merge --admin` (bypasses branch protection)


@dataclass
class Config:
    backend: str = "openai"  # openai (any OpenAI-compatible endpoint) | claude
    llm: LLMSettings = field(default_factory=lambda: LLMSettings(models=list(DEFAULT_MODELS)))
    pr: PRConfig = field(default_factory=PRConfig)
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    fixer_attempts: int = 2
    agent_retries: int = 1
    command_timeout_s: int = 900
    reserve_minutes: float = 12.0
    first_task_estimate_minutes: float = 10.0
    max_tasks: int = 12
    max_prompt_file_chars: int = 12_000
    max_diff_chars: int = 40_000
    # Every commit and merge the factory makes uses this identity (set in the target repo's local config).
    git_name: str = "Software Factory Bot"
    git_email: str = "software-factory-bot@users.noreply.github.com"
    ask_human: bool = True  # ask the planner's open questions in the console (Floor: waiting_on_human)
    human_timeout_s: float = 300  # then go on with the planner's default answer
    # No human input at all: open questions take the planner's default at once (still recorded in
    # decisions.json and FACTORY.md as "factory default"). Also set by --hands-off.
    hands_off: bool = False
    # Look for new GitHub issues this often (seconds) in the background, also while a task is running.
    # They are queued, acknowledged on the issue at once and planned at the next safe point. 0 = off.
    issue_poll_s: float = 60.0
    # A broken starting point (install fails, database not running) makes every later "no new failures"
    # check meaningless, so stop and say so instead of building on it.
    stop_on_broken_setup: bool = True
    # Before saying `done`: clone the delivered repo fresh into a temp folder, install, build and test.
    fresh_clone_check: bool = True
    # Undo the newest merged tasks when the final test run is worse than the baseline.
    revert_on_regression: bool = True

    def role(self, name: str) -> RoleConfig:
        return self.roles.get(name) or RoleConfig()

    def models_for(self, role: str) -> list[str]:
        """Open backend: the role's own model first, then the shared fallback chain."""
        first = self.role(role).model
        chain = list(self.llm.models)
        return ([first] if first else []) + [m for m in chain if m != first]

    def claude_model_for(self, role: str) -> str:
        return self.role(role).model or (CLAUDE_STRONG if role in STRONG_ROLES else CLAUDE_ROUTINE)

    def fill_from_env(self) -> None:
        """Endpoint settings that are not in factory.toml come from the environment / .env."""
        if not self.llm.base_url:
            self.llm.base_url = os.environ.get("LLM_BASE_URL", "").strip()
        if os.environ.get("LLM_MODELS", "").strip() and self.llm.models == list(DEFAULT_MODELS):
            self.llm.models = [m.strip() for m in os.environ["LLM_MODELS"].split(",") if m.strip()]
        if os.environ.get("LLM_FREE_ENDPOINT", "").strip().lower() in ("1", "true", "yes"):
            self.llm.free_endpoint = True

    @classmethod
    def load(cls, path: Path | None) -> "Config":
        cfg = cls(roles={r: _default_role(r) for r in ROLE_TOOLS})
        if path is None:
            cfg.fill_from_env()
            return cfg
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        for key, value in data.items():
            if key == "roles":
                for role, overrides in value.items():
                    _apply(cfg.roles.setdefault(role, RoleConfig()), overrides, f"roles.{role}")
            elif key in ("llm", "pr"):
                _apply(getattr(cfg, key), value, key)
            elif key in {f.name for f in fields(cls)}:
                setattr(cfg, key, value)
            else:
                raise ValueError(f"Unknown setting {key}")
        cfg.fill_from_env()
        if cfg.hands_off:
            cfg.ask_human = False
        if cfg.backend not in ("openai", "claude"):
            raise ValueError("backend must be 'openai' or 'claude'")
        if cfg.pr.mode not in ("auto", "push", "github", "local"):
            raise ValueError("pr.mode must be auto, push, github or local")
        return cfg


def _apply(obj: object, overrides: dict, where: str) -> None:
    names = {f.name for f in fields(obj)}  # type: ignore[arg-type]
    for k, v in overrides.items():
        if k not in names:
            raise ValueError(f"Unknown setting {where}.{k}")
        setattr(obj, k, v)


def _default_role(role: str) -> RoleConfig:
    if role in STRONG_ROLES:
        return RoleConfig(effort="medium", max_turns=30, max_budget_usd=2.0)
    if role in ("builder", "fixer"):
        return RoleConfig(effort="medium", max_turns=50, max_budget_usd=1.5)
    if role == "reporter":
        return RoleConfig(effort="medium", max_turns=3, max_budget_usd=0.5)
    return RoleConfig(effort="medium", max_turns=30, max_budget_usd=1.0)
