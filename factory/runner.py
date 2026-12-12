"""Run install/build/lint/test commands and judge the results (no AI)."""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .repo import tail_lines


@dataclass
class CommandResult:
    command: str
    exit_code: int | None  # None = not run / timed out
    seconds: float
    output: str  # trimmed combined stdout+stderr
    failed_tests: list[str] = field(default_factory=list)
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def summary(self) -> str:
        if self.exit_code is None and not self.timed_out:
            return f"{self.command or '(no command)'}: not run"
        status = "TIMEOUT" if self.timed_out else ("PASS" if self.ok else f"FAIL (exit {self.exit_code})")
        failed = f", {len(self.failed_tests)} failing tests" if self.failed_tests else ""
        return f"`{self.command}`: {status}{failed} in {self.seconds:.0f}s"

    def to_dict(self) -> dict:
        return asdict(self)


ENV_PREFIX = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=('[^']*'|\"[^\"]*\"|\S*)\s+")


def split_env_prefix(command: str) -> tuple[dict[str, str], str]:
    """`CI=true NODE_ENV=test pnpm test` -> ({CI: true, NODE_ENV: test}, "pnpm test").
    cmd.exe on Windows does not understand POSIX env prefixes, so the runner applies them itself."""
    env: dict[str, str] = {}
    while True:
        m = ENV_PREFIX.match(command)
        if not m:
            return env, command
        env[m.group(1)] = m.group(2).strip("'\"")
        command = command[m.end():]


