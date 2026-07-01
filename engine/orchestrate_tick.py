#!/usr/bin/env python3
"""The orchestrator for ONE scheduler tick — the single entry point the thin run_harness.bat
launches every 3 hours. It runs the three-track architecture in order and writes one structured
tick record, so a green Windows LastTaskResult=0 means "the tick succeeded", and the tick record
says separately whether the Scout ran, Validation ran, and the Data-Unlock stage ran.

  Track A  Scout            cheap model, EVERY tick, bounded budget        -> new inbox cards
  Track B  Triage           deterministic, EVERY tick, no model           -> TEST_NOW / unlocks
  Track C  Data-Unlock       deterministic backlog EVERY tick;
                             bounded model PLANNING at most every N hours  -> a PIT-safe plan
  Track D  Validation        full audit cycle ONLY when >=1 TEST_NOW card  -> verdicts + report

There is NO starvation guard: a drained inbox simply yields zero TEST_NOW and Validation is
skipped — the Scout still ran, so the program keeps searching at bounded cost. Model tiering is
enforced centrally by claude_runner (Scout/Validation/Data-Unlock = Sonnet; Opus only ever as a
survivor-verify subagent inside Validation). The Alpaca order tools are disallowed on every call.

  python orchestrate_tick.py --ts 20260628_141500           # a real tick (the scheduler path)
  python orchestrate_tick.py --dry-run --mock <fixtures_dir> # mocked, no tokens, isolated state

Env (all optional): ALPHA_STATE_DIR, ALPHA_WORKDIR, ALPHA_SCOUT_DISABLE / ALPHA_VALIDATION_DISABLE
/ ALPHA_DATA_UNLOCK_DISABLE (set to 1 to pause a track), ALPHA_CYCLE_MODEL (default sonnet),
ALPHA_DATA_UNLOCK_MODEL (default sonnet), ALPHA_DATA_UNLOCK_EVERY_HOURS (default 12),
ALPHA_VALIDATION_TIMEOUT_SEC (default 3600), ALPHA_DATA_UNLOCK_TIMEOUT_SEC (default 1200).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import run_scout            # noqa: E402
import triage_inbox as TRI  # noqa: E402
import data_unlock_manager as DUM  # noqa: E402
import claude_runner as CR  # noqa: E402
import attach_usage as AU   # noqa: E402

PROMPTS = ROOT / "prompts"
TICK_LOCK = "tick.lock"             # orchestrator-level lock (distinct from run_cycle_tests' harness.lock)
# A scout-only tick is fast (~6-10 min). With a short cadence (e.g. 30 min) the stale window must
# be well under the cadence so a crashed tick clears before the next one — env-overridable.
TICK_LOCK_STALE_SEC = int(os.environ.get("ALPHA_TICK_LOCK_STALE_SEC", str(25 * 60)))


def _state_dir() -> Path:
    return Path(os.environ.get("ALPHA_STATE_DIR", str(ROOT / "state")))


def _disabled(track: str) -> bool:
    return bool(os.environ.get(f"ALPHA_{track}_DISABLE"))


def _utc_cycle_id() -> str:
    return "CYCLE_" + _dt.datetime.utcnow().strftime("%Y-%m-%dT%H%M%S")


# ----------------------------------------------------------------- tick lock
def _acquire_tick_lock() -> bool:
    sd = _state_dir(); sd.mkdir(parents=True, exist_ok=True)
    lock = sd / TICK_LOCK
    if lock.exists():
        try:
            age = time.time() - float(json.loads(lock.read_text()).get("ts", 0))
        except Exception:
            age = TICK_LOCK_STALE_SEC + 1
        if age < TICK_LOCK_STALE_SEC:
            return False
    lock.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}))
    return True


def _release_tick_lock():
    try:
        (_state_dir() / TICK_LOCK).unlink()
    except FileNotFoundError:
        pass


# ----------------------------------------------------------------- prompts
def build_validation_prompt(cards: list[dict], cycle_id: str) -> str:
    tmpl = (PROMPTS / "validation_prompt.md").read_text(encoding="utf-8")
    slim = [{k: c.get(k) for k in ("id", "title", "family", "hypothesis", "provenance",
                                   "design", "required_inputs", "priority")} for c in cards]
    return (tmpl.replace("__CYCLE_ID__", cycle_id)
                .replace("__TEST_NOW_CARDS_JSON__", json.dumps(slim, indent=2, ensure_ascii=False)))


def build_data_unlock_prompt(proj: dict) -> str:
    tmpl = (PROMPTS / "data_unlock_prompt.md").read_text(encoding="utf-8")
    return (tmpl.replace("__TITLE__", str(proj.get("title") or proj.get("id")))
                .replace("__HYPOTHESIS__", str(proj.get("hypothesis") or "—"))
                .replace("__REQUIRED_DATA__", ", ".join(map(str, proj.get("required_data") or [])) or "—")
                .replace("__SCORES__", json.dumps(proj.get("scores", {}))))


# ----------------------------------------------------------------- tick
def run_tick(*, ts: str, dry_run: bool = False, mock_path: str | None = None) -> dict:
    if dry_run:
        os.environ["ALPHA_REQUIRE_MOCK"] = "1"      # belt: never hit the real CLI in a dry run
        os.environ["ALPHA_REPORTS_DIR"] = str(_state_dir() / "reports")  # isolate plan deliverables too
    cycle_model = os.environ.get("ALPHA_CYCLE_MODEL", "sonnet")
    du_model = os.environ.get("ALPHA_DATA_UNLOCK_MODEL", "sonnet")
    val_timeout = int(os.environ.get("ALPHA_VALIDATION_TIMEOUT_SEC", "3600"))
    du_timeout = int(os.environ.get("ALPHA_DATA_UNLOCK_TIMEOUT_SEC", "1200"))
    du_every = float(os.environ.get("ALPHA_DATA_UNLOCK_EVERY_HOURS", "12"))

    rec = {
        "tick_id": f"tick_{ts}", "tick_ts": _dt.datetime.now().isoformat(timespec="seconds"),
        "dry_run": dry_run,
        "scout": {"ran": False, "reason": ""}, "triage": {"ran": False},
        "validation": {"ran": False, "reason": ""}, "data_unlock": {"ran": False, "reason": ""},
        "total_cost_usd": 0.0, "decisions": {},
    }
    if not _acquire_tick_lock():
        rec["skipped"] = "another tick is running (tick.lock held)"
        _write_tick(rec)
        return rec
    try:
        _stage_scout(rec, dry_run, mock_path)
        test_now, data_unlock_cards = _stage_triage(rec)
        _stage_data_unlock(rec, data_unlock_cards, du_model, du_timeout, du_every, dry_run, mock_path)
        _stage_validation(rec, test_now, cycle_model, val_timeout, dry_run, mock_path)
    finally:
        _release_tick_lock()

    rec["total_cost_usd"] = round(sum(
        (rec[s].get("cost_usd") or 0.0) for s in ("scout", "validation", "data_unlock")), 6)
    # refresh the program index (activity + spend-by-stage panels). Skip in dry-run so the
    # production reports/index.html is never touched by a mocked tick.
    if not dry_run:
        try:
            import build_report as BR
            BR.build_index()
        except Exception as e:
            rec["decisions"]["index_rebuild_error"] = repr(e)
    _write_tick(rec)
    return rec


def _stage_scout(rec, dry_run, mock_path):
    if _disabled("SCOUT"):
        rec["scout"] = {"ran": False, "reason": "ALPHA_SCOUT_DISABLE"}
        return
    s = run_scout.run(mock_path=mock_path)
    s.pop("_new_cards", None)
    rec["scout"] = {"ran": True, "status": s["status"], "model": s["model"], "mocked": s["mocked"],
                    "cost_usd": s["cost_usd"], "duration_s": s["duration_s"],
                    "sources_searched": s["sources_searched"], "scout_turns": s.get("scout_turns"),
                    "ideas_created": s["ideas_created"], "dupes_rejected": s["dupes_rejected"],
                    "candidates_returned": s["candidates_returned"], "error": s.get("error")}
    if s["status"] != "error":
        AU.log_cost({"total_cost_usd": s["cost_usd"]}, "scout")


def _stage_triage(rec):
    res = TRI.triage()
    TRI.write_log(res)
    c = res["counts"]
    rec["triage"] = {"ran": True, "n_cards": res["n_cards"], **{k.lower(): c[k] for k in c}}
    rec["decisions"]["triage"] = (f"TEST_NOW={c['TEST_NOW']} DATA_UNLOCK={c['DATA_UNLOCK']} "
                                  f"WATCHLIST={c['WATCHLIST']} dup={c['REJECT_DUPLICATE']} "
                                  f"untestable={c['REJECT_UNTESTABLE']}")
    return res["test_now_cards"], res["data_unlock_cards"]


def _stage_data_unlock(rec, data_unlock_cards, model, timeout, every_hours, dry_run, mock_path):
    # deterministic part ALWAYS runs: fold new unlocks into the durable backlog + pick the active one
    b = DUM.ingest(data_unlock_cards)
    b = DUM.select_active(b)
    DUM.save_backlog(b)
    active = b.get("active_project")
    info = {"ran": False, "ingested": len(data_unlock_cards), "active_project": active,
            "n_backlog": len(b.get("projects", {}))}
    if _disabled("DATA_UNLOCK"):
        info["reason"] = "ALPHA_DATA_UNLOCK_DISABLE"
        rec["data_unlock"] = info
        return
    if not active:
        info["reason"] = "no active unlock project"
        rec["data_unlock"] = info
        return
    if not DUM.is_due(b, every_hours=every_hours):
        info["reason"] = f"not due (<{every_hours}h since last planning run)"
        rec["data_unlock"] = info
        return
    # bounded model PLANNING run
    proj = b["projects"][active]
    r = CR.run_claude(build_data_unlock_prompt(proj), model=model, stage="data_unlock",
                      timeout_s=timeout, mock_path=mock_path)
    info.update({"ran": True, "model": r["model"], "mocked": r["mocked"], "cost_usd": r["cost_usd"],
                 "duration_s": r["duration_s"], "error": r["error"]})
    if r["ok"]:
        result = CR.extract_json_object(r["result_text"])
        b = DUM.apply_planning_result(active, result, model=r["model"], cost_usd=r["cost_usd"], b=b)
        DUM.save_backlog(b)
        info["project_status"] = b["projects"][active]["status"]
        info["human_action_required"] = b["projects"][active].get("human_action_required", "")
        AU.log_cost({"total_cost_usd": r["cost_usd"]}, "data_unlock")
    else:
        info["reason"] = f"planning call failed: {r['error']}"
    rec["data_unlock"] = info


def _stage_validation(rec, test_now, model, timeout, dry_run, mock_path):
    if _disabled("VALIDATION"):
        rec["validation"] = {"ran": False, "reason": "ALPHA_VALIDATION_DISABLE"}
        return
    if not test_now:
        rec["validation"] = {"ran": False, "reason": "no TEST_NOW candidate (validation correctly skipped)"}
        return
    # ASYNC mode (production default): never run the heavy validation cycle inside the fast scout
    # tick — enqueue the candidates for the decoupled research_worker so scouting stays on cadence.
    if os.environ.get("ALPHA_VALIDATION_ASYNC"):
        import research_queue as RQ
        added = RQ.enqueue_cards(test_now, source="triage_test_now")
        rec["validation"] = {
            "ran": False, "async": True,
            "reason": (f"enqueued {len(added)} candidate(s) for the async research worker"
                       if added else "candidate(s) already in the research queue"),
            "enqueued": added, "n_candidates": len(test_now),
            "candidate_ids": [c["id"] for c in test_now],
        }
        return
    cycle_id = _utc_cycle_id()
    prompt = build_validation_prompt(test_now, cycle_id)
    r = CR.run_claude(prompt, model=model, stage="validation", timeout_s=timeout, mock_path=mock_path)
    info = {"ran": True, "cycle_id": cycle_id, "model": r["model"], "mocked": r["mocked"],
            "cost_usd": r["cost_usd"], "duration_s": r["duration_s"], "ok": r["ok"],
            "n_candidates": len(test_now), "candidate_ids": [c["id"] for c in test_now],
            "error": r["error"]}
    # cost ledger always; report attach only for a real run (dry-run must not touch prod reports)
    AU.log_cost({"total_cost_usd": r["cost_usd"]}, "validation", cycle_id=cycle_id)
    if not dry_run and r["ok"]:
        cy = AU.attach_to_cycle({"total_cost_usd": r["cost_usd"], **r["tokens"]})
        info["cycle_attached"] = cy.name if cy else None
    rec["validation"] = info


def _write_tick(rec: dict):
    sd = _state_dir(); sd.mkdir(parents=True, exist_ok=True)
    with (sd / "tick_log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ts", default=_dt.datetime.now().strftime("%Y%m%d_%H%M%S"),
                    help="tick timestamp tag (the .bat passes the scheduler timestamp)")
    ap.add_argument("--dry-run", action="store_true", help="mocked, isolated, no tokens, no prod reports")
    ap.add_argument("--mock", default=None, help="dir with scout.json/validation.json/data_unlock.json fixtures")
    a = ap.parse_args(argv)
    rec = run_tick(ts=a.ts, dry_run=a.dry_run, mock_path=a.mock)
    sc, tr, va, du = rec["scout"], rec.get("triage", {}), rec["validation"], rec["data_unlock"]
    print(f"\n=== tick {rec['tick_id']} {'(DRY-RUN)' if a.dry_run else ''} ===")
    print(f"  Scout      : ran={sc.get('ran')} status={sc.get('status','-')} "
          f"created={sc.get('ideas_created','-')} cost=${sc.get('cost_usd',0)}")
    print(f"  Triage     : {rec['decisions'].get('triage','-')}")
    print(f"  DataUnlock : ran={du.get('ran')} active={du.get('active_project','-')} "
          f"reason={du.get('reason','-')} cost=${du.get('cost_usd',0)}")
    print(f"  Validation : ran={va.get('ran')} reason={va.get('reason','-')} "
          f"cycle={va.get('cycle_id','-')} cost=${va.get('cost_usd',0)}")
    print(f"  TOTAL COST : ${rec['total_cost_usd']}")


if __name__ == "__main__":
    main()
