#!/usr/bin/env python3
"""Track B — deterministic, ZERO-TOKEN triage of the idea inbox.

Runs every scheduler tick AFTER the Scout (Track A) and BEFORE any expensive validation.
It reads the (scout-appended) inbox, normalizes every card (card_schema), and sorts each into
exactly one bucket using only the registry + the panel block list — no model call:

  TEST_NOW          fresh, on-panel, non-duplicate, testable design, priority >= threshold,
                    all required inputs already exist on the factor_lab panel.
  DATA_UNLOCK       promising but blocked by missing data (category needs_data); handed to
                    Track C (data_unlock_manager) instead of being silently re-tested forever.
  WATCHLIST         on-panel + testable but below the priority bar (or flagged to verify later).
  REJECT_DUPLICATE  already tested / materially equivalent to a prior NO_PASS (registry exact
                    canonical or dedup key, a completed cycle, a fuzzy match to a terminal
                    verdict, or a duplicate of an earlier card in the same pass).
  REJECT_UNTESTABLE vague or not PIT-testable: monitor-only, no design, unknown design type.

The orchestrator runs a FULL validation cycle ONLY when >=1 TEST_NOW card exists. There is no
starvation guard here: a drained inbox simply yields zero TEST_NOW and validation is skipped
(the Scout still ran this tick, so the program keeps searching at bounded cost).

Decisions are persisted to <state>/triage_log.jsonl (one record per run, machine-readable).

  python triage_inbox.py                 # classify, print a table, append a triage_log record
  python triage_inbox.py --json          # emit the full decision JSON to stdout
  python triage_inbox.py --no-log        # don't append to triage_log.jsonl (dry inspection)

Env: ALPHA_STATE_DIR (default alpha_harness/state), ALPHA_TRIAGE_MIN_PRIORITY (default 6),
     ALPHA_TRIAGE_FUZZY_MIN (default 3), ALPHA_REGISTRY_FILE (registry isolation for tests).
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
import registry as REG          # noqa: E402
import card_schema as CARD      # noqa: E402

# Must mirror combo_signals.build_signal's dispatch — an unknown type can't be built/tested.
KNOWN_DESIGN_TYPES = {"raw", "blend", "conditional", "interact", "orthogonalize",
                      "macro_blend", "disp_tilt"}
TERMINAL = {"NO_PASS", "MARGINAL", "PASS", "DEAD", "SURVIVES"}
BUCKETS = ("TEST_NOW", "DATA_UNLOCK", "WATCHLIST", "REJECT_DUPLICATE", "REJECT_UNTESTABLE")


def _state_dir() -> Path:
    return Path(os.environ.get("ALPHA_STATE_DIR", str(ROOT / "state")))


def _min_priority() -> int:
    return int(os.environ.get("ALPHA_TRIAGE_MIN_PRIORITY", "6"))


def _fuzzy_min() -> int:
    return int(os.environ.get("ALPHA_TRIAGE_FUZZY_MIN", "3"))


def load_inbox(path: Path | None = None) -> list[dict]:
    path = path or (_state_dir() / "idea_inbox.jsonl")
    if not path.exists():
        return []
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    return out


def _completed_cycles() -> set[str]:
    reports = ROOT / "reports"
    return {d.name for d in reports.glob("CYCLE_*") if (d / "_cycle_results.json").exists()}


def _exact_registry_dup(card: dict, design: dict, *, seen_canon: set[str], seen_dedup: set[str],
                        done_cycles: set[str]) -> tuple[str, str] | None:
    """Reliable (no-false-positive) dedup: same canonical design key, same registry dedup_key,
    or the card's own completed cycle. Applies to EVERY card."""
    bt = card.get("bt") if isinstance(card.get("bt"), dict) else {}
    if isinstance(design, dict) and design and REG.canonical_key(design, bt) in seen_canon:
        return "registry_canonical_dup", "exact canonical design already tested"
    fam = (card.get("family") or "other").strip().lower()
    spec = card.get("signal_spec") or (json.dumps(design, sort_keys=True) if design else card.get("title", ""))
    if REG.dedup_key(fam, spec) in seen_dedup:
        return "registry_dedup_dup", "registry dedup_key already tested"
    if card.get("cycle_id") and card.get("cycle_id") in done_cycles:
        return "completed_cycle", f"card's cycle {card.get('cycle_id')} already ran"
    return None


