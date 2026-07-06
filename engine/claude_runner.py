#!/usr/bin/env python3
"""Central, safety-enforcing wrapper around the headless `claude` CLI.

EVERY model stage in the harness goes through `run_claude`, so the research-only safeguards,
model tiering, TOOL policy, and BUDGET are enforced in exactly ONE place and cannot drift
per-stage (2026-07-05 architecture review, F1/F6):

  * The Alpaca ORDER tools are ALWAYS in --disallowed-tools (belt to the prompt's suspenders
    and the MCP server being paper-hardcoded). This harness never trades.
  * STAGE_POLICY additionally strips WRITE-capable tools (Write/Edit/Bash/...) and, where the
    stage doesn't need them, network/subagent tools — an assistant-tier model must never be
    ABLE to edit the judge's code, the registry, or a result file, whatever its prompt says.
    The doctrine's "no LLM overrides Python" is structural here, not behavioral.
  * STAGE_POLICY also pins the allowed MODEL TIERS per stage: assistant stages (scout /
    data_unlock / digest / translate) can never self-escalate to Opus; the frontier stages
    (refute / review) are the only place Opus is permitted. The model remains a REQUIRED arg.
  * A daily USD budget circuit breaker (read from the stage-attributed cost_log) refuses the
    call once today's spend crosses the cap — budgets are part of the constitution, enforced
    in the gateway rather than hoped for in .bat comments.
  * A hard wall-clock timeout bounds runtime (the Scout's main budget lever).

Mock mode (for tests + dry-runs — NEVER spends tokens): if `mock_path` is given, or the env
var ALPHA_MOCK_CLAUDE points at a directory, the wrapper reads a canned result envelope from
`<dir>/<stage>.json` instead of launching the CLI. A mocked result is tagged `mocked: true`
and its cost is whatever the canned envelope says (use 0 in fixtures so no fake spend lands in
production logs). Mocked calls bypass the budget breaker (they are free) but NOT the model-tier
check, so a mis-tiered caller fails loudly in tests too.

This module does not write any files; callers own persistence.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

# The three brokerage order/cancel tools — disallowed on every single call, no exceptions.
ORDER_TOOLS = ("mcp__alpaca-paper__alpaca_place_order",
               "mcp__alpaca-paper__alpaca_cancel_order",
               "mcp__alpaca-paper__alpaca_cancel_all_orders")

# Tools that can MUTATE the workspace (Bash/PowerShell can write via redirection — they count).
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "PowerShell")
# Subagent spawners: a stage that may not write must also not delegate to something that can.
AGENT_TOOLS = ("Task", "Agent")
NET_TOOLS = ("WebSearch", "WebFetch")

# Per-stage policy: which tools are stripped ON TOP of ORDER_TOOLS, and which model tiers the
# stage may use (substring match, so both "sonnet" and a full model id pass). Read-only tools
# (Read/Grep/Glob) stay available everywhere — the refuter must be able to read the report it
# is attacking. "validation" is the legacy model-wrapped cycle: it genuinely writes prereg and
# narrative files, so it keeps write tools; it is retired-by-default in research_worker (F6).
STAGE_POLICY = {
    "scout":       {"disallow": WRITE_TOOLS + AGENT_TOOLS, "models": ("sonnet", "haiku")},
    "data_unlock": {"disallow": WRITE_TOOLS + AGENT_TOOLS, "models": ("sonnet", "haiku")},
    "validation":  {"disallow": (), "models": ("sonnet", "haiku")},
    "refute":      {"disallow": WRITE_TOOLS + AGENT_TOOLS + NET_TOOLS, "models": ("opus", "sonnet")},
    "review":      {"disallow": WRITE_TOOLS + AGENT_TOOLS, "models": ("opus", "sonnet")},
    "digest":      {"disallow": WRITE_TOOLS + AGENT_TOOLS + NET_TOOLS, "models": ("haiku", "sonnet")},
    "translate":   {"disallow": WRITE_TOOLS + AGENT_TOOLS + NET_TOOLS, "models": ("sonnet", "haiku")},
}
# Unknown/future stages: strictest tool set, any model (fail-safe on capability, loud on cost).
_DEFAULT_POLICY = {"disallow": WRITE_TOOLS + AGENT_TOOLS + NET_TOOLS, "models": None}


def stage_policy(stage: str) -> dict:
    return STAGE_POLICY.get(stage, _DEFAULT_POLICY)


def _model_allowed(model: str, allowed) -> bool:
    if not allowed:
        return True
    m = (model or "").lower()
    return any(tier in m for tier in allowed)


# ------------------------------------------------------------------ budget circuit breaker
def _budget_cap(stage: str) -> tuple[float | None, float | None]:
    """(per-stage daily cap, total daily cap) in USD. None = disabled. Total defaults to $50 —
    a generous safety net (normal program spend is well under it); <=0 disables a cap."""
    def _read(name: str, default: str | None):
        raw = os.environ.get(name, default)
        if raw is None:
            return None
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None
    return (_read(f"ALPHA_BUDGET_USD_DAILY_{stage.upper()}", None),
            _read("ALPHA_BUDGET_USD_DAILY", "50"))


def _spent_today(stage: str) -> tuple[float, float]:
    """(today's spend for this stage, today's total spend) from the stage-attributed cost log."""
    log = Path(os.environ.get("ALPHA_STATE_DIR", str(_ROOT / "state"))) / "cost_log.jsonl"
    if not log.exists():
        return 0.0, 0.0
    today = _dt.date.today().isoformat()
    st_sum = tot = 0.0
    for ln in log.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not str(rec.get("captured_at", "")).startswith(today):
            continue
        c = rec.get("total_cost_usd")
        if not isinstance(c, (int, float)):
            continue
        tot += c
        if rec.get("stage") == stage:
            st_sum += c
    return st_sum, tot


def _budget_block_reason(stage: str) -> str | None:
    stage_cap, total_cap = _budget_cap(stage)
    if stage_cap is None and total_cap is None:
        return None
    spent_stage, spent_total = _spent_today(stage)
    if stage_cap is not None and spent_stage >= stage_cap:
        return (f"daily budget exhausted for stage '{stage}': ${spent_stage:.2f} >= "
                f"${stage_cap:.2f} (ALPHA_BUDGET_USD_DAILY_{stage.upper()})")
    if total_cap is not None and spent_total >= total_cap:
        return (f"daily TOTAL budget exhausted: ${spent_total:.2f} >= ${total_cap:.2f} "
                f"(ALPHA_BUDGET_USD_DAILY)")
    return None

_NUM_KEYS = ("total_cost_usd", "input_tokens", "output_tokens", "cache_read_input_tokens",
             "cache_creation_input_tokens", "duration_ms", "num_turns")


def _extract_usage(env: dict) -> dict:
    """Pull cost/token fields from a result envelope, defensive to CLI version drift."""
    out = {}
    usage = env.get("usage") if isinstance(env.get("usage"), dict) else {}
    for k in _NUM_KEYS:
        v = env.get(k, usage.get(k))
        if isinstance(v, (int, float)):
            out[k] = v
    model = env.get("model")
    if not model:
        mu = env.get("modelUsage")
        if isinstance(mu, dict) and mu:
            model = next(iter(mu))
    out["model"] = model or ""
    out.setdefault("total_cost_usd", 0.0)
    return out


def _result_text(env: dict) -> str:
    """The model's final text from a `--output-format json` envelope (or stream-json list)."""
    if isinstance(env, list):
        env = next((x for x in reversed(env) if isinstance(x, dict) and "result" in x), {})
    if isinstance(env, dict):
        for k in ("result", "text", "content"):
            v = env.get(k)
            if isinstance(v, str) and v.strip():
                return v
    return ""


