#!/usr/bin/env python3
"""Per-stage token-usage + cost accounting for the harness.

Two jobs, kept separate so the orchestrator can attribute spend BY STAGE:
  * `log_cost(info, stage)` — append one line to <state>/cost_log.jsonl tagged with the stage
    ("scout" | "validation" | "data_unlock"). This is the cumulative, program-wide spend ledger
    that build_report reads to show spend-by-stage.
  * `attach_to_cycle(info)` — write usage.json into the cycle dir a validation run just produced
    and re-render its report + the index (so the cost shows on the report). No cost_log write.

The model inside a run can't report its own final token count (its turn isn't over), so the
WRAPPER captures usage from the `--output-format json` envelope and passes it here. Defensive
about the envelope shape — Claude Code's fields have shifted across versions.

Back-compat CLI (still used for a manual validation run):
  python attach_usage.py <run_result.json> [--stage validation]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
REPORTS = Path(os.environ.get("ALPHA_REPORTS_DIR", str(ROOT / "reports")))

_NUM_KEYS = ("total_cost_usd", "input_tokens", "output_tokens",
             "cache_read_input_tokens", "cache_creation_input_tokens",
             "duration_ms", "num_turns")
_STR_KEYS = ("model", "session_id")
# refute/digest split out of "validation" and review/translate added 2026-07-05 (F1/F5) so the
# spend-by-stage panel attributes frontier-tier spend honestly. build_report/dashboard aggregate
# whatever stage strings appear, so extending this tuple is the only change needed.
STAGES = ("scout", "validation", "data_unlock", "refute", "digest", "review", "translate")


def _state_dir() -> Path:
    return Path(os.environ.get("ALPHA_STATE_DIR", str(ROOT / "state")))


def _cost_log() -> Path:
    return _state_dir() / "cost_log.jsonl"


def _extract(result: dict) -> dict:
    """Pull usage fields from the top-level result, falling back to a nested `usage` dict.
    Top-level totals are authoritative for a single run; we do NOT sum per-turn entries."""
    out = {}
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    for k in _NUM_KEYS:
        v = result.get(k, usage.get(k))
        if isinstance(v, (int, float)):
            out[k] = v
    for k in _STR_KEYS:
        if isinstance(result.get(k), str) and result[k]:
            out[k] = result[k]
    if "model" not in out:                 # newer CLI: model id is the key of `modelUsage`
        mu = result.get("modelUsage")
        if isinstance(mu, dict) and mu:
            out["model"] = next(iter(mu))
    return out


def _parse_run(run_path: Path) -> dict:
    raw = run_path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    obj = json.loads(raw)
    if isinstance(obj, list):            # stream-json: last object with cost/usage wins
        obj = next((x for x in reversed(obj)
                    if isinstance(x, dict) and ("total_cost_usd" in x or "usage" in x)), {})
    return _extract(obj if isinstance(obj, dict) else {})


def parse_usage(src) -> dict:
    """Accept a result-envelope dict OR a path to a run.json; return the usage dict."""
    if isinstance(src, dict):
        return _extract(src)
    return _parse_run(Path(src))


def _target_cycle():
    dirs = [d for d in REPORTS.glob("CYCLE_*") if (d / "_cycle_results.json").exists()]
    return max(dirs, key=lambda d: d.stat().st_mtime) if dirs else None


def log_cost(info: dict, stage: str, *, cycle_id: str | None = None) -> Path:
    """Append one spend record to <state>/cost_log.jsonl, tagged by stage. The single source of
    truth for cumulative program spend (build_report sums it by stage)."""
    rec = {"captured_at": _dt.datetime.now().isoformat(timespec="seconds"),
           "stage": stage if stage in STAGES else "other", "cycle_id": cycle_id, **info}
    sd = _state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    with _cost_log().open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return _cost_log()


def attach_to_cycle(info: dict, *, rebuild: bool = True):
    """Write usage.json into the latest validation cycle dir and re-render its report + index.
    Returns the cycle dir (or None if no cycle was produced). Does NOT touch cost_log."""
    cy = _target_cycle()
    if not cy:
        return None
    rec = {"cycle_id": cy.name, "captured_at": _dt.datetime.now().isoformat(timespec="seconds"), **info}
    (cy / "usage.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
    if rebuild:
        try:
            import build_report as BR
            BR.build_cycle(cy.name)
            BR.build_index()
        except Exception as e:
            print(f"attach_usage: wrote usage.json but report rebuild failed: {e!r}")
    return cy


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_json", help="path to the claude --output-format json result")
    ap.add_argument("--stage", default="validation", choices=STAGES)
    a = ap.parse_args(argv)
    try:
        info = parse_usage(a.run_json)
    except Exception as e:
        print(f"attach_usage: could not parse {a.run_json}: {e!r}")
        info = {}
    cy = attach_to_cycle(info)
    log_cost(info, a.stage, cycle_id=cy.name if cy else None)
    print(f"attach_usage[{a.stage}]: cost=${info.get('total_cost_usd', '?')} "
          f"cycle={cy.name if cy else '-'} in={info.get('input_tokens', '?')} "
          f"out={info.get('output_tokens', '?')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
