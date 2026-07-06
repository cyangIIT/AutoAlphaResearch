#!/usr/bin/env python3
"""parallel_research.py — burst-drain the research queue with a PROCESS POOL + a supervisor.

The serial `research_worker` drains ONE queued idea per 30-min tick, so a 50-item backlog takes
~a day. This drains MANY at once WITHOUT weakening a single gate, because the audit rigor is pure
deterministic Python (`run_cycle_tests.compute_design`): $0 model tokens, byte-identical numbers to
the serial path. Only the CPU-bound backtests are parallelized; every registry/queue/report WRITE
happens serially in this one process, so there is never a write race and the DSR/dedup accounting
is exactly a single multi-design cycle's (deflate by base registry + this batch, per universe family).

  Executor    ProcessPool(concurrency) -> compute_design per queued card   ($0 model, parallel)
  Writeback   SERIAL, as each result arrives -> prereg + report + registry record + queue verdict
  Supervisor  (a) deterministic FIDELITY check: every item wrote complete results + a record
              (b) ANOMALY guard: an implausibly-high Sharpe is quarantined as a likely artifact
                  (the HSS lineage lesson — reject too-good outliers), NOT trusted
              (c) SURVIVOR refutation: any PASS/MARGINAL gets an adversarial Opus refute (rare)
              (d) optional one-call bilingual DIGEST of the batch

Integrity (unchanged from the serial path): pre-registration is frozen per item; the frozen gates
are never lowered; DSR rises with the program; a NO_PASS is the normal, valuable outcome; nothing
here trades and no outcome approves live capital. The supervisor verifies PROCESS FIDELITY and
refutes survivors — it NEVER tunes a design toward a favorable verdict.

  python parallel_research.py --max-items 5                 # drain the top 5 queued (real backtests)
  python parallel_research.py --max-items 5 --concurrency 4
  python parallel_research.py --all                         # drain the whole queue
  python parallel_research.py --max-items 2 --dry-run       # no model calls; real deterministic runs

Memory note: each pool worker loads the ~208k-row factor_lab panel once (lru_cache). Concurrency
defaults to a conservative min(6, cpu-2); raise only if you have RAM headroom.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import research_queue as RQ          # noqa: E402
import registry as REG              # noqa: E402
import control as CTRL              # noqa: E402
import enhancements as ENH          # noqa: E402
import claude_runner as CR          # noqa: E402  (supervisor survivor-refute + optional digest only)
import attach_usage as AU           # noqa: E402  (refute/digest spend lands in the stage ledger)
import gates as GATES_M             # noqa: E402  (frozen gate manifest, F8)

REPORTS = Path(os.environ.get("ALPHA_REPORTS_DIR", str(ROOT / "reports")))
STATE = Path(os.environ.get("ALPHA_STATE_DIR", str(ROOT / "state")))
LOGS = ROOT / "scheduler" / "logs"
PROGRESS = STATE / "parallel_drain.json"
DRAIN_LOCK = "parallel_research.lock"
RESEARCH_LOCK = "research.lock"       # held so the scheduled serial worker idles during a drain
HARNESS_LOCK = "harness.lock"         # held so a manual run_cycle_tests can't race the registry

# An implausibly strong result on this panel is treated as an artifact to quarantine, not a find
# (HSS lineage: "reject too-good outliers as artifacts"). These are review triggers, never gates.
# Values are frozen in gates.py; mirrored here so callers/tests keep their import site.
ANOMALY_LS_SHARPE = float(GATES_M.GATES["anomaly_ls_sharpe"])
ANOMALY_LO_SHARPE = float(GATES_M.GATES["anomaly_lo_sharpe"])

# card fields carried VERBATIM into a per-item prereg (mirrors validation_prompt.md step 1)
_DESIGN_KEYS = ("id", "title", "family", "hypothesis", "provenance", "source", "design", "bt",
                "signal_spec", "panel_cols", "venue", "regime_scope", "retail_edge",
                "universe", "frequency")


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def _utc() -> str:
    return _dt.datetime.utcnow().strftime("%Y-%m-%dT%H%M%S")


def _default_concurrency() -> int:
    return max(2, min(6, (os.cpu_count() or 4) - 2))


# --------------------------------------------------------------------------- locks
def _lock_path(name: str) -> Path:
    return STATE / name


def _acquire(name: str, stale_sec: int) -> bool:
    STATE.mkdir(parents=True, exist_ok=True)
    p = _lock_path(name)
    if p.exists():
        try:
            age = time.time() - float(json.loads(p.read_text()).get("ts", 0))
        except Exception:
            age = stale_sec + 1
        if age < stale_sec:
            return False
    p.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}))
    return True


def _release(name: str):
    try:
        _lock_path(name).unlink()
    except FileNotFoundError:
        pass


def _touch(name: str):
    """Refresh a held lock's timestamp so a long drain is never seen as stale and stolen by the
    scheduled serial worker (which would otherwise race it after ALPHA_RESEARCH_LOCK_STALE_SEC)."""
    try:
        _lock_path(name).write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}))
    except OSError:
        pass


# --------------------------------------------------------------------------- progress file
def _write_progress(**fields):
    d = {"updated_at": _now(), **fields}
    STATE.mkdir(parents=True, exist_ok=True)
    PROGRESS.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    return d


# --------------------------------------------------------------------------- card -> prereg design
def card_to_design(item: dict) -> dict | None:
    """Shape a queue item's frozen card into a run_cycle_tests design dict. Returns None if the
    card lacks a concrete `design` (needs_data ideas can't be run deterministically)."""
    c = item.get("card") or item
    d = {k: c.get(k) for k in _DESIGN_KEYS if c.get(k) is not None}
    d["id"] = c.get("id") or item.get("idea_id")
    d.setdefault("title", item.get("title") or d.get("id"))
    d.setdefault("family", item.get("family") or "combo")
    d.setdefault("provenance", item.get("provenance") or "external")
    d.setdefault("source", item.get("source") or "triage_test_now")
    d.setdefault("hypothesis", item.get("hypothesis") or "")
    if not isinstance(d.get("design"), dict) or not d["design"]:
        return None
    return d


# --------------------------------------------------------------------------- pool worker
_CTX: dict = {}


def _init_worker(all_recs, fam_n, n_trials, n_perm, oos_boundary):
    """Runs ONCE per pool process: stash the deterministic context and warm the panel cache."""
    _CTX.update(all_recs=all_recs, fam_n=fam_n, n_trials=n_trials,
                n_perm=n_perm, oos_boundary=oos_boundary)
    try:
        import combo_signals as CS
        CS.get_panel()            # load the ~208k-row panel once per worker (lru_cache)
    except Exception:
        pass                      # a failed warm-up just means the first design pays the load


def _worker(design: dict) -> dict:
    """Compute ONE design in a pool process. Never raises — returns {..., error} on failure."""
    try:
        import combo_signals as CS
        import run_cycle_tests as RC
        fac = CS.get_panel()
        return RC.compute_design(fac, design, all_recs=_CTX["all_recs"], fam_n=_CTX["fam_n"],
                                 n_trials=_CTX["n_trials"], n_perm=_CTX["n_perm"],
                                 oos_boundary=_CTX["oos_boundary"])
    except Exception as e:
        return {"design_id": design.get("id"), "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc()[-1500:]}


# --------------------------------------------------------------------------- serial writeback
def _cycle_id_for(item: dict) -> str:
    return f"CYCLE_{_utc()}_{str(item.get('id', '')).replace('rq_', '')}"[:80]


def _anomaly(metrics: dict) -> str | None:
    ls = metrics.get("ls_net_sharpe"); lo = metrics.get("lo_active_sharpe")
    if ls is not None and float(ls) > ANOMALY_LS_SHARPE:
        return f"ls_net_sharpe {ls} > {ANOMALY_LS_SHARPE} — quarantined as likely artifact (verify before trust)"
    if lo is not None and float(lo) > ANOMALY_LO_SHARPE:
        return f"lo_active_sharpe {lo} > {ANOMALY_LO_SHARPE} — quarantined as likely artifact (verify before trust)"
    return None


def _writeback_one(item, d, bt, canon, cr, *, n_trials, oos_boundary) -> dict:
    """Serial: freeze this item's prereg, write its cycle + report, add the registry record, and
    mark the queue item done/failed. Mirrors run_cycle_tests._run's per-design writeback exactly —
    EXCEPT truealpha promotion, which is deliberately deferred: a supervised path promotes a PASS
    only AFTER the adversarial refutation clears it and it is not anomaly-quarantined (2026-07-05;
    before this a refuted or quarantined PASS had already landed in truealpha/)."""
    import run_cycle_tests as RC
    import build_report as BR
    cycle_id = _cycle_id_for(item)
    out_dir = REPORTS / cycle_id
    out_dir.mkdir(parents=True, exist_ok=True)

    spec = {"cycle_id": cycle_id, "frozen_at": _now(), "theme": d.get("title"),
            "oos_boundary": oos_boundary, "source": "parallel_research", "rq_id": item.get("id"),
            "designs": [d]}
    phash = REG.prereg_hash(spec)
    (out_dir / "prereg.json").write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8")
    env_stamp = RC._env_stamp(cr.get("panel_fp"))   # gate epoch + data fingerprint (F7/F8)

    if "error" in cr:
        (out_dir / "_cycle_results.json").write_text(json.dumps(
            {"cycle_id": cycle_id, "prereg_hash": phash, "n_trials": n_trials,
             "oos_boundary": oos_boundary, "env": env_stamp,
             "results": [{"design_id": d["id"], "error": cr["error"]}]},
            indent=2), encoding="utf-8")
        RQ.mark_failed(item["id"], error=cr["error"], cost_usd=0.0, duration_s=None)
        return {"cycle_id": cycle_id, "verdict": None, "status": "failed", "error": cr["error"]}

    verdict, klass, metrics, ev = cr["verdict"], cr["class"], cr["metrics"], cr["ev"]
    detail = out_dir / f"{RC._safe_filename(d['id'])}.json"
    detail.write_text(json.dumps(ev, indent=2), encoding="utf-8")

    result = {"design_id": d["id"], "verdict": verdict, "class": klass, **metrics}
    # per-item BH is m=1 (q == raw p) — the honest batch-level q is stamped on after the whole
    # drain finishes (see _annotate_batch_bh); bh_scope says which one a reader is looking at.
    bh = ENH.bh_fdr([metrics.get("null_p", 1.0)], q=0.10)
    result["bh_q"] = bh[0]["q"]; result["bh_survive"] = bh[0]["survive"]
    result["bh_scope"] = "per_item_m1"
    results = [result]
    (out_dir / "_cycle_results.json").write_text(json.dumps(
        {"cycle_id": cycle_id, "prereg_hash": phash, "n_trials": n_trials,
         "oos_boundary": oos_boundary, "env": env_stamp,
         "results": results}, indent=2), encoding="utf-8")
    RC._write_summary(out_dir, cycle_id, phash, n_trials, oos_boundary, results)

    REG.add_record(REG.make_record(
        idea_id=f"{cycle_id}:{d['id']}", title=d.get("title", d["id"]),
        source=d.get("source", "parallel_research"), provenance=d.get("provenance", ""),
        family=d.get("family", "combo"), hypothesis=d.get("hypothesis", ""),
        signal_spec=d.get("signal_spec") or json.dumps(d["design"], sort_keys=True),
        canonical=canon, panel_cols=d.get("panel_cols", []), engine="factor_lab",
        params=cr["bt"], n_trials_dsr=cr["d_n_trials"], metrics=metrics, gates=ev.get("gates", {}),
        classification=klass, verdict=verdict, notes=d.get("hypothesis", ""),
        prereg_hash=phash, report_path=str(detail), cycle_id=cycle_id,
        gates_hash=env_stamp.get("gates_hash", ""),
        panel_hash=(cr.get("panel_fp") or {}).get("content_hash", "")))

    anomaly = _anomaly(metrics)
    try:
        BR.build_cycle(cycle_id)
    except Exception:
        pass

    summ = f"LS {metrics.get('ls_net_sharpe')} (t {metrics.get('ls_nw_t')}) · LO {metrics.get('lo_active_sharpe')} · DSR {metrics.get('ls_dsr')}"
    if anomaly:
        summ = "⚠ " + anomaly + " · " + summ
    RQ.mark_done(item["id"], cycle_id=cycle_id, verdict=verdict, result_summary=summ,
                 cost_usd=0.0, duration_s=None)
    return {"cycle_id": cycle_id, "verdict": verdict, "status": "done",
            "anomaly": anomaly, "metrics": metrics,
            "design": d, "results": results, "p_value": cr.get("p_value")}


def _finalize_promotion(survivor: dict, *, mocked: bool) -> dict:
    """Decide whether a PASS survivor enters truealpha/ — AFTER supervision. Promotes only when
    the adversarial refutation explicitly returned SURVIVES and no anomaly quarantine fired.
    A refuted / quarantined / unreviewable (mocked, or unparseable refute) PASS stays OUT of the
    curated home, flagged for the human — never silently promoted, never silently demoted (the
    deterministic registry verdict is untouched either way)."""
    import run_cycle_tests as RC
    cyc = survivor["cycle_id"]
    decision = {"cycle_id": cyc, "promoted": False, "why": ""}
    if survivor.get("verdict") != "PASS":
        decision["why"] = "MARGINAL is never promoted"
        return decision
    if survivor.get("anomaly"):
        decision["why"] = f"anomaly quarantine: {survivor['anomaly']}"
    elif mocked:
        decision["why"] = "supervisor unavailable (mock/dry run) — promotion deferred to a real run"
    else:
        ref = survivor.get("refute") or {}
        if ref.get("refuted") is False:
            RC._promote_truealpha(cyc, [survivor["design"]], survivor["results"], REPORTS / cyc)
            decision.update(promoted=True, why="PASS + supervisor SURVIVES")
        elif ref.get("refuted") is True:
            decision["why"] = "supervisor REFUTED — see SUPERVISOR_REFUTE.md"
        else:
            decision["why"] = "refutation inconclusive/unavailable — promotion withheld for human review"
    try:
        (REPORTS / cyc / "PROMOTION_DECISION.json").write_text(
            json.dumps({**decision, "decided_at": _now()}, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return decision


def _annotate_batch_bh(writeback_results: list[dict]) -> dict:
    """Batch-scope Benjamini-Hochberg across every computed item of THIS drain (the honest
    multiple-testing view of a burst; per-item files carry m=1). Stamps batch_bh into each
    item's _cycle_results.json (we own the locks; writes are serial). Descriptive, not a gate."""
    scored = [w for w in writeback_results if w.get("status") == "done" and w.get("p_value") is not None]
    if not scored:
        return {}
    bh = ENH.bh_fdr([float(w["p_value"]) for w in scored], q=0.10)
    out = {}
    for w, b in zip(scored, bh):
        out[w["cycle_id"]] = {"q": b["q"], "survive": b["survive"], "m": len(scored)}
        try:
            p = REPORTS / w["cycle_id"] / "_cycle_results.json"
            d = json.loads(p.read_text(encoding="utf-8"))
            d["batch_bh"] = {"q": b["q"], "survive": b["survive"], "m": len(scored),
                             "scope": "this parallel drain"}
            p.write_text(json.dumps(d, indent=2), encoding="utf-8")
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------- supervisor (models)
def _parse_refute_verdict(text: str) -> bool | None:
    """True=REFUTED, False=SURVIVES, None=unparseable. Reads the LAST explicit `VERDICT:` line,
    so prose like 'the design survives X but...' can no longer flip the call; falls back to the
    old tail heuristic only when no VERDICT line exists at all. Since 2026-07-05 this is the
    FALLBACK parser — the primary contract is the fenced-JSON verdict (_parse_refute_json)."""
    if not text:
        return None
    import re
    hits = re.findall(r"(?im)^\s*\**\s*VERDICT\s*[:：]\s*\**\s*(REFUTED|SURVIVES)\b", text)
    if hits:
        return hits[-1].upper() == "REFUTED"
    tail = text.upper()[-400:]
    if "REFUTED" in tail and "SURVIVES" not in tail:
        return True
    if "SURVIVES" in tail and "REFUTED" not in tail:
        return False
    return None


def _parse_refute_json(text: str) -> dict | None:
    """Primary refute contract (2026-07-05, F5a): a fenced JSON object with a `verdict` key of
    REFUTED|SURVIVES. Returns {"refuted": bool, "confidence": float|None, "concern": str} or
    None when no parseable JSON verdict exists (caller falls back to the VERDICT-line regex)."""
    obj = CR.extract_json_object(text or "")
    v = str(obj.get("verdict", "")).strip().upper() if isinstance(obj, dict) else ""
    if v not in ("REFUTED", "SURVIVES"):
        return None
    conf = obj.get("confidence")
    try:
        conf = float(conf) if conf is not None else None
    except (TypeError, ValueError):
        conf = None
    return {"refuted": v == "REFUTED", "confidence": conf,
            "concern": str(obj.get("strongest_remaining_concern") or "")[:500]}


# The refutation PANEL (F5b): K independent adversarial reviews, each through a DISTINCT lens —
# diversity catches failure modes redundancy can't. Survivors are rare (297 trials, 0 PASS), so
# the extra calls are a rounding error. Aggregation is deterministic and one-way: promotion needs
# a UNANIMOUS parsed SURVIVES; any REFUTED blocks; anything unparseable withholds for the human.
REFUTE_LENSES = (
    ("leakage_pit", "point-in-time integrity: look-ahead in signal construction or regime "
                    "trigger, survivorship, revision/restatement leakage, calendar splicing "
                    "artifacts (all-NaN date splicing overstates Sharpe by ~1/sqrt(activity))"),
    ("factor_crowding", "is this merely rentable factor beta, not alpha: FF5+Mom exposure, the "
                        "residual (factor-adjusted) alpha t-stat, crowding/publication decay, "
                        "regime & sector concentration, DSR/multiple-testing honesty"),
    ("cost_capacity", "implementability at a small, capacity-constrained account: realistic "
                      "spread+impact+borrow for THIS universe, turnover-driven cost drag, "
                      "capacity, whether the holdable long-only book (not just L/S) clears the bar"),
)


def _refute_prompt(survivor: dict, lens_key: str, lens_focus: str) -> str:
    cyc = survivor["cycle_id"]; d = survivor["design"]; m = survivor["metrics"]
    return (
        "You are a skeptical senior quant asked to REFUTE a survivor from an automated alpha "
        f"screen. Your assigned attack lens is **{lens_key}**: {lens_focus}.\n"
        f"Cycle {cyc}. Design: {d.get('title')} ({d.get('id')}).\n"
        f"Hypothesis: {d.get('hypothesis')}\n"
        f"Reported metrics: LS net Sharpe {m.get('ls_net_sharpe')} (NW t {m.get('ls_nw_t')}), "
        f"long-only-active {m.get('lo_active_sharpe')}, residual-alpha t {m.get('resid_alpha_t')}, "
        f"DSR {m.get('ls_dsr')} (xtrial {m.get('ls_dsr_xtrial')}), IS/OOS LO "
        f"{m.get('lo_is_sharpe')}/{m.get('lo_oos_sharpe')}, turnover {m.get('avg_turnover')}, "
        f"max sector {m.get('max_sector_share')}.\n"
        f"The full deterministic evaluation is at alpha_harness/reports/{cyc}/ — read it "
        "(read-only; you have no write or shell tools on purpose).\n"
        "DEFAULT TO REFUTED unless the evidence through your lens is unambiguous. Your FINAL "
        "message must be ONLY a fenced json block, nothing after it:\n"
        "```json\n"
        '{"verdict": "REFUTED" | "SURVIVES",\n'
        ' "confidence": 0.0-1.0,\n'
        ' "strongest_remaining_concern": "<one line — even if SURVIVES>",\n'
        ' "attack_vectors_tried": ["<short>", "..."]}\n'
        "```"
    )


def _supervise_survivor(survivor: dict, *, model: str, timeout: int) -> dict:
    """Adversarial refutation PANEL of a PASS/MARGINAL survivor. K distinct-lens reviews (env
    ALPHA_REFUTE_PANEL, default 3 = all lenses), frontier model by default; skipped under
    ALPHA_REQUIRE_MOCK / --dry-run by the callers. Aggregation (deterministic, one-way):
      any parsed REFUTED            -> refuted=True   (blocked)
      ALL lenses parsed SURVIVES    -> refuted=False  (may promote)
      anything unparseable/errored  -> refuted=None   (withheld for human review)
    Spend is logged to the cost ledger as stage `refute`. The registry verdict is untouched
    either way — this gates ATTENTION (truealpha promotion), never statistics."""
    cyc = survivor["cycle_id"]
    k = max(1, min(len(REFUTE_LENSES), int(os.environ.get("ALPHA_REFUTE_PANEL", "3"))))
    lenses = REFUTE_LENSES[:k]
    votes, total_cost, all_ok = [], 0.0, True
    for lens_key, lens_focus in lenses:
        r = CR.run_claude(_refute_prompt(survivor, lens_key, lens_focus),
                          model=model, stage="refute", timeout_s=timeout)
        text = (r.get("result_text") or "").strip()
        parsed = _parse_refute_json(text)
        refuted = parsed["refuted"] if parsed else _parse_refute_verdict(text)
        votes.append({"lens": lens_key, "refuted": refuted,
                      "confidence": (parsed or {}).get("confidence"),
                      "concern": (parsed or {}).get("concern", "") or text[-200:],
                      "ok": r.get("ok"), "cost_usd": r.get("cost_usd", 0.0), "text": text})
        total_cost += float(r.get("cost_usd") or 0.0)
        all_ok = all_ok and bool(r.get("ok"))
    parsed_votes = [v for v in votes if v["refuted"] is not None]
    if any(v["refuted"] for v in parsed_votes):
        refuted = True                                        # any lens kills it
    elif len(parsed_votes) == len(lenses) and parsed_votes:
        refuted = False                                       # unanimous parsed SURVIVES
    else:
        refuted = None                                        # gaps -> withheld for the human
    try:
        lines = [f"# Supervisor refutation panel — {cyc}",
                 f"\nmodel: {model}  lenses: {len(lenses)}  total cost: ${round(total_cost, 4)}",
                 f"aggregate: {'REFUTED' if refuted else 'SURVIVES' if refuted is False else 'INCONCLUSIVE (withheld)'}\n"]
        for v in votes:
            lines.append(f"\n## lens: {v['lens']} — "
                         f"{'REFUTED' if v['refuted'] else 'SURVIVES' if v['refuted'] is False else 'unparseable'}"
                         f" (confidence {v['confidence']})\n\n{v['text']}\n")
        (REPORTS / cyc / "SUPERVISOR_REFUTE.md").write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass
    try:
        if total_cost > 0:
            AU.log_cost({"total_cost_usd": total_cost}, "refute", cycle_id=cyc)
    except Exception:
        pass
    slim = [{k2: v[k2] for k2 in ("lens", "refuted", "confidence", "concern")} for v in votes]
    return {"cycle_id": cyc, "refuted": refuted, "cost_usd": round(total_cost, 6),
            "ok": all_ok, "votes": slim,
            "text_tail": (votes[-1]["text"][-400:] if votes else "")}


def _digest(summary: dict, *, model: str, timeout: int) -> dict:
    """One cheap model call: a short bilingual digest of the batch outcome. Skipped in dry runs.
    Display-only — it gates nothing; spend is ledgered as stage `digest`."""
    prompt = (
        "You are the supervisor of an automated alpha-research batch. Write a SHORT (<=8 line) "
        "bilingual (English then 中文) digest of this batch result JSON. State: how many ideas ran, "
        "the verdict split, any survivors (and whether the refutation held), any quarantined "
        "anomalies, and any errors that should be retried. Be blunt; an all-NO_PASS batch is the "
        "expected, healthy outcome — do NOT dramatize it.\n\n" + json.dumps(summary, ensure_ascii=False)[:6000]
    )
    r = CR.run_claude(prompt, model=model, stage="digest", timeout_s=timeout)
    try:
        if (r.get("cost_usd") or 0) > 0:
            AU.log_cost({"total_cost_usd": r["cost_usd"]}, "digest")
    except Exception:
        pass
    return {"text": (r.get("result_text") or "").strip(), "cost_usd": r.get("cost_usd", 0.0)}


# --------------------------------------------------------- single-item deterministic validation
def validate_item_deterministic(item: dict, *, supervise: bool = True, n_perm: int = 500,
                                oos_boundary: str | None = None) -> dict:
    """Validate ONE queue item through the deterministic engine — the serial research_worker's
    default path since 2026-07-05 (the validation MODEL added ~$1-2/card to wrap exactly this
    compute; the drain proved the numbers are byte-identical without it). CALLER must hold
    research.lock (the worker does); harness.lock is taken here around compute+writeback.
    Single-cycle DSR semantics: n_trials = registry + 1, family count +1 — identical to what a
    one-design model-run cycle would have used. Returns a rec for research_log.jsonl."""
    import run_cycle_tests as RC
    import combo_signals as CS
    oos_boundary = oos_boundary or ENH.DEFAULT_OOS_BOUNDARY
    mocked = bool(os.environ.get("ALPHA_REQUIRE_MOCK"))
    sup_model = os.environ.get("ALPHA_SUPERVISOR_MODEL", "opus")
    sup_timeout = int(os.environ.get("ALPHA_SUPERVISOR_TIMEOUT_SEC", "1800"))
    rec = {"engine": "deterministic", "ran": False, "cycle_id": None, "verdict": None,
           "cost_usd": 0.0, "ok": None, "reason": ""}

    d = card_to_design(item)
    if d is None:
        RQ.mark_failed(item["id"], error="card has no concrete design/bt (needs_data) — "
                                         "deterministic validation impossible; not spending model tokens")
        rec.update(ok=False, reason="no concrete design (needs_data)")
        return rec
    if not _acquire(HARNESS_LOCK, 6 * 3600):
        rec["reason"] = "harness.lock held — a backtest cycle is already running"
        return rec
    try:
        RQ.mark_running(item["id"])
        all_recs = REG.load_all()
        base = len(all_recs)
        bt = {**RC.DEFAULT_BT, **d.get("bt", {})}
        bt, _ = RC.apply_cost_floors(bt)
        canon = REG.canonical_key(d["design"], bt)
        dk = REG.dedup_key(d.get("family", "combo"),
                           d.get("signal_spec") or json.dumps(d["design"], sort_keys=True))
        same_dir = [r for r in all_recs
                    if r.get("dedup_key") == dk
                    and REG.direction_of(r.get("params") or {}) == REG.direction_of(bt)]
        prev = REG.canonical_map(all_recs).get(canon) or (same_dir[0] if same_dir else None)
        if prev is not None:
            RQ.mark_done(item["id"], cycle_id=prev.get("cycle_id"), verdict=prev.get("verdict"),
                         result_summary=f"already tested → {prev.get('idea_id')} [{prev.get('verdict')}]",
                         cost_usd=0.0, duration_s=0.0)
            rec.update(ran=True, ok=True, verdict=prev.get("verdict"),
                       reason="already tested (dedup) — no recompute")
            return rec

        fam = RC._family(bt)
        prior_fam = Counter(RC._family(r.get("params") or {}) for r in all_recs)
        fam_n = dict(prior_fam)
        fam_n[fam] = fam_n.get(fam, 0) + 1
        n_trials = base + 1

        fac = CS.get_panel()
        try:
            cr = RC.compute_design(fac, d, all_recs=all_recs, fam_n=fam_n,
                                   n_trials=n_trials, n_perm=n_perm, oos_boundary=oos_boundary)
        except Exception as e:
            cr = {"design_id": d.get("id"), "error": f"{type(e).__name__}: {e}",
                  "traceback": traceback.format_exc()[-1500:]}
        wb = _writeback_one(item, d, bt, canon, cr, n_trials=n_trials, oos_boundary=oos_boundary)
        rec.update(ran=True, cycle_id=wb.get("cycle_id"), verdict=wb.get("verdict"),
                   ok=(wb["status"] == "done"), reason=wb.get("error") or "")
        if wb["status"] == "done" and wb.get("verdict") in ("PASS", "MARGINAL"):
            survivor = {"cycle_id": wb["cycle_id"], "design": d, "verdict": wb["verdict"],
                        "anomaly": wb.get("anomaly"), "metrics": wb["metrics"], "results": wb["results"]}
            if supervise and not mocked:
                survivor["refute"] = _supervise_survivor(survivor, model=sup_model, timeout=sup_timeout)
                rec["cost_usd"] = round(float((survivor["refute"] or {}).get("cost_usd") or 0.0), 6)
            decision = _finalize_promotion(survivor, mocked=mocked)
            rec["promotion"] = decision
            rec["refuted"] = (survivor.get("refute") or {}).get("refuted")
    finally:
        _release(HARNESS_LOCK)
    return rec


# --------------------------------------------------------------------------- orchestrator
def drain(*, max_items: int | None, concurrency: int | None = None, n_perm: int = 500,
          oos_boundary: str | None = None, supervise: bool = True, digest: bool = True,
          dry_run: bool = False) -> dict:
    concurrency = concurrency or _default_concurrency()
    oos_boundary = oos_boundary or ENH.DEFAULT_OOS_BOUNDARY
    mocked = dry_run or bool(os.environ.get("ALPHA_REQUIRE_MOCK"))
    sup_model = os.environ.get("ALPHA_SUPERVISOR_MODEL", "opus")
    digest_model = os.environ.get("ALPHA_DIGEST_MODEL", "haiku")
    sup_timeout = int(os.environ.get("ALPHA_SUPERVISOR_TIMEOUT_SEC", "1800"))

    started = _now()
    summary = {"ran": False, "started_at": started, "reason": None,
               "total": 0, "completed": 0, "verdicts": {}, "errors": 0, "anomalies": [],
               "survivors": [], "skipped": 0, "reset_to_queued": 0, "concurrency": concurrency}

    if not dry_run and CTRL.is_paused():
        summary["reason"] = "harness paused (operator Stop) — not draining"
        _write_progress(status="idle", **{k: summary[k] for k in ("reason", "total", "completed")})
        return summary

    # hold both locks: block the scheduled serial worker AND any manual run_cycle_tests for the drain
    if not _acquire(RESEARCH_LOCK, int(os.environ.get("ALPHA_RESEARCH_LOCK_STALE_SEC", "4200"))):
        summary["reason"] = "research.lock held — a research run is already in progress"
        _write_progress(status="idle", reason=summary["reason"])
        return summary
    took_harness = _acquire(HARNESS_LOCK, 6 * 3600)
    if not took_harness:
        _release(RESEARCH_LOCK)
        summary["reason"] = "harness.lock held — a backtest cycle is already running"
        _write_progress(status="idle", reason=summary["reason"])
        return summary

    batch_running_ids: list[str] = []
    try:
        # recover any items orphaned as 'running' by a prior HARD-killed drain (nothing lost); safe
        # here because we hold research.lock, so no live drain/worker can be mid-run.
        reclaimed = RQ.reclaim_stale_running()
        if reclaimed:
            summary["reset_to_queued"] += reclaimed
        q = RQ.load()
        queued = [it for it in q["items"].values() if it.get("status") == "queued"]
        queued.sort(key=lambda it: (-(it.get("priority") or 0), it.get("queued_at") or ""))
        if max_items is not None:
            queued = queued[:max_items]
        if not queued:
            summary["reason"] = "research queue empty — nothing to drain"
            _write_progress(status="idle", reason=summary["reason"])
            return summary

        # ---- snapshot registry ONCE: DSR = single-cycle semantics (base + this batch, per family)
        import run_cycle_tests as RC
        all_recs = REG.load_all()
        base = len(all_recs)
        existing_canon = REG.canonical_map(all_recs)
        existing_dedup: dict = {}
        for r in all_recs:
            if r.get("dedup_key"):
                existing_dedup.setdefault(r["dedup_key"], []).append(r)

        prepared = []   # (item, design|None, bt|None, canon|None, prev|None)
        for it in queued:
            d = card_to_design(it)
            if d is None:
                prepared.append((it, None, None, None, None))
                continue
            bt = {**RC.DEFAULT_BT, **d.get("bt", {})}
            bt, _ = RC.apply_cost_floors(bt)
            canon = REG.canonical_key(d["design"], bt)
            dk = REG.dedup_key(d.get("family", "combo"),
                               d.get("signal_spec") or json.dumps(d["design"], sort_keys=True))
            same_dir = [r for r in existing_dedup.get(dk, [])
                        if REG.direction_of(r.get("params") or {}) == REG.direction_of(bt)]
            prev = existing_canon.get(canon) or (same_dir[0] if same_dir else None)
            prepared.append((it, d, bt, canon, prev))

        runnable = [(it, d, bt, canon) for (it, d, bt, canon, prev) in prepared if d is not None and prev is None]
        # DSR family counts include every runnable design in the batch (matches _run's cycle_fam)
        prior_fam = Counter(RC._family(r.get("params") or {}) for r in all_recs)
        batch_fam = Counter(RC._family(bt) for (_it, _d, bt, _c) in runnable)
        fam_n = {f: prior_fam.get(f, 0) + batch_fam.get(f, 0) for f in set(prior_fam) | set(batch_fam)}
        n_trials = base + len(runnable)

        # handle the non-runnable / already-tested items immediately (nothing to compute)
        for (it, d, bt, canon, prev) in prepared:
            if d is None:
                RQ.mark_failed(it["id"], error="card has no concrete design/bt (needs_data) — cannot run deterministically")
                summary["skipped"] += 1
            elif prev is not None:
                RQ.mark_done(it["id"], cycle_id=prev.get("cycle_id"), verdict=prev.get("verdict"),
                             result_summary=f"already tested → {prev.get('idea_id')} [{prev.get('verdict')}]",
                             cost_usd=0.0, duration_s=0.0)
                summary["skipped"] += 1

        if not runnable:
            summary.update(ran=True, reason="all selected items were skips (already-tested / needs-data)")
            _write_progress(status="done", finished_at=_now(), **{k: summary[k] for k in
                            ("total", "completed", "skipped", "reason")})
            return summary

        total = len(runnable)
        summary["ran"] = True
        summary["total"] = total
        _write_progress(status="running", started_at=started, total=total, completed=0,
                        running=min(concurrency, total), concurrency=concurrency, skipped=summary["skipped"],
                        n_trials=n_trials, verdicts={})

        # mark the whole batch running so the dashboard shows the drain in flight
        for (it, d, bt, canon) in runnable:
            RQ.mark_running(it["id"])
            batch_running_ids.append(it["id"])

        writeback_results = []
        verdicts: Counter = Counter()
        with ProcessPoolExecutor(max_workers=concurrency, initializer=_init_worker,
                                 initargs=(all_recs, fam_n, n_trials, n_perm, oos_boundary)) as ex:
            futs = {ex.submit(_worker, d): (it, d, bt, canon) for (it, d, bt, canon) in runnable}
            for fut in as_completed(futs):
                # operator Stop mid-drain (2026-07-05): stop scheduling new work NOW. Pending
                # futures are cancelled; in-flight ones finish but are NOT written back — their
                # items return to 'queued' in the finally, so Start resumes with nothing lost
                # (recompute is deterministic and $0).
                if not dry_run and CTRL.is_paused():
                    summary["paused_mid_drain"] = True
                    summary["cancelled_pending"] = sum(1 for f in futs if f.cancel())
                    break
                _touch(RESEARCH_LOCK); _touch(HARNESS_LOCK)   # keep the held locks fresh mid-drain
                it, d, bt, canon = futs[fut]
                cr = fut.result()
                wb = _writeback_one(it, d, bt, canon, cr, n_trials=n_trials, oos_boundary=oos_boundary)
                batch_running_ids.remove(it["id"])
                writeback_results.append({"idea_id": it.get("idea_id"), **wb})
                if wb["status"] == "failed":
                    summary["errors"] += 1
                else:
                    verdicts[wb["verdict"]] += 1
                    if wb.get("anomaly"):
                        summary["anomalies"].append({"cycle_id": wb["cycle_id"], "note": wb["anomaly"]})
                    if wb["verdict"] in ("PASS", "MARGINAL"):
                        summary["survivors"].append({"cycle_id": wb["cycle_id"], "design": d,
                                                     "verdict": wb["verdict"], "anomaly": wb.get("anomaly"),
                                                     "metrics": wb["metrics"], "results": wb["results"]})
                summary["completed"] += 1
                summary["verdicts"] = dict(verdicts)
                _write_progress(status="running", started_at=started, total=total,
                                completed=summary["completed"], running=min(concurrency, total - summary["completed"]),
                                concurrency=concurrency, verdicts=dict(verdicts), errors=summary["errors"],
                                anomalies=summary["anomalies"], skipped=summary["skipped"], n_trials=n_trials)

        # honest multiple-testing view of the burst (batch-scope BH, stamped onto each cycle file)
        summary["batch_bh"] = _annotate_batch_bh(writeback_results)

        try:
            import build_report as BR
            BR.build_index()
        except Exception:
            pass

        # ---- supervisor: refute survivors (rare), THEN decide promotion, then a batch digest
        paused_mid = bool(summary.get("paused_mid_drain"))
        if supervise and not mocked and not paused_mid and summary["survivors"]:
            for s in summary["survivors"]:
                verdict_refute = _supervise_survivor(s, model=sup_model, timeout=sup_timeout)
                s["refute"] = verdict_refute
        # truealpha promotion is decided HERE, after supervision — a refuted, quarantined, or
        # unreviewed PASS never enters the curated home (it stays visible for human review).
        summary["promotions"] = [_finalize_promotion(s, mocked=mocked) for s in summary["survivors"]]
        if digest and not mocked and not paused_mid:
            try:
                dg = _digest({k: summary[k] for k in ("total", "completed", "verdicts", "errors",
                              "anomalies", "survivors", "skipped")}, model=digest_model, timeout=600)
                summary["digest"] = dg["text"]
            except Exception as e:
                summary["digest_error"] = repr(e)

        summary["finished_at"] = _now()
        _write_progress(status=("paused" if paused_mid else "done"), started_at=started,
                        finished_at=summary["finished_at"],
                        total=total, completed=summary["completed"], running=0, concurrency=concurrency,
                        verdicts=dict(verdicts), errors=summary["errors"], anomalies=summary["anomalies"],
                        survivors=[{"cycle_id": s["cycle_id"], "verdict": s.get("verdict"),
                                    "refuted": (s.get("refute") or {}).get("refuted"),
                                    "promoted": next((p["promoted"] for p in summary["promotions"]
                                                      if p["cycle_id"] == s["cycle_id"]), False)}
                                   for s in summary["survivors"]],
                        skipped=summary["skipped"], digest=summary.get("digest"), n_trials=n_trials,
                        cancelled_pending=summary.get("cancelled_pending"))
        return summary
    except Exception as e:
        # ALWAYS drive the progress marker to a terminal state, else the dashboard's /api/drain
        # guard would treat a crashed drain as still-running and refuse new drains forever.
        summary["reason"] = f"drain crashed: {type(e).__name__}: {e}"
        summary["crashed"] = True
        _write_progress(status="failed", started_at=started, finished_at=_now(),
                        total=summary.get("total"), completed=summary.get("completed", 0),
                        running=0, concurrency=concurrency, verdicts=summary.get("verdicts", {}),
                        errors=summary.get("errors", 0), reason=summary["reason"])
        return summary
    finally:
        # never leave a crashed batch's items stuck 'running' — return them to 'queued' (nothing lost)
        n_reset = 0
        for rid in batch_running_ids:
            RQ.mark(rid, status="queued", started_at=None)
            n_reset += 1
        if n_reset:
            summary["reset_to_queued"] = n_reset
        _release(HARNESS_LOCK)
        _release(RESEARCH_LOCK)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--max-items", type=int, default=5, help="drain the top-N queued items (default 5)")
    g.add_argument("--all", action="store_true", help="drain the entire queue")
    ap.add_argument("--concurrency", type=int, default=None, help=f"pool size (default {_default_concurrency()})")
    ap.add_argument("--n-perm", type=int, default=500)
    ap.add_argument("--no-supervise", action="store_true", help="skip survivor refutation")
    ap.add_argument("--no-digest", action="store_true", help="skip the batch digest model call")
    ap.add_argument("--dry-run", action="store_true", help="no model calls (real deterministic backtests still run)")
    a = ap.parse_args(argv)
    res = drain(max_items=(None if a.all else a.max_items), concurrency=a.concurrency,
                n_perm=a.n_perm, supervise=not a.no_supervise, digest=not a.no_digest, dry_run=a.dry_run)
    print(f"\n=== parallel drain {'(DRY-RUN)' if a.dry_run else ''} ===")
    print(f"  ran={res['ran']} total={res.get('total')} completed={res.get('completed')} "
          f"skipped={res.get('skipped')} errors={res.get('errors')}")
    print(f"  verdicts: {res.get('verdicts')}")
    if res.get("reason"):
        print(f"  reason: {res['reason']}")
    if res.get("anomalies"):
        print(f"  anomalies: {res['anomalies']}")
    if res.get("survivors"):
        print(f"  survivors: {[s['cycle_id'] for s in res['survivors']]}")
    if res.get("digest"):
        print("\n" + res["digest"])


if __name__ == "__main__":
    main()