def _fuzzy_registry_dup(card: dict, design: dict, fuzzy_min: int) -> tuple[str, str] | None:
    """Token-overlap match to a prior TERMINAL verdict. Only meaningful for on-panel designs
    (a missing-data idea is NOT 'materially equivalent' to an on-panel NO_PASS), so we call this
    ONLY on the on-panel path to avoid false-positive rejections of genuine data unlocks."""
    fam = (card.get("family") or "other").strip().lower()
    spec = card.get("signal_spec") or json.dumps(design, sort_keys=True)
    text = " ".join(str(card.get(k, "")) for k in ("id", "title", "novelty", "mechanism"))
    res = REG.check(fam, spec, text)
    if res.get("already_tested"):
        return "registry_exact", "registry exact match (already tested)"
    for f in res.get("fuzzy", []):
        if f.get("verdict") in TERMINAL and (f.get("overlap", 0) or 0) >= fuzzy_min:
            return ("fuzzy_terminal_dup",
                    f"fuzzy match (overlap {f.get('overlap')}) to {f.get('idea_id')} [{f.get('verdict')}]")
    return None


def classify(card: dict, *, recs: list[dict], seen_canon: set[str], seen_dedup: set[str],
             done_cycles: set[str], seen_fp: set[str], panel: set[str],
             min_priority: int, fuzzy_min: int) -> tuple[str, str, str]:
    """Return (bucket, reason_code, reason) for ONE normalized card. Pure function of its args
    so it is trivially unit-testable.

    Order: (1) reject genuinely untestable noise / non-PIT-safe; (2) reject reliable duplicates
    (in-pass + EXACT registry, applied to all); (3) route needs-data to Track C (data exists ->
    fall through to on-panel); (4) monitor-only -> watchlist; (5) on-panel: fuzzy-dedup, then
    engine-extension / missing-input / low-priority -> watchlist|unlock, else TEST_NOW."""
    cat = card.get("category")
    design = card.get("design") or {}
    dtype = design.get("type") if isinstance(design, dict) else None
    has_design = isinstance(design, dict) and bool(design)
    has_idea = has_design or bool(card.get("hypothesis") or card.get("mechanism"))

    # 1) untestable noise / explicitly not PIT-safe -------------------------
    if card.get("pit_safe") is False or card.get("non_pit") is True:
        return "REJECT_UNTESTABLE", "non_pit_safe", "card flagged as not point-in-time safe"
    if not has_idea:
        return "REJECT_UNTESTABLE", "vague", "no design, hypothesis, or mechanism to act on"

    # 2) reliable duplicates (no false positives) ---------------------------
    fp = card.get("fingerprint") or CARD.fingerprint(card)
    if fp in seen_fp:
        return "REJECT_DUPLICATE", "inpass_dup", "duplicate of an earlier card in this pass"
    ex = _exact_registry_dup(card, design, seen_canon=seen_canon, seen_dedup=seen_dedup,
                             done_cycles=done_cycles)
    if ex:
        return "REJECT_DUPLICATE", ex[0], ex[1]

    inputs = CARD.required_inputs_of(card)
    on_panel = CARD.inputs_on_panel(inputs, panel)

    # 3) needs data -> Track C (UNLESS the data already exists on the panel) -
    if cat == "needs_data" and not on_panel:
        return "DATA_UNLOCK", "needs_data", "promising but requires a new PIT-safe data column"

    # 4) monitor-only -> watchlist -----------------------------------------
    if cat == "monitor_only":
        return "WATCHLIST", "monitor_only", "interesting external development; no testable design yet"

    # 5) on-panel path ------------------------------------------------------
    fz = _fuzzy_registry_dup(card, design, fuzzy_min) if has_design else None
    if fz:
        return "REJECT_DUPLICATE", fz[0], fz[1]
    if not has_design or dtype not in KNOWN_DESIGN_TYPES:
        return "WATCHLIST", "needs_engine_extension", f"design type {dtype!r} not yet buildable by the engine"
    if not on_panel:
        return "DATA_UNLOCK", "inputs_missing", "design references inputs not on the panel"
    prio = int(card.get("priority", 0) or 0)
    if prio < min_priority:
        return "WATCHLIST", "below_priority", f"on-panel but priority {prio} < {min_priority}"
    return "TEST_NOW", "ok", "fresh, on-panel, non-duplicate, priority met"