def extract_json_array(text: str) -> list:
    """Tolerantly pull a JSON array of cards out of model text: a ```json fenced block, or the
    first balanced top-level [...] in the string. Returns [] if none parses."""
    if not text:
        return []
    # 1) fenced ```json ... ``` or ``` ... ```
    for m in re.finditer(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL):
        try:
            v = json.loads(m.group(1))
            if isinstance(v, list):
                return v
        except json.JSONDecodeError:
            pass
    # 2) first balanced [ ... ] scanning with a depth counter (handles nested objects/arrays)
    start = text.find("[")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    try:
                        v = json.loads(text[start:i + 1])
                        if isinstance(v, list):
                            return v
                    except json.JSONDecodeError:
                        break
        start = text.find("[", start + 1)
    return []


def extract_json_object(text: str) -> dict:
    """Tolerantly pull the FIRST balanced top-level JSON object out of model text (for the
    data-unlock planning result). Prefers a ```json fenced block. Returns {} if none parses."""
    if not text:
        return {}
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL):
        try:
            v = json.loads(m.group(1))
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        v = json.loads(text[start:i + 1])
                        if isinstance(v, dict):
                            return v
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return {}


def _mock_envelope(stage: str, mock_path: str | None) -> dict | None:
    path = None
    if mock_path:
        p = Path(mock_path)
        path = p / f"{stage}.json" if p.is_dir() else p
    else:
        env_dir = os.environ.get("ALPHA_MOCK_CLAUDE")
        if env_dir:
            p = Path(env_dir)
            path = p / f"{stage}.json" if p.is_dir() else p
    if path and path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {"type": "result", "result": "", "total_cost_usd": 0.0, "is_error": True}
    return None


