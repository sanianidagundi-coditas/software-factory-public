"""Repository inspection and git helpers (no AI)."""

from __future__ import annotations

import subprocess
from pathlib import Path

SKIP_DIRS = {
    ".git", ".factory", "factory-logs", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build",
    "target", ".next", ".nuxt", "coverage", ".idea", ".vscode", ".gradle", ".mypy_cache",
    ".pytest_cache", ".tox", "vendor", "bin", "obj",
}

# marker file -> hint
MARKERS = {
    "package.json": "Node.js (npm/yarn/pnpm; check lockfile)",
    "package-lock.json": "npm",
    "yarn.lock": "yarn",
    "pnpm-lock.yaml": "pnpm",
    "pnpm-workspace.yaml": "pnpm workspace (monorepo: run package scripts with pnpm -C <dir> or --filter)",
    ".nvmrc": "Node version pinned (.nvmrc)",
    ".npmrc": "npm registry config (.npmrc; private registry may need a token in ~/.npmrc)",
    "compose.yaml": "docker compose services",
    "docker-compose.yaml": "docker compose services",
    "bun.lockb": "bun",
    "tsconfig.json": "TypeScript",
    "pyproject.toml": "Python (pyproject)",
    "requirements.txt": "Python (pip requirements)",
    "setup.py": "Python (setuptools)",
    "Pipfile": "Python (pipenv)",
    "poetry.lock": "Python (poetry)",
    "uv.lock": "Python (uv)",
    "pytest.ini": "pytest",
    "tox.ini": "tox",
    "go.mod": "Go modules",
    "Cargo.toml": "Rust (cargo)",
    "pom.xml": "Java (Maven)",
    "build.gradle": "JVM (Gradle)",
    "build.gradle.kts": "Kotlin/JVM (Gradle)",
    "Gemfile": "Ruby (bundler)",
    "composer.json": "PHP (composer)",
    "mix.exs": "Elixir (mix)",
    "Makefile": "make targets",
    "Dockerfile": "Docker",
    "docker-compose.yml": "docker compose services",
    ".github/workflows": "GitHub Actions CI",
    ".gitlab-ci.yml": "GitLab CI",
    "Jenkinsfile": "Jenkins CI",
}

KEY_FILE_NAMES = [
    "AGENTS.md", "CLAUDE.md", "README.md", "README.rst", "README", "CONTRIBUTING.md", "package.json", "pyproject.toml",
    "setup.cfg", "pytest.ini", "tox.ini", "Makefile", "go.mod", "Cargo.toml", "pom.xml",
    "build.gradle", "build.gradle.kts", "composer.json", "Gemfile", ".gitlab-ci.yml", "Jenkinsfile",
]


def trim(text: str, max_chars: int, *, keep: str = "head") -> str:
    if len(text) <= max_chars:
        return text
    note = f"\n... [trimmed {len(text) - max_chars} chars] ...\n"
    if keep == "tail":
        return note + text[-max_chars:]
    return text[:max_chars] + note


def tail_lines(text: str, n: int = 150) -> str:
    lines = text.splitlines()
    if len(lines) <= n:
        return text
    return f"... [{len(lines) - n} earlier lines trimmed]\n" + "\n".join(lines[-n:])


def file_tree(repo: Path, max_entries: int = 400) -> str:
    out: list[str] = []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError:
            return
        for p in entries:
            if len(out) >= max_entries:
                return
            if p.name in SKIP_DIRS and p.is_dir():
                continue
            rel = p.relative_to(repo).as_posix()
            out.append(("  " * depth) + (rel.split("/")[-1] + ("/" if p.is_dir() else "")))
            if p.is_dir():
                walk(p, depth + 1)

    walk(repo, 0)
    if len(out) >= max_entries:
        out.append(f"... (truncated at {max_entries} entries)")
    return "\n".join(out)


GLOB_MARKERS = {
    "vite.config.*": "Vite", "vitest.config.*": "Vitest", "vitest.workspace.*": "Vitest workspace",
    "drizzle.config.*": "Drizzle ORM (migrations)", "playwright.config.*": "Playwright tests",
}
WORKSPACE_GLOBS = ["apps/*/package.json", "packages/*/package.json", "services/*/package.json"]


