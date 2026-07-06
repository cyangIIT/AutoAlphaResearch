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
# regime_gate is unwrapped by run_cycle_tests.run_design (base design + a pre-registered
# market-state gate), so it IS testable end-to-end.
KNOWN_DESIGN_TYPES = {"raw", "blend", "conditional", "interact", "orthogonalize",
                      "macro_blend", "disp_tilt", "regime_gate"}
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
                        done_cycles: set[str], dedup_dirs: dict | None = None) -> tuple[str, str] | None:
    """Reliable (no-false-positive) dedup: same canonical design key, same registry dedup_key
    IN THE SAME DIRECTION, or the card's own completed cycle. Applies to EVERY card.

    The canonical key already encodes the search direction (universe/cadence/construction), so a
    canonical hit is always a duplicate. The free-text dedup_key does NOT (the spec is the design
    json, identical across directions) — so when `dedup_dirs` is given, a dedup_key hit only
    rejects if the card's direction was actually tested under that key. Without it (legacy
    callers/tests) any dedup_key hit rejects, as before."""
    bt = card.get("bt") if isinstance(card.get("bt"), dict) else {}
    if isinstance(design, dict) and design and REG.canonical_key(design, bt) in seen_canon:
        return "registry_canonical_dup", "exact canonical design already tested"
    fam = (card.get("family") or "other").strip().lower()
    spec = card.get("signal_spec") or (json.dumps(design, sort_keys=True) if design else card.get("title", ""))
    dk = REG.dedup_key(fam, spec)
    if dk in seen_dedup:
        tested_dirs = None if dedup_dirs is None else dedup_dirs.get(dk, [])
        if tested_dirs is None or REG.direction_of(bt) in tested_dirs:
            return "registry_dedup_dup", "registry dedup_key already tested (same direction)"
    if card.get("cycle_id") and card.get("cycle_id") in done_cycles:
        return "completed_cycle", f"card's cycle {card.get('cycle_id')} already ran"
    return None


def _gate_tag(design) -> tuple:
    """The conditional STRUCTURE of a design: (is_gated, kind, active_when). A regime_gate
    variant of a signal is a DIFFERENT trial from the ungated signal (and from a differently-
    gated one) — regime-scoped books are a first-class research lane here, so fuzzy text
    overlap across different gate structures must not reject (the exact analogue of the
    2026-07-01 direction-awareness fix). Accepts a design dict or a signal_spec JSON string."""
    if isinstance(design, str):
        try:
            design = json.loads(design)
        except (json.JSONDecodeError, ValueError):
            return (False, "", 1)
    if not isinstance(design, dict) or design.get("type") != "regime_gate":
        return (False, "", 1)
    aw = design.get("active_when", 1)
    aw = 1 if aw is None else int(aw)
    return (True, str(design.get("kind", "bear")).strip().lower(), aw)


def _fuzzy_registry_dup(card: dict, design: dict, fuzzy_min: int) -> tuple[str, str] | None:
    """Token-overlap match to a prior TERMINAL verdict — but only within the SAME search
    direction AND the same conditional (regime-gate) structure. The same signal words in a
    different universe/cadence/construction are a genuinely new grid cell (the whole point of
    the widened search space), so a text match alone must not reject it: before 2026-07-01 this
    gate killed e.g. `small_cap_value_quarterly` as a duplicate of the full-universe monthly
    `zoo:book_to_market` on 3 shared tokens, silently closing the grid the program had just
    opened. Likewise a regime-gated `momentum only in chop` must not die on token overlap with
    the tested UNGATED momentum. Only meaningful for on-panel designs, so we call this ONLY
    on the on-panel path to avoid false-positive rejections of genuine data unlocks."""
    fam = (card.get("family") or "other").strip().lower()
    spec = card.get("signal_spec") or json.dumps(design, sort_keys=True)
    text = " ".join(str(card.get(k, "")) for k in ("id", "title", "novelty", "mechanism"))
    res = REG.check(fam, spec, text)
    card_dir = REG.direction_of(card.get("bt") if isinstance(card.get("bt"), dict) else {})
    card_gate = _gate_tag(design)
    # the free-text dedup_key ignores bt, so an "exact" spec match only rejects in the same direction
    if any(REG.direction_of(r.get("params") or {}) == card_dir for r in res.get("exact", [])):
        return "registry_exact", "registry exact match (already tested, same direction)"
    for f in res.get("fuzzy", []):
        if f.get("verdict") in TERMINAL and (f.get("overlap", 0) or 0) >= fuzzy_min:
            rec_dir = f.get("direction")
            if isinstance(rec_dir, dict) and rec_dir != card_dir:
                continue                     # different direction -> a new cell, not a duplicate
            if _gate_tag(f.get("signal_spec")) != card_gate:
                continue                     # different gate structure -> a new trial, not a duplicate
            return ("fuzzy_terminal_dup",
                    f"fuzzy match (overlap {f.get('overlap')}) to {f.get('idea_id')} [{f.get('verdict')}]")
    return None