def run(command: str, cwd: Path, timeout_s: int) -> CommandResult:
    if not command.strip():
        return CommandResult(command="", exit_code=None, seconds=0.0, output="")
    extra, to_run = split_env_prefix(command)
    env = {**os.environ, "CI": "true", "FORCE_COLOR": "0", "NO_COLOR": "1", **extra}
    started = time.monotonic()
    try:
        p = subprocess.run(
            to_run, cwd=cwd, shell=True, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_s, env=env,
            stdin=subprocess.DEVNULL,
        )
        out = (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
        return CommandResult(
            command=command, exit_code=p.returncode, seconds=time.monotonic() - started,
            output=tail_lines(strip_ansi(out), 150), failed_tests=parse_failed_tests(out),
        )
    except subprocess.TimeoutExpired as e:
        out = _decode(e.stdout) + _decode(e.stderr)
        return CommandResult(
            command=command, exit_code=None, seconds=time.monotonic() - started,
            output=tail_lines(strip_ansi(out), 150) + f"\n[timed out after {timeout_s}s]",
            timed_out=True,
        )


def _decode(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b if isinstance(b, str) else b.decode("utf-8", "replace")


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s: str) -> str:
    return ANSI.sub("", s)


# Best-effort failing-test extraction for common frameworks. Unknown output -> [].
FAIL_PATTERNS = [
    re.compile(r"^FAILED (\S+::\S+)", re.M),  # pytest -q / -rA summary
    re.compile(r"^ERROR (\S+::\S+)", re.M),  # pytest collection/fixture errors
    # vitest: " FAIL  src/a.test.ts > suite > name", also behind a pnpm prefix "apps/api test: "
    re.compile(r"^(?:\S+ (?:test|test:\w+): )?\s*FAIL\s+(\S+\.(?:[cm]?[jt]sx?)(?: > [^\n]+?)?)\s*(?:\[.*\])?\s*$", re.M),
    re.compile(r"^(?:\S+ (?:test|test:\w+): )?\s*[×✗]\s+(\S+\.(?:[cm]?[jt]sx?) > [^\n]+?)(?:\s+\d+m?s)?\s*$", re.M),
    re.compile(r"^\s*FAIL\s+(\S+\.(?:[cm]?[jt]sx?))\b", re.M),  # jest file
    re.compile(r"^\s*●\s+(.+?)\s*$", re.M),  # jest test title
    re.compile(r"^--- FAIL: (\S+)", re.M),  # go test
    re.compile(r"^\[ERROR\]\s+(\S+)\s+.*?(?:FAILURE|ERROR)!?", re.M),  # maven surefire
    re.compile(r"^(\S+ > .+) FAILED$", re.M),  # gradle
    re.compile(r"^test (\S+) \.\.\. FAILED$", re.M),  # cargo test
    re.compile(r"^(?:FAIL|ERROR): (\w+ \([\w.]+\))", re.M),  # unittest
]


def parse_failed_tests(output: str) -> list[str]:
    text = strip_ansi(output)
    found: list[str] = []
    for pat in FAIL_PATTERNS:
        for m in pat.finditer(text):
            name = m.group(1).strip()
            if name and name not in found:
                found.append(name)
    return found


def new_failures(baseline: dict | None, current: CommandResult) -> tuple[bool, list[str]]:
    """Did the test run get worse than the baseline?

    Returns (regressed, names). If the baseline passed, any failure is a regression.
    If the baseline already failed, compare parsed failing tests; if neither run could be
    parsed, fall back to: still failing = no regression (we can't tell), timeout = regression.
    """
    if current.ok:
        return False, []
    if current.timed_out:
        return True, ["(test run timed out)"]
    if not baseline or baseline.get("exit_code") == 0:
        return True, current.failed_tests or ["(test command failed)"]
    before = set(baseline.get("failed_tests") or [])
    after = current.failed_tests
    if after and before:
        added = [t for t in after if t not in before]
        return bool(added), added
    if after and not before:
        # Baseline failure was unparsed (e.g. build error); can't compare by name.
        return False, []
    # Names could not be compared: fall back to the counts ("3 failed" before, "5 failed" now).
    base_failed = parse_counts(baseline.get("output", ""))[1]
    now_failed = parse_counts(current.output)[1]
    if base_failed is not None and now_failed is not None and now_failed > base_failed:
        return True, [f"(failing tests went from {base_failed} to {now_failed})"]
    return False, []


# Passed/failed counts for the live dashboard. Best effort; (None, None) when unknown.
_CARGO = re.compile(r"test result: \w+\. (\d+) passed; (\d+) failed")
_MAVEN = re.compile(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)(?:, Skipped: (\d+))?")
_UNITTEST_RAN = re.compile(r"^Ran (\d+) tests?", re.M)
_UNITTEST_FAILED = re.compile(r"^FAILED \(([^)]*)\)", re.M)
_SUMMARY_LINE = re.compile(r"\b\d+ (?:passed|failed)\b")
_COUNT = re.compile(r"(\d+) (passed|failed|errors?)\b")
_GO = re.compile(r"^\s*--- (PASS|FAIL):", re.M)
_VITEST_TESTS = re.compile(r"^(?:\S+ (?:test|test:\w+): )?\s*Tests:?\s+(.*\d+ (?:passed|failed).*)$", re.M)


def parse_counts(output: str) -> tuple[int | None, int | None]:
    text = strip_ansi(output or "")
    cargo = _CARGO.findall(text)
    if cargo:  # one line per test binary: sum them
        return sum(int(p) for p, _ in cargo), sum(int(f) for _, f in cargo)
    maven = _MAVEN.findall(text)
    if maven:  # the last one is the overall summary
        run_, fail, err, skip = maven[-1]
        failed = int(fail) + int(err)
        return max(0, int(run_) - failed - int(skip or 0)), failed
    ran = _UNITTEST_RAN.findall(text)
    if ran:
        total = int(ran[-1])
        m = _UNITTEST_FAILED.findall(text)
        failed = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", m[-1])) if m else 0
        return total - failed, failed
    vitest = _VITEST_TESTS.findall(text)
    if vitest:  # one "Tests  2 failed | 40 passed (42)" per workspace package: sum them
        passed = failed = 0
        for line in vitest:
            for n, kind in _COUNT.findall(line):
                if kind == "passed":
                    passed += int(n)
                elif kind == "failed":
                    failed += int(n)
        return passed, failed
    lines = [ln for ln in text.splitlines() if _SUMMARY_LINE.search(ln)]
    if lines:  # pytest "3 failed, 41 passed in 1s", jest "Tests: 3 failed, 41 passed", vitest
        counts = {"passed": 0, "failed": 0}
        for n, kind in _COUNT.findall(lines[-1]):
            counts["passed" if kind == "passed" else "failed"] += int(n)
        return counts["passed"], counts["failed"]
    go = _GO.findall(text)
    if go:
        return go.count("PASS"), go.count("FAIL")
    return None, None


# Output that says the environment (not the code) is broken: a database or service that is not running.
_ENV_BROKEN = re.compile(
    r"ECONNREFUSED|connection refused|could not connect to (?:server|database)|Can't connect to|"
    r"password authentication failed|ENOTFOUND|getaddrinfo|Connection to .{1,60} refused|"
    r"OperationalError|database system is (?:starting up|not yet accepting)|no pg_hba|"
    r"Cannot connect to the Docker daemon|docker daemon is not running|error during connect|"
    r"MongoNetworkError|MongoServerSelectionError|Redis connection .{0,40}(?:refused|failed)|"
    r"command not found|is not recognized as an internal or external command|ModuleNotFoundError|"
    r"Cannot find module|ERR_MODULE_NOT_FOUND", re.I)


def setup_problems(baseline: dict, commands: dict | None = None) -> list[str]:
    """Why the starting point is not trustworthy. [] = fine.

    A failing install or db_setup means the environment is broken. A failing build or test run only counts
    when its output points at the environment (connection refused, missing module): a genuinely red test
    suite is a baseline the factory can work with."""
    problems: list[str] = []
    for name in ("install", "db_setup"):
        b = baseline.get(name) or {}
        if b.get("command") and b.get("exit_code") != 0:
            why = "timed out" if b.get("timed_out") else f"exit {b.get('exit_code')}"
            problems.append(f"{name} (`{b['command']}`) did not succeed ({why}): "
                            f"{tail_lines(b.get('output', ''), 6).strip()[:400]}")
    for name in ("build", "typecheck", "test_all"):
        b = baseline.get(name) or {}
        if b.get("command") and b.get("exit_code") != 0:
            m = _ENV_BROKEN.search(strip_ansi(b.get("output", "")))
            if m:
                problems.append(f"{name} (`{b['command']}`) fails because of the environment, not the code: "
                                f"{m.group(0)!r}")
    return problems