def stack_hints(repo: Path) -> str:
    hints = [f"- {m}: {h}" for m, h in MARKERS.items() if (repo / m).exists()]
    for pattern, hint in GLOB_MARKERS.items():
        found = sorted({p.relative_to(repo).as_posix() for d in ("", "*/*/") for p in repo.glob(d + pattern)
                        if "node_modules" not in p.parts})
        if found:
            hints.append(f"- {', '.join(found[:6])}: {hint}")
    pkgs = workspace_packages(repo)
    if pkgs:
        hints.append(f"- workspace packages: {', '.join(pkgs)}")
    return "\n".join(hints) or "- (no known marker files found)"


def workspace_packages(repo: Path) -> list[str]:
    return sorted(p.parent.relative_to(repo).as_posix() for g in WORKSPACE_GLOBS for p in repo.glob(g))


def package_of(repo: Path, rel_file: str) -> tuple[str, str]:
    """Nearest folder with a package.json above `rel_file` (repo-relative), and the file's path
    relative to it: ("apps/api", "src/x.test.ts"). ("." , rel_file) when there is none below the root."""
    parts = rel_file.replace("\\", "/").split("/")
    for i in range(len(parts) - 1, 0, -1):
        d = "/".join(parts[:i])
        if (repo / d / "package.json").is_file():
            return d, "/".join(parts[i:])
    return ".", "/".join(parts)


def key_files(repo: Path, max_chars_each: int = 4000, max_total: int = 32000) -> str:
    paths = [repo / n for n in KEY_FILE_NAMES if (repo / n).is_file()]
    if (repo / "pnpm-workspace.yaml").is_file():
        paths.append(repo / "pnpm-workspace.yaml")
    paths += [repo / d / "package.json" for d in workspace_packages(repo)][:6]
    wf = repo / ".github" / "workflows"
    if wf.is_dir():
        paths += sorted(wf.glob("*.y*ml"))[:3]
    parts: list[str] = []
    total = 0
    for p in paths:
        body = trim(read_text(p), max_chars_each)
        block = f"===== {p.relative_to(repo).as_posix()} =====\n{body}\n"
        if total + len(block) > max_total:
            parts.append("... (more key files omitted)")
            break
        parts.append(block)
        total += len(block)
    return "\n".join(parts) or "(none found)"


UI_RULES_GLOBS = ["node_modules/*/agents/llms.txt", "node_modules/@*/*/agents/llms.txt",
                  "*/*/node_modules/*/agents/llms.txt", "*/*/node_modules/@*/*/agents/llms.txt"]


def ui_rules(repo: Path, max_chars: int | None = None) -> str:
    """Rules for coding agents that UI libraries ship inside their package (agents/llms.txt).
    Found by a generic search after install; deduplicated by package (a workspace may hold copies).
    The WHOLE file is given to the agents: a rule cut off at the end is a screen styled wrongly.
    `max_chars` is only for callers that really need a cap."""
    seen: dict[str, Path] = {}
    for pattern in UI_RULES_GLOBS:
        for p in sorted(repo.glob(pattern)):
            pkg = p.parent.parent.name if not p.parent.parent.parent.name.startswith("@") else \
                f"{p.parent.parent.parent.name}/{p.parent.parent.name}"
            seen.setdefault(pkg, p)
    parts = []
    for pkg, p in seen.items():
        rel = p.relative_to(repo).as_posix()
        full = p.with_name("llms-full.txt")
        extra = f". Fuller rules: {full.relative_to(repo).as_posix()}" if full.exists() else ""
        text = read_text(p)
        parts.append(f"===== {pkg} ({rel}){extra} =====\n{trim(text, max_chars) if max_chars else text}")
    return "\n\n".join(parts)


