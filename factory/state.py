"""Everything the run records under <repo>/.factory/."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class State:
    def __init__(self, repo: Path):
        self.dir = repo / ".factory"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.dir / "run.log"
        self.timeline: list[dict[str, str]] = []
        self.assumptions: list[dict[str, str]] = []
        self.decisions: list[dict[str, str]] = []  # questions on unclear points and who answered
        self.total_cost_usd = 0.0
        self.tokens_in = 0
        self.tokens_out = 0
        self.llm_calls = 0
        self._usage: dict[str, dict[str, Any]] = {}  # model -> running totals
        self._usage_lock = threading.Lock()  # read by the floor heartbeat thread
        self._agent_calls = 0

    def restore(self) -> None:
        """Pick up the timeline, assumptions and decisions of an earlier run of this repo (a restart)."""
        self.timeline = self.load_json("timeline.json", []) or []
        self.assumptions = self.load_json("assumptions.json", []) or []
        self.decisions = self.load_json("decisions.json", []) or []

    # --- log ---------------------------------------------------------------
    def log(self, message: str, *, milestone: bool = False) -> None:
        line = f"{now_iso()} {message}"
        print(line, flush=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        if milestone:
            self.timeline.append({"time": now_iso(), "event": message})
            self.save_json("timeline.json", self.timeline)

    def add_assumptions(self, source: str, items: list[str] | None) -> None:
        for item in items or []:
            if item.strip():
                self.assumptions.append({"source": source, "assumption": item.strip()})
        self.save_json("assumptions.json", self.assumptions)

    def add_decision(self, question: str, answer: str, decided_by: str, why: str = "") -> None:
        self.decisions.append({"time": now_iso(), "question": question, "answer": answer,
                               "decided_by": decided_by, "why": why})
        self.save_json("decisions.json", self.decisions)
        self.log(f"decision ({decided_by}): {question} -> {answer}", milestone=True)

    # --- usage ---------------------------------------------------------------
    def add_usage(self, model: str, input_tokens: int, output_tokens: int, *, calls: int = 1,
                  cost_usd: float | None = None, cache_read_tokens: int = 0) -> None:
        with self._usage_lock:
            self.llm_calls += calls
            self.tokens_in += input_tokens
            self.tokens_out += output_tokens
            u = self._usage.setdefault(model, {"model": model, "input_tokens": 0, "output_tokens": 0})
            u["input_tokens"] += input_tokens
            u["output_tokens"] += output_tokens
            if cache_read_tokens:
                u["cache_read_tokens"] = u.get("cache_read_tokens", 0) + cache_read_tokens
            if cost_usd is not None:
                u["cost_usd"] = round(u.get("cost_usd", 0.0) + cost_usd, 6)

    def usage_report(self) -> dict[str, Any]:
        """Running totals in the Factory Floor `usage` shape."""
        with self._usage_lock:
            if not self._usage:
                return {}
            return {"llm_calls": self.llm_calls, "by_model": [dict(u) for u in self._usage.values()][:20]}

    # --- agent transcripts ----------------------------------------------------
    def save_transcript(self, role: str, prompt: str, messages: list[dict[str, Any]] | None,
                        result: Any, error: str = "") -> None:
        """One Markdown file per agent call: the prompt, every turn and tool call, and the answer."""
        self._agent_calls += 1
        d = self.dir / "agents"
        d.mkdir(exist_ok=True)
        out = [f"# Agent call {self._agent_calls}: {role}", f"_{now_iso()}_", ""]
        if error:
            out += [f"**FAILED:** {error}", ""]
        out += ["## Prompt", "", prompt, ""]
        for m in messages or []:
            if m.get("role") == "user" and m.get("content") == prompt:
                continue
            who = m.get("role", "?")
            body = m.get("content") or ""
            if not isinstance(body, str):
                body = json.dumps(body, ensure_ascii=False)
            calls = m.get("tool_calls") or []
            out.append(f"## {who}" + (f" ({m.get('name') or m.get('tool_call_id', '')})" if who == "tool" else ""))
            if body:
                out += ["", body[:20000]]
            for c in calls:
                fn = c.get("function", {}) if isinstance(c, dict) else {}
                out += ["", f"-> tool `{fn.get('name')}` {str(fn.get('arguments', ''))[:4000]}"]
            out.append("")
        if result is not None:
            text = result if isinstance(result, str) else json.dumps(result, indent=2, ensure_ascii=False)
            out += ["## Final answer", "", "```", text, "```"]
        (d / f"{self._agent_calls:03d}-{role}.md").write_text("\n".join(out) + "\n", encoding="utf-8")

    # --- json files --------------------------------------------------------
    def save_json(self, name: str, data: Any) -> None:
        tmp = self.dir / (name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / name)

    def load_json(self, name: str, default: Any = None) -> Any:
        p = self.dir / name
        if not p.exists():
            return default
        return json.loads(p.read_text(encoding="utf-8"))

    def save_text(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")