def classify(card: dict, *, recs: list[dict], seen_canon: set[str], seen_dedup: set[str],
             done_cycles: set[str], seen_fp: set[str], panel: set[str],
             min_priority: int, fuzzy_min: int, dedup_dirs: dict | None = None,
             build_probe=None) -> tuple[str, str, str]:
    """Return (bucket, reason_code, reason) for ONE normalized card. Pure function of its args
    so it is trivially unit-testable (`build_probe` is an injectable card->(ok, reason) hook;
    triage() passes the real panel-backed probe, tests pass a stub or None).

    Order: (1) reject genuinely untestable noise / non-PIT-safe; (2) reject reliable duplicates
    (in-pass + EXACT registry, applied to all); (3) route needs-data to Track C (data exists ->
    fall through to on-panel); (4) monitor-only -> watchlist; (5) on-panel: fuzzy-dedup, then
    engine-extension / engine-preflight / missing-input / low-priority -> watchlist|unlock|reject,
    else the (lazy, panel-backed) build probe, else TEST_NOW."""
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
                             done_cycles=done_cycles, dedup_dirs=dedup_dirs)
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
    # engine pre-flight (2026-07-05): a structurally-impossible spec (regime_gate x non-monthly
    # schedule, compound gate, unsupported kind) previously reached validation and burned $1-2 of
    # model per card before the engine's deterministic reject. Kill it here for $0, with the
    # engine's own reason, so the card archives and the scout never re-proposes it.
    ok, why = CARD.engine_preflight_static(card)
    if not ok:
        return "REJECT_UNTESTABLE", "engine_preflight", why
    if not on_panel:
        return "DATA_UNLOCK", "inputs_missing", "design references inputs not on the panel"
    prio = int(card.get("priority", 0) or 0)
    if prio < min_priority:
        return "WATCHLIST", "below_priority", f"on-panel but priority {prio} < {min_priority}"
    # lazy BUILD PROBE, only for a card about to become TEST_NOW (i.e. exactly when validation
    # money is at stake): builds the signal on the real panel — NEVER touching forward returns,
    # so this is feasibility, not a statistical trial — and rejects zero/thin-coverage designs
    # ("too few signal rows (0)") and gates with too few active months.
    if build_probe is not None:
        ok, why = build_probe(card)
        if not ok:
            return "REJECT_UNTESTABLE", "engine_build_probe", why
    return "TEST_NOW", "ok", "fresh, on-panel, non-duplicate, priority met"


# ------------------------------------------------------------- deterministic priority (F3)
def deterministic_priority(card: dict, *, recs: list[dict], panel: set[str]) -> tuple[int, dict]:
    """Recompute a card's priority from OBSERVABLES (2026-07-05 review, F3) so a model-authored
    number can never buy validation spend. Components, each deterministic from card+registry:

      novelty     0-3  the (family x direction) grid cell is untested (3); sparse family (<10
                       registry records) (1); saturated family (0)
      feasibility 0-3  design type the engine can build (+2); every input already on panel (+1)
      mandate     0-2  self_derived/hybrid provenance (+1); regime-scoped / regime-gated /
                       non-equity venue (+1) — does it fit the program's stated research scope
      disclosure  0-3  +1 each for a non-empty mechanism, retail_edge, pit_risks — the scout's
                       first-principles homework

    The card's EFFECTIVE priority is min(deterministic, model): the model may deprioritize its
    own proposal (that is its breadth remit — equivalent to not proposing it) but can never
    promote a card above what the deterministic evidence supports. One-way, like every other
    model->Python interface. The model's number is kept as `priority_model` for the calibration
    audit (--calibration)."""
    fam = (card.get("family") or "other").strip().lower()
    bt = card.get("bt") if isinstance(card.get("bt"), dict) else {}
    design = card.get("design") if isinstance(card.get("design"), dict) else {}
    dtype = str(design.get("type", "")).strip().lower() if design else ""

    card_dir = REG.direction_of(bt)
    fam_recs = [r for r in recs if (r.get("family") or "other").strip().lower() == fam]
    cell_tested = any(REG.direction_of(r.get("params") or {}) == card_dir for r in fam_recs)
    novelty = 3 if not cell_tested else (1 if len(fam_recs) < 10 else 0)

    feasibility = (2 if dtype in KNOWN_DESIGN_TYPES else 0)
    inputs = CARD.required_inputs_of(card)
    if inputs and CARD.inputs_on_panel(inputs, panel):
        feasibility += 1

    mandate = (1 if card.get("provenance") in ("self_derived", "hybrid") else 0)
    if (str(card.get("regime_scope") or "").strip()
            or dtype in ("regime_gate", "macro_blend")
            or (card.get("venue") or "us_equity") != "us_equity"):
        mandate += 1

    disclosure = sum(1 for f in ("mechanism", "retail_edge", "pit_risks")
                     if str(card.get(f) or "").strip())

    comp = {"novelty": novelty, "feasibility": feasibility,
            "mandate": mandate, "disclosure": disclosure}
    return min(10, novelty + feasibility + mandate + disclosure), comp