def guess_serve(repo: Path) -> tuple[str, str]:
    """Best guess of (serve command, web URL) from package.json when the scout found none.
    ("", "") when there is nothing to guess from."""
    import json
    import re

    def scripts_of(d: Path) -> dict:
        try:
            return json.loads((d / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError):
            return {}

    def port_of(script: str, default: int) -> int:
        m = re.search(r"(?:--port[= ]|-p[= ]|PORT=)(\d{2,5})", script)
        return int(m.group(1)) if m else default

    for d in [repo, *(repo / w for w in workspace_packages(repo))]:
        sc = scripts_of(d)
        for name in ("dev", "start", "serve"):
            script = sc.get(name)
            if not script:
                continue
            default = 3000
            if "vite" in script:
                default = 5173
            elif "next" in script or "react-scripts" in script:
                default = 3000
            elif "ng serve" in script:
                default = 4200
            elif "nuxt" in script:
                default = 3000
            elif "webpack" in script:
                default = 8080
            rel = d.relative_to(repo).as_posix()
            pm = "pnpm" if (repo / "pnpm-lock.yaml").exists() else ("yarn" if (repo / "yarn.lock").exists() else "npm")
            run_ = f"{pm} run {name}" if pm != "pnpm" else f"pnpm run {name}"
            cmd = run_ if rel == "." else f"{pm} --prefix {rel} run {name}" if pm == "npm" else f"cd {rel} && {run_}"
            return cmd, f"http://localhost:{port_of(script, default)}"
    if (repo / "manage.py").exists():
        return "python manage.py runserver 8000", "http://localhost:8000"
    return "", ""


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"(could not read: {e})"


def files_contents(repo: Path, rels: list[str], max_chars_each: int, max_total: int = 60000) -> str:
    parts: list[str] = []
    total = 0
    for rel in rels:
        p = (repo / rel).resolve()
        if repo.resolve() not in p.parents and p != repo.resolve():
            continue  # outside the repo
        if not p.is_file():
            parts.append(f"===== {rel} =====\n(does not exist yet)\n")
            continue
        block = f"===== {rel} =====\n{trim(read_text(p), max_chars_each)}\n"
        if total + len(block) > max_total:
            parts.append(f"===== {rel} =====\n(omitted to save space; open it yourself)\n")
            continue
        parts.append(block)
        total += len(block)
    return "\n".join(parts) or "(no files)"


# --- git --------------------------------------------------------------------

class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def is_git_repo(repo: Path) -> bool:
    return git(repo, "rev-parse", "--is-inside-work-tree", check=False) == "true"


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def is_clean(repo: Path) -> bool:
    return git(repo, "status", "--porcelain") == ""


def exclude_paths(repo: Path, patterns: list[str]) -> None:
    """Add patterns to .git/info/exclude (local ignore, never committed)."""
    exclude = Path(git(repo, "rev-parse", "--git-path", "info/exclude"))
    if not exclude.is_absolute():
        exclude = repo / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    have = set(current.splitlines())
    new = [p if p.startswith("/") or p == ".factory/" else "/" + p for p in patterns]
    new = [p for p in new if p not in have]
    if new:
        with exclude.open("a", encoding="utf-8") as f:
            f.write(("" if current.endswith("\n") or not current else "\n") + "\n".join(new) + "\n")


def exclude_factory_dir(repo: Path) -> None:
    exclude_paths(repo, [".factory/"])


def diff_since(repo: Path, base: str) -> str:
    """Committed + uncommitted + untracked changes since `base`."""
    git(repo, "add", "-A", "--intent-to-add")  # so new files show in the diff
    return git(repo, "diff", base, "--", ".", ":(exclude).factory")


def changed_files(repo: Path, base: str) -> list[str]:
    git(repo, "add", "-A", "--intent-to-add")
    out = git(repo, "diff", "--name-only", base, "--", ".", ":(exclude).factory")
    return [l for l in out.splitlines() if l]


def commit_all(repo: Path, message: str, log=print) -> str | None:
    git(repo, "add", "-A")
    return commit_staged(repo, message, log)


def commit_staged(repo: Path, message: str, log=print) -> str | None:
    """Commit what is staged, after the secret guard. None when there is nothing to commit."""
    from .secrets_guard import SecretLeak, check_staged
    try:
        check_staged(repo, log=log)
    except SecretLeak as e:
        git(repo, "reset", "-q", check=False)
        raise GitError(str(e)) from e
    if git(repo, "diff", "--cached", "--name-only") == "":
        return None
    git(repo, "commit", "-q", "-m", message)
    return head(repo)


def reset_to(repo: Path, sha: str) -> None:
    git(repo, "reset", "-q", "--hard", sha)
    git(repo, "clean", "-fdq", "-e", ".factory/")


def has_remote(repo: Path) -> bool:
    return git(repo, "remote", "get-url", "origin", check=False) != ""


def set_identity(repo: Path, name: str, email: str) -> None:
    """The factory's own git name for every commit and merge (repo-local config only)."""
    git(repo, "config", "user.name", name)
    git(repo, "config", "user.email", email)


def authed_url(url: str, token: str) -> str:
    """https://github.com/o/r(.git) -> https://x-access-token:TOKEN@github.com/o/r.git. Others unchanged."""
    if not token or not url.startswith("https://") or "@" in url.split("/")[2]:
        return url
    return "https://x-access-token:" + token + "@" + url[len("https://"):]


def clone(url: str, dest: Path, token: str = "") -> Path:
    """Clone `url` into `dest` (or reuse it if it is already a clone). A token is used for private
    HTTPS repos; SSH URLs use the machine's SSH key. The token is never left in .git/config."""
    if dest.exists() and is_git_repo(dest):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(["git", "clone", "-q", authed_url(url, token), str(dest)], capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        err = (p.stderr or p.stdout).replace(token, "***") if token else (p.stderr or p.stdout)
        raise GitError(f"git clone failed: {err.strip()[:400]}")
    if token:
        # Keep pushing working without storing the token: a per-repo credential helper reads it
        # from the environment at push time.
        git(dest, "remote", "set-url", "origin", url)
        git(dest, "config", "credential.helper", "")
        git(dest, "config", "--add", "credential.helper",
            "!f() { echo username=x-access-token; echo password=$GITHUB_TOKEN; }; f")
    return dest


def _gh(*args: str) -> str:
    p = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=120)
    if p.returncode != 0:
        raise GitError(f"gh {' '.join(args[:3])} failed: {(p.stderr or p.stdout).strip()[:300]}")
    return (p.stdout or "").strip()


def github_slug(remote_url: str) -> str:
    """owner/repo from a GitHub remote URL ('' if it isn't one)."""
    import re
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", remote_url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def create_own_repo(repo: Path, name: str, visibility: str = "private", gh=None, url: str = "",
                    log=print) -> str:
    """Move a fresh clone over to a repository of the logged-in GitHub account.

    Creates <me>/<name> with `gh` (or reuses it), renames the clone's origin to `upstream`, adds the new
    repository as `origin` and pushes the current branch, so all later work goes there. Running it again
    on the same clone does nothing new. Returns the new repository's HTTPS URL.
    """
    gh = gh or _gh
    owner = gh("api", "user", "--jq", ".login").strip()
    if not owner:
        raise GitError("gh is not logged in (run `gh auth login`)")
    slug = f"{owner}/{name}"
    target = url or f"https://github.com/{slug}.git"
    origin = git(repo, "remote", "get-url", "origin", check=False)
    if origin.rstrip("/").removesuffix(".git") == target.rstrip("/").removesuffix(".git"):
        log(f"own repo: origin is already {slug}")
        return target
    try:
        gh("repo", "view", slug, "--json", "name")
        log(f"own repo: {slug} exists already, using it")
    except GitError:
        gh("repo", "create", slug, f"--{visibility}")
        log(f"own repo: created {slug} ({visibility})")
    if origin and not git(repo, "remote", "get-url", "upstream", check=False):
        git(repo, "remote", "rename", "origin", "upstream")
    else:
        git(repo, "remote", "remove", "origin", check=False)
    git(repo, "remote", "add", "origin", target)
    # gh prefers a remote called `upstream` when it picks the repo for `gh pr ...`; this is what
    # `gh repo set-default` writes, so PRs always go to the new repo.
    git(repo, "config", "remote.origin.gh-resolved", "base")
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    git(repo, "push", "-q", "-u", "origin", f"{branch}:{branch}")
    log(f"own repo: pushed {branch} to {slug}; the original stays as remote 'upstream'")
    return target


def push(repo: Path, branch: str) -> str:
    p = subprocess.run(
        ["git", "push", "-q", "-u", "origin", branch], cwd=repo, capture_output=True, text=True
    )
    return "ok" if p.returncode == 0 else f"failed: {p.stderr.strip()[:300]}"


def log_oneline(repo: Path, base: str) -> str:
    return git(repo, "log", "--oneline", "--no-decorate", f"{base}..HEAD") or "(no commits yet)"
