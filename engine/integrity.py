#!/usr/bin/env python3
"""integrity.py — runtime tamper-evidence for the judge (2026-07-05 architecture review, F2).

Three seals, all checked at the top of every orchestrated tick (cheap: ~100ms total) and
surfaced in the tick record + dashboard. Philosophy: the doctrine's "no LLM overrides Python"
must hold even against a misbehaving subprocess — tool policy (claude_runner.STAGE_POLICY) is
the wall, this module is the alarm on the wall.

  1. GIT SEAL       alpha_harness/ is a git repo tracking the code (engine/prompts/scheduler/
                    dashboard/docs; state/reports/data ignored). Uncommitted modifications to
                    TRACKED files = drift: the judge's code differs from its sealed version.
  2. CODE MANIFEST  factor_lab's src/ + goals/ .py files (the gate battery, the backtester, the
                    panel loader) are OUTSIDE this repo; their sha256 manifest is committed here
                    as engine/code_seal.json. Any edit to evaluate.py's G-gates etc. mismatches.
                    After a DELIBERATE change: `python engine/integrity.py reseal` + commit.
  3. REGISTRY CHAIN registry.verify_chain() — the tested-ideas ledger's hash chain.

Default posture is WARN-and-continue (a broken seal must never silently halt research — the
cycle_gate fail-open lesson); set ALPHA_INTEGRITY_STRICT=1 to make a drifted tick refuse to run.
"Unsealed" (no git repo yet / no manifest yet) is a note, not a failure — only positive evidence
of drift trips ok=False.

  python integrity.py            # status (exit 1 on drift)
  python integrity.py reseal     # rewrite engine/code_seal.json from the current factor_lab code
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                       # alpha_harness/
FACTOR_LAB = ROOT.parent / "factor_lab"
SEAL_PATH = HERE / "code_seal.json"
# factor_lab code that determines verdicts: the evaluation battery, backtester, stats, loaders.
MANIFEST_DIRS = (FACTOR_LAB / "src", FACTOR_LAB / "goals")


# --------------------------------------------------------------------------- git seal
def git_drift() -> dict:
    """Uncommitted modifications to TRACKED files in the alpha_harness repo. Untracked files
    (new reports, scratch) are not drift — the seal covers what was committed."""
    try:
        proc = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain",
                               "--untracked-files=no"],
                              capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return {"sealed": False, "drift": [], "note": f"git unavailable: {type(e).__name__}"}
    if proc.returncode != 0:
        return {"sealed": False, "drift": [],
                "note": "not a git repo (run: git init + commit the code to arm the seal)"}
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    return {"sealed": True, "drift": lines[:50], "note": ""}


# --------------------------------------------------------------------------- code manifest
def factor_lab_manifest(dirs=None) -> dict:
    """{relative_path: sha256[:16]} over every .py in factor_lab's src/ + goals/ (sorted)."""
    out: dict = {}
    for d in (dirs or MANIFEST_DIRS):
        d = Path(d)
        if not d.exists():
            continue
        for p in sorted(d.glob("*.py")):
            rel = f"{d.name}/{p.name}"
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    return out


def reseal(dirs=None) -> dict:
    """Write engine/code_seal.json from the CURRENT factor_lab code. Run after a deliberate
    change to factor_lab, then commit the new seal — that commit IS the human ratification."""
    import datetime as _dt
    seal = {"sealed_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "manifest": factor_lab_manifest(dirs)}
    SEAL_PATH.write_text(json.dumps(seal, indent=2, sort_keys=True), encoding="utf-8")
    return seal


def check_factor_lab(dirs=None) -> dict:
    if not SEAL_PATH.exists():
        return {"sealed": False, "changed": [],
                "note": "no code_seal.json yet (run: python engine/integrity.py reseal)"}
    try:
        sealed = json.loads(SEAL_PATH.read_text(encoding="utf-8")).get("manifest", {})
    except json.JSONDecodeError:
        return {"sealed": False, "changed": [], "note": "code_seal.json unparseable"}
    current = factor_lab_manifest(dirs)
    changed = sorted(set(k for k in set(sealed) | set(current)
                         if sealed.get(k) != current.get(k)))
    return {"sealed": True, "changed": changed, "note": ""}


# --------------------------------------------------------------------------- combined check
def check_all() -> dict:
    """One tick-time integrity snapshot. ok=False ONLY on positive drift evidence (modified
    tracked files / manifest mismatch / broken registry chain) — 'unsealed' is a note."""
    g = git_drift()
    f = check_factor_lab()
    try:
        import registry as REG
        r = REG.verify_chain()
    except Exception as e:                                    # pragma: no cover
        r = {"ok": True, "reason": f"verify unavailable: {e!r}"}
    problems = []
    if g["sealed"] and g["drift"]:
        problems.append(f"git drift: {len(g['drift'])} tracked file(s) modified")
    if f["sealed"] and f["changed"]:
        problems.append(f"factor_lab drift: {', '.join(f['changed'][:5])}")
    if not r.get("ok", True):
        problems.append(f"registry chain: {r.get('reason')}")
    return {"ok": not problems, "problems": problems,
            "git": {k: g[k] for k in ("sealed", "note")} | ({"n_drift": len(g["drift"])} if g["drift"] else {}),
            "factor_lab": {k: f[k] for k in ("sealed", "note")} | ({"changed": f["changed"][:10]} if f["changed"] else {}),
            "registry": {k: r.get(k) for k in ("ok", "chained", "legacy", "reason")}}


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "reseal":
        seal = reseal()
        print(f"sealed {len(seal['manifest'])} factor_lab file(s) -> {SEAL_PATH}")
        print("commit engine/code_seal.json to ratify.")
        return 0
    res = check_all()
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