def build_probe_card(card: dict) -> tuple[bool, str]:
    """Panel-backed feasibility probe: actually BUILD the card's signal (base design for a
    regime_gate) and check it produces enough rows / active months for honest inference. Mirrors
    run_cycle_tests.run_design's own floors — but reads NO forward returns, so it can never be a
    statistical trial. Heavy (loads the ~208k-row panel once per process, lru-cached), which is
    why classify() only calls it for a card that already cleared every cheap gate."""
    design = card.get("design")
    if not isinstance(design, dict) or not design:
        return True, ""
    try:
        import combo_signals as CS
        fac = CS.get_panel()
        gated = str(design.get("type", "")).strip().lower() == "regime_gate"
        base = design.get("base") if gated else design
        raw = CS.build_signal(fac, base)
        n = int(raw.notna().sum())
        if n < 5000:
            return False, f"too few signal rows ({n}) — under run_design's 5000-row floor"
        if gated:
            import pandas as pd
            dates = pd.DatetimeIndex(sorted(fac.loc[raw.notna(), "date"].unique()))
            lab = CS.regime_label(dates, kind=str(design.get("kind", "bear")).strip().lower())
            aw = design.get("active_when", 1)
            active = int((lab == float(1 if aw is None else int(aw))).sum())
            if active < 24:
                return False, (f"regime_gate leaves ~{active} active months (<24 floor) — "
                               "no honest inference")
        return True, ""
    except Exception as e:
        return False, f"engine build failed: {type(e).__name__}: {e}"


