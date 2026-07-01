#!/usr/bin/env python3
"""Central, safety-enforcing wrapper around the headless `claude` CLI.

EVERY model stage in the harness (Scout / Validation / Data-Unlock planning) goes through
`run_claude`, so the research-only safeguards and model tiering are enforced in exactly ONE
place and cannot drift per-stage:

  * The Alpaca ORDER tools are ALWAYS in --disallowed-tools (belt to the prompt's suspenders
    and the MCP server being paper-hardcoded). This harness never trades.
  * --permission-mode bypassPermissions + --add-dir <workdir> (headless, no prompts).
  * The model is a REQUIRED argument — there is no implicit default, and nothing here ever
    selects Opus. Opus is only ever reached as a survivor-verification SUBAGENT spawned from
    inside a validation cycle, never by this wrapper. (Spec: no stage self-escalates to Opus.)
  * A hard wall-clock timeout bounds runtime (the Scout's main budget lever).

Mock mode (for tests + dry-runs — NEVER spends tokens): if `mock_path` is given, or the env
var ALPHA_MOCK_CLAUDE points at a directory, the wrapper reads a canned result envelope from
`<dir>/<stage>.json` instead of launching the CLI. A mocked result is tagged `mocked: true`
and its cost is whatever the canned envelope says (use 0 in fixtures so no fake spend lands in
production logs).

This module does not write any files; callers own persistence.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# The three brokerage order/cancel tools — disallowed on every single call, no exceptions.
ORDER_TOOLS = ("mcp__alpaca-paper__alpaca_place_order",
               "mcp__alpaca-paper__alpaca_cancel_order",
               "mcp__alpaca-paper__alpaca_cancel_all_orders")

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

    # --disallowed-tools is variadic, so it MUST come last (mirrors the proven run_harness.bat).
    args = ["cmd", "/c", "claude", "-p", "--model", model, "--output-format", "json",
            "--permission-mode", "bypassPermissions", "--add-dir", workdir]
    args += list(extra_args or [])
    args += ["--disallowed-tools", *ORDER_TOOLS]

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