def run_claude(prompt: str, *, model: str, stage: str, timeout_s: int = 1800,
               workdir: str | None = None, mock_path: str | None = None,
               extra_args: list[str] | None = None) -> dict:
    """Run one headless `claude` call (or a mock). Returns a uniform dict:
      {ok, mocked, model, stage, cost_usd, tokens{...}, duration_s, result_text, envelope, error}
    Never raises for an ordinary CLI failure/timeout — it returns ok=False with `error`."""
    workdir = workdir or os.environ.get("ALPHA_WORKDIR") or str(Path.cwd())
    t0 = time.time()
    policy = stage_policy(stage)

    # MODEL-TIER policy first (applies to mocks too, so a mis-tiered caller fails in tests):
    # assistant stages can never self-escalate to a frontier tier.
    if not _model_allowed(model, policy.get("models")):
        return {"ok": False, "mocked": False, "model": model, "stage": stage, "cost_usd": 0.0,
                "tokens": {}, "duration_s": round(time.time() - t0, 2), "result_text": "",
                "envelope": {}, "error": (f"model '{model}' not allowed for stage '{stage}' "
                                          f"(policy: {'/'.join(policy['models'])})")}

    mock = _mock_envelope(stage, mock_path)
    if mock is not None:
        usage = _extract_usage(mock)
        return {"ok": not mock.get("is_error", False), "mocked": True, "model": model,
                "stage": stage, "cost_usd": float(usage.get("total_cost_usd", 0.0)),
                "tokens": usage, "duration_s": round(time.time() - t0, 2),
                "result_text": _result_text(mock), "envelope": mock, "error": None}

    # SAFETY: in tests/dry-runs set ALPHA_REQUIRE_MOCK=1 so a missing fixture can NEVER silently
    # fall through to a real (token-spending) CLI call — it returns an error instead.
    if os.environ.get("ALPHA_REQUIRE_MOCK"):
        return {"ok": False, "mocked": False, "model": model, "stage": stage, "cost_usd": 0.0,
                "tokens": {}, "duration_s": round(time.time() - t0, 2), "result_text": "",
                "envelope": {}, "error": f"ALPHA_REQUIRE_MOCK set but no mock fixture for stage '{stage}'"}

    # BUDGET circuit breaker: only real (token-spending) calls count against the daily caps.
    block = _budget_block_reason(stage)
    if block:
        return {"ok": False, "mocked": False, "model": model, "stage": stage, "cost_usd": 0.0,
                "tokens": {}, "duration_s": round(time.time() - t0, 2), "result_text": "",
                "envelope": {}, "error": f"budget breaker: {block}"}

    # --disallowed-tools is variadic, so it MUST come last (mirrors the proven run_harness.bat).
    # ORDER_TOOLS always; the stage policy strips write/agent/net capability on top (F1).
    args = ["cmd", "/c", "claude", "-p", "--model", model, "--output-format", "json",
            "--permission-mode", "bypassPermissions", "--add-dir", workdir]
    args += list(extra_args or [])
    args += ["--disallowed-tools", *ORDER_TOOLS, *policy.get("disallow", ())]

    try:
        proc = subprocess.run(args, input=prompt, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout_s, cwd=workdir)
    except subprocess.TimeoutExpired:
        return {"ok": False, "mocked": False, "model": model, "stage": stage, "cost_usd": 0.0,
                "tokens": {}, "duration_s": round(time.time() - t0, 2), "result_text": "",
                "envelope": {}, "error": f"timeout after {timeout_s}s"}
    except FileNotFoundError as e:
        return {"ok": False, "mocked": False, "model": model, "stage": stage, "cost_usd": 0.0,
                "tokens": {}, "duration_s": round(time.time() - t0, 2), "result_text": "",
                "envelope": {}, "error": f"claude not found: {e}"}

    env = {}
    raw = (proc.stdout or "").strip()
    if raw:
        try:
            env = json.loads(raw)
        except json.JSONDecodeError:
            env = {"type": "result", "result": raw}     # plain text fallback
    usage = _extract_usage(env if isinstance(env, dict) else {})
    ok = proc.returncode == 0 and not (isinstance(env, dict) and env.get("is_error"))
    err = None if ok else (f"exit {proc.returncode}: " + (proc.stderr or "")[:500])
    return {"ok": ok, "mocked": False, "model": model, "stage": stage,
            "cost_usd": float(usage.get("total_cost_usd", 0.0)), "tokens": usage,
            "duration_s": round(time.time() - t0, 2),
            "result_text": _result_text(env), "envelope": env, "error": err}


if __name__ == "__main__":   # manual: echo a fixture path to sanity-check extraction
    txt = sys.stdin.read()
    print(json.dumps(extract_json_array(txt), indent=2)[:2000])