def triage(cards: list[dict] | None = None, *, now_iso: str | None = None) -> dict:
    """Classify the whole inbox. Returns a structured result with per-card decisions and the
    bucketed id lists. Deterministic given the inbox + registry + panel."""
    raw_cards = cards if cards is not None else load_inbox()
    panel = CARD.panel_inputs()
    norm = [CARD.normalize_card(c, now_iso=now_iso, panel=panel) for c in raw_cards]
    probe = None if os.environ.get("ALPHA_TRIAGE_BUILD_PROBE", "1") in ("0", "false", "") \
        else build_probe_card

    recs = REG.load_all()
    # F3: the effective priority is min(deterministic, model) — the scout's self-grade can
    # deprioritize but never buy validation spend. Both numbers persist for calibration.
    for card in norm:
        det, comp = deterministic_priority(card, recs=recs, panel=panel)
        card["priority_model"] = int(card.get("priority") or 0)
        card["priority_det"] = det
        card["priority_components"] = comp
        card["priority"] = min(det, card["priority_model"])
    # canonical_map also RECOMPUTES keys from (signal_spec, params) so records written under an
    # older key normalization still dedup; dedup_key hits are direction-qualified.
    seen_canon = set(REG.canonical_map(recs))
    dedup_dirs = REG.dedup_key_directions(recs)
    seen_dedup = set(dedup_dirs)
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
            min_priority=min_priority, fuzzy_min=fuzzy_min, dedup_dirs=dedup_dirs,
            build_probe=probe)
        seen_fp.add(card.get("fingerprint"))
        buckets[bucket].append(card["id"])
        decisions.append({"id": card["id"], "bucket": bucket, "reason_code": code,
                          "reason": reason, "category": card.get("category"),
                          "priority": card.get("priority"),
                          "priority_model": card.get("priority_model"),
                          "priority_det": card.get("priority_det"),
                          "priority_components": card.get("priority_components"),
                          "family": card.get("family"),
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


# ----------------------------------------------------------------- inbox hygiene
# Buckets whose decision is TERMINAL for the inbox: the card is never going to be tested from
# here (duplicates / untestable). DATA_UNLOCK and TEST_NOW ids are archived by the orchestrator
# only AFTER they were durably handed to their track (backlog ingest / research-queue enqueue).
ARCHIVE_BUCKETS = ("REJECT_DUPLICATE", "REJECT_UNTESTABLE")


def prune_inbox(result: dict, extra_ids: set | None = None) -> dict:
    """Move terminally-decided cards OUT of the working inbox into idea_archive.jsonl (append-only
    history; the scout still dedups against it so archived ideas are never re-proposed). Before
    this, every rejected card was re-normalized and re-classified on EVERY tick forever — 270 of
    281 cards at the time of the 2026-07-01 audit — bloating triage_log and drowning the signal.
    Returns {"archived": n, "kept": m}. Rewrite is atomic (tmp + os.replace)."""
    reason_of = {d["id"]: f"{d['bucket']}:{d['reason_code']}" for d in result.get("decisions", [])}
    drop = {d["id"] for d in result.get("decisions", []) if d["bucket"] in ARCHIVE_BUCKETS}
    drop |= set(extra_ids or ())
    if not drop:
        return {"archived": 0, "kept": result.get("n_cards", 0)}
    sd = _state_dir()
    inbox = sd / "idea_inbox.jsonl"
    cards = load_inbox(inbox)
    keep, gone = [], []
    for c in cards:
        cid = c.get("id")
        (gone if cid in drop else keep).append(c)
    if not gone:
        return {"archived": 0, "kept": len(keep)}
    now = _dt.datetime.now().isoformat(timespec="seconds")
    with (sd / "idea_archive.jsonl").open("a", encoding="utf-8") as fh:
        for c in gone:
            c = dict(c)
            c["_archived_at"] = now
            c["_archive_reason"] = reason_of.get(c.get("id"), "handed_off")
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    tmp = sd / "idea_inbox.jsonl.tmp"
    with tmp.open("w", encoding="utf-8") as fh:
        for c in keep:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    os.replace(tmp, inbox)
    return {"archived": len(gone), "kept": len(keep)}


def calibration_report() -> dict:
    """Does the SCOUT's self-assigned priority carry information? Join triage decisions (which
    persist priority_model since 2026-07-05) with terminal buckets/verdicts, banded by the
    model's number. If the bands look the same, the model's priority is noise — the min() clamp
    (F3) already makes it harmless, this measures it. Descriptive only, never a gate."""
    bands = {"1-3": (1, 3), "4-6": (4, 6), "7-8": (7, 8), "9-10": (9, 10)}
    out = {b: {"n": 0, "test_now": 0, "rejected": 0, "watch": 0, "unlock": 0} for b in bands}
    seen: set = set()
    p = _state_dir() / "triage_log.jsonl"
    if p.exists():
        for ln in p.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            for d in rec.get("decisions", []):
                pm = d.get("priority_model")
                key = (d.get("id"), d.get("fingerprint"))
                if pm is None or key in seen:
                    continue
                seen.add(key)
                band = next((b for b, (lo, hi) in bands.items() if lo <= int(pm) <= hi), None)
                if not band:
                    continue
                out[band]["n"] += 1
                bk = d.get("bucket")
                if bk == "TEST_NOW":
                    out[band]["test_now"] += 1
                elif bk in ("REJECT_DUPLICATE", "REJECT_UNTESTABLE"):
                    out[band]["rejected"] += 1
                elif bk == "WATCHLIST":
                    out[band]["watch"] += 1
                elif bk == "DATA_UNLOCK":
                    out[band]["unlock"] += 1
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inbox", default=None, help="override inbox path")
    ap.add_argument("--json", action="store_true", help="print full decision JSON")
    ap.add_argument("--no-log", action="store_true", help="do not append to triage_log.jsonl")
    ap.add_argument("--calibration", action="store_true",
                    help="scout-priority calibration audit (no triage run)")
    a = ap.parse_args(argv)

    if a.calibration:
        rep = calibration_report()
        print(f"{'band':6s} {'n':>5s} {'test_now':>9s} {'rejected':>9s} {'watch':>6s} {'unlock':>7s}")
        for band, row in rep.items():
            print(f"{band:6s} {row['n']:5d} {row['test_now']:9d} {row['rejected']:9d} "
                  f"{row['watch']:6d} {row['unlock']:7d}")
        return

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