def triage(cards: list[dict] | None = None, *, now_iso: str | None = None) -> dict:
    """Classify the whole inbox. Returns a structured result with per-card decisions and the
    bucketed id lists. Deterministic given the inbox + registry + panel."""
    raw_cards = cards if cards is not None else load_inbox()
    panel = CARD.panel_inputs()
    norm = [CARD.normalize_card(c, now_iso=now_iso, panel=panel) for c in raw_cards]

    recs = REG.load_all()
    seen_canon = {r.get("canonical") for r in recs if r.get("canonical")}
    seen_dedup = {r.get("dedup_key") for r in recs if r.get("dedup_key")}
    done_cycles = _completed_cycles()
    min_priority, fuzzy_min = _min_priority(), _fuzzy_min()

    decisions = []
    buckets = {b: [] for b in BUCKETS}
    seen_fp: set[str] = set()
    # test the highest-priority cards first so an in-pass duplicate keeps the better one
    order = sorted(range(len(norm)), key=lambda i: -int(norm[i].get("priority", 0) or 0))
    for i in order:
        card = norm[i]
        bucket, code, reason = classify(
            card, recs=recs, seen_canon=seen_canon, seen_dedup=seen_dedup,
            done_cycles=done_cycles, seen_fp=seen_fp, panel=panel,
            min_priority=min_priority, fuzzy_min=fuzzy_min)
        seen_fp.add(card.get("fingerprint"))
        buckets[bucket].append(card["id"])
        decisions.append({"id": card["id"], "bucket": bucket, "reason_code": code,
                          "reason": reason, "category": card.get("category"),
                          "priority": card.get("priority"), "family": card.get("family"),
                          "fingerprint": card.get("fingerprint")})
    decisions.sort(key=lambda d: (BUCKETS.index(d["bucket"]), -(d.get("priority") or 0)))

    return {
        "triaged_at": now_iso or _dt.datetime.now().isoformat(timespec="seconds"),
        "n_cards": len(norm),
        "counts": {b: len(buckets[b]) for b in BUCKETS},
        "buckets": buckets,
        "decisions": decisions,
        "test_now_cards": [c for c in norm if c["id"] in set(buckets["TEST_NOW"])],
        "data_unlock_cards": [c for c in norm if c["id"] in set(buckets["DATA_UNLOCK"])],
        "min_priority": min_priority,
    }


def write_log(result: dict) -> Path:
    sd = _state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    log = sd / "triage_log.jsonl"
    rec = {k: result[k] for k in ("triaged_at", "n_cards", "counts", "decisions")}
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return log


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inbox", default=None, help="override inbox path")
    ap.add_argument("--json", action="store_true", help="print full decision JSON")
    ap.add_argument("--no-log", action="store_true", help="do not append to triage_log.jsonl")
    a = ap.parse_args(argv)

    cards = load_inbox(Path(a.inbox)) if a.inbox else None
    result = triage(cards)
    if not a.no_log:
        write_log(result)
    if a.json:
        # drop the bulky normalized cards from stdout; keep decisions
        slim = {k: v for k, v in result.items() if k not in ("test_now_cards", "data_unlock_cards")}
        print(json.dumps(slim, indent=2, ensure_ascii=False))
        return
    c = result["counts"]
    print(f"triage: {result['n_cards']} cards -> "
          + " | ".join(f"{b} {c[b]}" for b in BUCKETS))
    for d in result["decisions"]:
        print(f"  {d['bucket']:17s} {d['id'][:46]:46s} {d['reason_code']:22s} {d['reason']}")
    print(f"\nTEST_NOW = {c['TEST_NOW']} -> validation cycle "
          + ("WILL run" if c["TEST_NOW"] else "SKIPPED (no fresh on-panel candidate)"))


if __name__ == "__main__":
    main()
