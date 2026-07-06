#!/usr/bin/env python3
"""program_review.py — the scheduled RESEARCH-LEAD review stage (2026-07-05 review, F5c).

The three-layer doctrine assigns frontier models the job of challenging assumptions and
re-aiming the search — work that previously happened only in ad-hoc human sessions (the
2026-07-01/02 senior audits). This module makes it a bounded, infrequent, structural stage:

  TRIGGERS (deterministic, `is_due`):
    * the registry grew >= ALPHA_REVIEW_EVERY_RECORDS (default 50) since the last review, OR
    * >= ALPHA_REVIEW_EVERY_DAYS (default 14) elapsed, OR
    * an anomaly quarantine fired since the last review (parallel_drain.json) — an implausibly
      good result is exactly the infrequent-but-strategic event the frontier tier exists for.
    First-ever check BOOTSTRAPS the state (not due) so a fresh install never fires immediately.

  INPUT: a deterministic DOSSIER (registry stats by family x direction cell, verdict history,
  scout yield, triage funnel, spend by stage, provenance mix, unexplored grid cells).

  OUTPUT DISCIPLINE (the crucial part): the model returns a critique + 0-5 direction PROPOSALS.
  The critique lands in reports/reviews/ as a memo; the proposals are normalized into ordinary
  idea cards and appended to the INBOX — they re-enter through the same triage -> prereg ->
  gates as every scout card. The research lead recommends; it never touches state, parameters,
  or gates directly (its tool policy in claude_runner strips write capability anyway).

  python program_review.py --status          # is a review due? show the state
  python program_review.py --dossier         # print the deterministic dossier JSON
  python program_review.py --force [--dry]   # run one review now (real model call unless mocked)

Env: ALPHA_REVIEW_MODEL (default opus), ALPHA_REVIEW_TIMEOUT_SEC (default 1800),
     ALPHA_REVIEW_EVERY_RECORDS (50), ALPHA_REVIEW_EVERY_DAYS (14), ALPHA_REVIEW_DISABLE.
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
import claude_runner as CR      # noqa: E402
import attach_usage as AU       # noqa: E402

PROMPTS = ROOT / "prompts"


def _state_dir() -> Path:
    return Path(os.environ.get("ALPHA_STATE_DIR", str(ROOT / "state")))


def _reports_dir() -> Path:
    return Path(os.environ.get("ALPHA_REPORTS_DIR", str(ROOT / "reports")))


def _state_path() -> Path:
    return _state_dir() / "program_review.json"


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def _load_state() -> dict:
    p = _state_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def _save_state(st: dict) -> None:
    sd = _state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    _state_path().write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")


def _read_jsonl_tail(path: Path, n: int) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines()[-n:]:
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    return out


# --------------------------------------------------------------------------- due logic
def is_due(*, now: _dt.datetime | None = None) -> tuple[bool, str]:
    """Deterministic review trigger. Bootstraps state on first call (returns not-due)."""
    st = _load_state()
    n_recs = len(REG.load_all())
    if not st.get("last_run"):
        _save_state({"last_run": _now(), "last_registry_count": n_recs, "runs": 0,
                     "note": "bootstrap — first review fires on the records/days trigger"})
        return False, "bootstrap (state initialized; not due)"
    every_rec = int(os.environ.get("ALPHA_REVIEW_EVERY_RECORDS", "50"))
    every_days = float(os.environ.get("ALPHA_REVIEW_EVERY_DAYS", "14"))
    grown = n_recs - int(st.get("last_registry_count", 0))
    if grown >= every_rec:
        return True, f"registry grew {grown} records (>= {every_rec}) since the last review"
    try:
        last = _dt.datetime.fromisoformat(str(st["last_run"]))
        days = ((now or _dt.datetime.now()) - last).total_seconds() / 86400.0
    except (TypeError, ValueError):
        days = 0.0
    if days >= every_days:
        return True, f"{days:.1f} days (>= {every_days:g}) since the last review"
    # anomaly quarantine since last review -> instant escalation
    drain = _state_dir() / "parallel_drain.json"
    if drain.exists():
        try:
            d = json.loads(drain.read_text(encoding="utf-8"))
            if d.get("anomalies") and str(d.get("updated_at", "")) > str(st["last_run"]):
                return True, f"anomaly quarantine fired ({len(d['anomalies'])}) since the last review"
        except json.JSONDecodeError:
            pass
    return False, (f"not due ({grown}/{every_rec} records, {days:.1f}/{every_days:g} days)")


# --------------------------------------------------------------------------- dossier
def build_dossier() -> dict:
    """Deterministic program-state dossier the research lead reviews. Pure reads, no model."""
    recs = REG.load_all()
    by_family: dict = {}
    by_verdict: dict = {}
    cells: dict = {}
    for r in recs:
        fam = (r.get("family") or "other").strip().lower()
        by_family[fam] = by_family.get(fam, 0) + 1
        v = r.get("verdict") or "?"
        by_verdict[v] = by_verdict.get(v, 0) + 1
        d = REG.direction_of(r.get("params") or {})
        cell = f"{fam}|{d.get('cap_subset') or 'full'}|{d.get('schedule')}|" \
               f"{'LS' if d.get('long_short') else 'LO'}"
        cells[cell] = cells.get(cell, 0) + 1
    # unexplored grid cells (bounded enumeration over the axes the engine can already test)
    fams = ("technical", "fundamental", "macro", "combo", "conditional", "event")
    unexplored = []
    for fam in fams:
        for cap in ("full", "large", "mid", "small"):
            for sched in ("M", "Q", "A"):
                for ls in ("LS", "LO"):
                    if f"{fam}|{cap}|{sched}|{ls}" not in cells:
                        unexplored.append(f"{fam}|{cap}|{sched}|{ls}")
    scout = _read_jsonl_tail(_state_dir() / "scout_log.jsonl", 40)
    dry_streak = 0
    for e in reversed(scout):
        if (e.get("ideas_created") or 0) > 0:
            break
        dry_streak += 1
    prov = {"external": 0, "self_derived": 0, "hybrid": 0}
    pairing_viol = 0
    for e in scout:
        for k in prov:
            prov[k] += (e.get("provenance_mix") or {}).get(k, 0)
        if e.get("pairing_ok") is False:
            pairing_viol += 1
    tri = _read_jsonl_tail(_state_dir() / "triage_log.jsonl", 20)
    funnel: dict = {}
    for t in tri:
        for k, v in (t.get("counts") or {}).items():
            funnel[k] = funnel.get(k, 0) + v
    spend: dict = {}
    for c in _read_jsonl_tail(_state_dir() / "cost_log.jsonl", 5000):
        st = c.get("stage", "other")
        v = c.get("total_cost_usd")
        if isinstance(v, (int, float)):
            spend[st] = round(spend.get(st, 0.0) + v, 4)
    recent = [{"idea_id": r.get("idea_id"), "verdict": r.get("verdict"),
               "family": r.get("family"),
               "ls_net_sharpe": (r.get("metrics") or {}).get("ls_net_sharpe"),
               "lo_active_sharpe": (r.get("metrics") or {}).get("lo_active_sharpe")}
              for r in recs[-12:]]
    return {
        "generated_at": _now(),
        "registry": {"total": len(recs), "by_family": by_family, "by_verdict": by_verdict,
                     "tested_cells": len(cells), "recent": recent},
        "grid": {"unexplored_cells_n": len(unexplored),
                 "unexplored_sample": unexplored[:40]},
        "scout": {"recent_ticks": len(scout),
                  "created": sum(e.get("ideas_created") or 0 for e in scout),
                  "dupes": sum(e.get("dupes_rejected") or 0 for e in scout),
                  "cost_usd": round(sum(e.get("cost_usd") or 0 for e in scout), 4),
                  "dry_streak": dry_streak,
                  "provenance_mix": prov, "pairing_violations": pairing_viol},
        "triage_funnel_recent": funnel,
        "spend_by_stage_alltime": spend,
    }


# --------------------------------------------------------------------------- run
def run_review(*, mock_path: str | None = None, dry: bool = False,
               due_reason: str = "") -> dict:
    model = os.environ.get("ALPHA_REVIEW_MODEL", "opus")
    timeout = int(os.environ.get("ALPHA_REVIEW_TIMEOUT_SEC", "1800"))
    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    dossier = build_dossier()
    tmpl = (PROMPTS / "program_review_prompt.md").read_text(encoding="utf-8")
    prompt = tmpl.replace("__DOSSIER_JSON__", json.dumps(dossier, indent=2, ensure_ascii=False))

    r = CR.run_claude(prompt, model=model, stage="review", timeout_s=timeout, mock_path=mock_path)
    rec = {"review_id": f"review_{ts}", "ts": _now(), "due_reason": due_reason,
           "model": r["model"], "mocked": r["mocked"], "ok": r["ok"],
           "cost_usd": r["cost_usd"], "duration_s": r["duration_s"],
           "cards_emitted": 0, "memo_path": None, "error": r["error"]}
    if not r["ok"]:
        return rec

    obj = CR.extract_json_object(r["result_text"])
    critique = str(obj.get("critique_md") or r["result_text"] or "")[:20000]
    raw_cards = obj.get("direction_cards")
    raw_cards = [c for c in raw_cards if isinstance(c, dict)][:5] if isinstance(raw_cards, list) else []

    out_dir = _reports_dir() / "reviews"
    out_dir.mkdir(parents=True, exist_ok=True)
    memo = out_dir / f"PROGRAM_REVIEW_{ts}.md"
    memo.write_text(
        f"# Program review — {ts}\n\nmodel: {r['model']}  cost: ${r['cost_usd']}  "
        f"trigger: {due_reason or 'manual'}\n\n{critique}\n\n---\n\n"
        f"## Dossier snapshot\n\n```json\n{json.dumps(dossier, indent=2, ensure_ascii=False)[:8000]}\n```\n",
        encoding="utf-8")
    rec["memo_path"] = str(memo)

    if raw_cards and not dry:
        import run_scout as RS
        scout_id = f"review_{ts}"
        panel = CARD.panel_inputs()
        norm = []
        for c in raw_cards:
            c = dict(c)
            c.setdefault("provenance", "self_derived")
            c["citation"] = c.get("citation") or "program_review"
            n = CARD.normalize_card(c, scout_id=scout_id, panel=panel)
            n["source"] = "program_review"
            norm.append(n)
        new, dups = RS.dedup_new(norm)
        if new:
            RS._append_inbox(new)
        rec["cards_emitted"] = len(new)
        rec["cards_duplicate"] = len(dups)

    if (r["cost_usd"] or 0) > 0 and not dry:
        AU.log_cost({"total_cost_usd": r["cost_usd"]}, "review")

    st = _load_state()
    st.update({"last_run": _now(), "last_registry_count": len(REG.load_all()),
               "runs": int(st.get("runs", 0)) + 1, "last_memo": rec["memo_path"]})
    _save_state(st)
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--dossier", action="store_true")
    ap.add_argument("--force", action="store_true", help="run a review now regardless of due")
    ap.add_argument("--dry", action="store_true", help="don't append cards / log cost")
    ap.add_argument("--mock", default=None)
    a = ap.parse_args(argv)
    if a.dossier:
        print(json.dumps(build_dossier(), indent=2, ensure_ascii=False))
        return
    if a.status:
        due, why = is_due()
        print(json.dumps({"due": due, "why": why, "state": _load_state()}, indent=2))
        return
    if a.force:
        rec = run_review(mock_path=a.mock, dry=a.dry, due_reason="manual --force")
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return
    ap.print_help()


if __name__ == "__main__":
    main()
