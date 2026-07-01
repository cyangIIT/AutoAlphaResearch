#!/usr/bin/env python3
"""Unified tested-ideas registry for the auto alpha-research harness.

Single append-only source of truth (state/tested_ideas.jsonl) so the harness never
re-tests an idea it has already run. One JSON object per line. Pure stdlib.

A "dedup_key" is a stable hash of (family + normalized signal_spec). Before testing a
new idea the scout/harness calls `check` to see whether an equivalent idea is already
recorded; identical keys are skipped, near-matches are surfaced for human judgement.

Commands
--------
  python registry.py seed                 # seed from factor_lab leaderboard (idempotent)
  python registry.py add <record.json>    # append one record (or '-' for stdin)
  python registry.py check --family combo --spec "z_value AND z_quality"
  python registry.py check --text "value quality"
  python registry.py list [--verdict NO_PASS] [--family combo] [--limit 50]
  python registry.py stats
  python registry.py dedupkey --family combo --spec "z_value*z_quality"

Verdicts:  SURVIVES | PASS | MARGINAL | NO_PASS | DEAD | IN_PROGRESS
Classes:   A (strong) | B (weak edge) | C (archive)
No registry entry approves live capital — this is a research map only.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # alpha_harness/
STATE = ROOT / "state"
# Override with env ALPHA_REGISTRY_FILE (e.g. "smoke.jsonl") for throwaway/dry runs.
REGISTRY_PATH = STATE / os.environ.get("ALPHA_REGISTRY_FILE", "tested_ideas.jsonl")
FACTOR_LAB = ROOT.parent / "factor_lab"
LEADERBOARD_CSV = FACTOR_LAB / "goals" / "leaderboard.csv"

FAMILIES = {"technical", "fundamental", "macro", "combo", "conditional", "event", "other"}
VERDICTS = {"SURVIVES", "PASS", "MARGINAL", "NO_PASS", "DEAD", "IN_PROGRESS"}

# Where the IDEA came from, independent of `source` (the URL/handle). Lets the program
# measure whether ideas it derived ITSELF beat ideas lifted from others — the "learn to
# find alpha by yourself" loop. See docs/SOURCE_CATALOG.md for the taxonomy.
#   external     - mechanism lifted from an outside source (paper / post / venue); cite it.
#   self_derived - the harness generated it by reasoning over its own registry + principles.
#   hybrid       - external mechanism, but the specific interaction/conditioning is self-derived.
PROVENANCE = {"external", "self_derived", "hybrid"}
_PROVENANCE_ALIASES = {
    "self": "self_derived", "self-derived": "self_derived", "selfderived": "self_derived",
    "self_learnt": "self_derived", "self-learnt": "self_derived", "self_learned": "self_derived",
    "internal": "self_derived", "derived": "self_derived",
    "others": "external", "other": "external", "literature": "external", "paper": "external",
    "post": "external", "venue": "external", "published": "external", "url": "external",
    "mixed": "hybrid", "combo": "hybrid",
}


def norm_provenance(p: str) -> str:
    """Map free-text provenance (incl. the user's 'self'/'others' wording) onto the canonical
    set; unknown/blank -> '' (unspecified). Lenient on purpose so a prereg typo never crashes."""
    p = (p or "").strip().lower().replace(" ", "_")
    if not p:
        return ""
    if p in PROVENANCE:
        return p
    return _PROVENANCE_ALIASES.get(p, "")


# Canonical record fields (others allowed but these are always present).
FIELDS = [
    "idea_id", "dedup_key", "canonical", "title", "source", "provenance", "family", "hypothesis",
    "signal_spec", "panel_cols", "engine", "params", "n_trials_dsr", "metrics", "gates",
    "classification", "verdict", "notes", "prereg_hash", "report_path", "cycle_id",
    "tested_at",
]


# --------------------------------------------------------------------------- utils
def _today() -> str:
    return _dt.date.today().isoformat()


def normalize_spec(text: str) -> str:
    """Lowercase, collapse whitespace, drop non-alphanumerics so trivially-different
    spellings of the same signal map to the same key."""
    t = (text or "").lower()
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(sorted(t.split()))          # order-insensitive token bag


# Generic quant/boilerplate tokens stripped before *fuzzy* similarity so distinctive
# content (the actual factor/mechanism) drives near-match detection, not shared scaffolding.
_STOP = {
    "single", "published", "anomaly", "sector", "z", "size", "residualized", "lo", "top",
    "decile", "signal", "the", "and", "of", "a", "an", "vs", "ratio", "premium", "returns",
    "return", "high", "low", "factor", "stocks", "stock", "with", "to", "in", "on", "for",
    "by", "is", "are", "be", "as", "or", "at", "no", "trade", "band", "net", "bps", "ew",
    "equal", "weight", "monthly", "cross", "section", "panel", "pit", "long", "short", "tilt",
}


def _content_tokens(text: str) -> set:
    return {w for w in normalize_spec(text).split() if w not in _STOP and len(w) > 2}


def dedup_key(family: str, signal_spec: str) -> str:
    basis = f"{(family or '').strip().lower()}::{normalize_spec(signal_spec)}"
    return hashlib.sha1(basis.encode()).hexdigest()[:16]


# Core backtest params that change a design's identity (cost/cadence/selection).
_BT_CORE = ("n_q", "schedule", "cost_bps", "borrow_bps", "band_exit", "long_short")


def canonical_key(design: dict, bt: dict | None = None) -> str:
    """Robust dedup key from the structured design dict + core backtest params (NOT free-text
    prose). Two designs that compute the same signal the same way always collide here, so the
    'never re-test' guarantee no longer depends on matching prose."""
    bt = bt or {}
    basis = {"design": design or {}, "bt": {k: bt.get(k) for k in _BT_CORE}}
    blob = json.dumps(basis, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


def prereg_hash(spec_obj) -> str:
    blob = json.dumps(spec_obj, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def load_all() -> list[dict]:
    if not REGISTRY_PATH.exists():
        return []
    out = []
    for ln in REGISTRY_PATH.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln:
            out.append(json.loads(ln))
    return out


def _append(rec: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with REGISTRY_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def make_record(*, idea_id, title, source, family, hypothesis, signal_spec,
                panel_cols=None, engine="factor_lab", params=None, n_trials_dsr=0,
                metrics=None, gates=None, classification="", verdict="IN_PROGRESS",
                notes="", prereg_hash="", report_path="", cycle_id="", tested_at=None,
                canonical="", provenance="") -> dict:
    family = (family or "other").strip().lower()
    if family not in FAMILIES:
        family = "other"
    if verdict not in VERDICTS:
        raise SystemExit(f"bad verdict {verdict!r}; must be one of {sorted(VERDICTS)}")
    return {
        "idea_id": idea_id,
        "dedup_key": dedup_key(family, signal_spec),
        "canonical": canonical,
        "title": title,
        "source": source,
        "provenance": norm_provenance(provenance),
        "family": family,
        "hypothesis": hypothesis,
        "signal_spec": signal_spec,
        "panel_cols": panel_cols or [],
        "engine": engine,
        "params": params or {},
        "n_trials_dsr": int(n_trials_dsr),
        "metrics": metrics or {},
        "gates": gates or {},
        "classification": classification,
        "verdict": verdict,
        "notes": notes,
        "prereg_hash": prereg_hash,
        "report_path": report_path,
        "cycle_id": cycle_id,
        "tested_at": tested_at or _today(),
    }


def add_record(rec: dict) -> dict:
    """Validate, fill dedup_key, append. Returns the stored record."""
    rec.setdefault("family", "other")
    rec["family"] = rec["family"].strip().lower()
    if rec["family"] not in FAMILIES:
        rec["family"] = "other"
    rec.setdefault("verdict", "IN_PROGRESS")
    if rec["verdict"] not in VERDICTS:
        raise SystemExit(f"bad verdict {rec['verdict']!r}")
    rec["provenance"] = norm_provenance(rec.get("provenance", ""))
    rec["dedup_key"] = dedup_key(rec["family"], rec.get("signal_spec", rec.get("title", "")))
    rec.setdefault("tested_at", _today())
    for f in FIELDS:
        rec.setdefault(f, "" if f not in ("panel_cols",) else [])
    _append(rec)
    return rec


# --------------------------------------------------------------------------- check
def check(family: str | None, spec: str | None, text: str | None) -> dict:
    recs = load_all()
    result = {"exact": [], "fuzzy": []}
    if spec is not None:
        key = dedup_key(family or "", spec)
        result["query_key"] = key
        result["exact"] = [r for r in recs if r.get("dedup_key") == key]
    toks = _content_tokens(text or spec or "")
    if toks:
        for r in recs:
            if r in result["exact"]:
                continue
            htoks = _content_tokens(" ".join([str(r.get("title", "")), str(r.get("signal_spec", "")),
                                              str(r.get("hypothesis", "")), str(r.get("idea_id", ""))]))
            shared = toks & htoks
            overlap = len(shared)
            # require >=2 distinctive shared tokens (or full overlap of a short query)
            if overlap >= 2 or (overlap >= 1 and overlap == len(toks)):
                result["fuzzy"].append({"idea_id": r.get("idea_id"), "family": r.get("family"),
                                        "verdict": r.get("verdict"), "overlap": overlap,
                                        "shared": sorted(shared), "signal_spec": r.get("signal_spec")})
    result["fuzzy"].sort(key=lambda x: -x["overlap"])
    result["fuzzy"] = result["fuzzy"][:12]
    result["already_tested"] = bool(result["exact"])
    return result


# --------------------------------------------------------------------------- seed
_FAMILY_HINT = {  # crude classifier for the published zoo by anomaly name
    "momentum": "technical", "reversal": "technical", "vol": "technical", "beta": "technical",
    "52": "technical", "max": "technical", "skew": "technical", "seasonality": "technical",
    "amihud": "technical", "turnover": "technical", "illiquid": "technical",
}


def _zoo_family(name: str) -> str:
    n = name.lower()
    for k, fam in _FAMILY_HINT.items():
        if k in n:
            return fam
    return "fundamental"


def seed() -> int:
    """Import the factor_lab known-factor-zoo leaderboard as NO_PASS/MARGINAL/SURVIVES
    records so dedup is meaningful from cycle 1. Idempotent (skips keys already present)."""
    if not LEADERBOARD_CSV.exists():
        print(f"no leaderboard at {LEADERBOARD_CSV}; nothing to seed")
        return 0
    import csv
    existing = {r.get("dedup_key") for r in load_all()}
    n = 0
    with LEADERBOARD_CSV.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            name = row.get("anomaly", "").strip()
            if not name:
                continue
            fam = _zoo_family(name)
            cls = row.get("class", "DEAD").strip().upper()
            verdict = {"SURVIVES": "SURVIVES", "MARGINAL": "MARGINAL"}.get(cls, "NO_PASS")
            classification = {"SURVIVES": "A", "MARGINAL": "B"}.get(cls, "C")
            spec = f"single published anomaly {name} (sector-z + size-residualized, LO top-decile)"
            key = dedup_key(fam, spec)
            if key in existing:
                continue
            rec = make_record(
                idea_id=f"zoo:{name}", title=name, source="zoo:factor_lab",
                family=fam, hypothesis=row.get("rationale", ""), signal_spec=spec,
                panel_cols=[name], engine="factor_lab",
                params={"n_q": 10, "schedule": "M", "cost_bps": 25, "borrow_bps": 50,
                        "long_short": True, "band_exit": 0.30},
                n_trials_dsr=59,
                metrics={k: row.get(k) for k in ("lo_sharpe", "lo_t", "ls_sharpe", "PSR",
                                                 "DSR", "ff_alpha", "ff_alpha_t", "turnover")},
                gates={}, classification=classification, verdict=verdict,
                notes=f"Imported from factor_lab zoo leaderboard ({row.get('source','')}).",
                report_path=str(LEADERBOARD_CSV), cycle_id="seed:zoo",
            )
            _append(rec)
            existing.add(key)
            n += 1
    # Your own best prior finding (an internal baseline) can also be seeded here as a
    # MARGINAL/SURVIVES record via make_record(), so every new cycle dedups against it too.
    # The specific internal baseline is omitted from this public excerpt — seed your own the
    # same way the zoo rows are appended above.
    print(f"seeded {n} records into {REGISTRY_PATH}")
    return n


# --------------------------------------------------------------------------- list/stats
def cmd_list(verdict, family, limit, provenance=None):
    recs = load_all()
    if verdict:
        recs = [r for r in recs if r.get("verdict") == verdict]
    if family:
        recs = [r for r in recs if r.get("family") == family]
    if provenance:
        want = norm_provenance(provenance)
        recs = [r for r in recs if r.get("provenance") == want]
    recs = recs[-limit:] if limit else recs
    for r in recs:
        m = r.get("metrics", {})
        prov = (r.get("provenance") or "-")[:4]
        head = f"[{r.get('verdict','?'):11s}] {prov:4s} {r.get('idea_id','?'):42s} ({r.get('family','?')})"
        print(head)
    print(f"\n{len(recs)} record(s).")


def stats():
    recs = load_all()
    by_v, by_f, by_p = {}, {}, {}
    for r in recs:
        by_v[r.get("verdict", "?")] = by_v.get(r.get("verdict", "?"), 0) + 1
        by_f[r.get("family", "?")] = by_f.get(r.get("family", "?"), 0) + 1
        by_p[r.get("provenance") or "?"] = by_p.get(r.get("provenance") or "?", 0) + 1
    print(f"total tested ideas: {len(recs)}")
    print("by verdict:", json.dumps(by_v, sort_keys=True))
    print("by family :", json.dumps(by_f, sort_keys=True))
    # provenance: external / self_derived / hybrid / '?' (legacy rows written before the field).
    print("by source :", json.dumps(by_p, sort_keys=True))


def _score(r: dict):
    """A comparable 'how alive' score across heterogeneous records: prefer the holdable
    long-only-active Sharpe, fall back to L/S net, then the zoo's lo_sharpe."""
    m = r.get("metrics", {}) or {}
    for k in ("lo_active_sharpe", "ls_net_sharpe", "lo_sharpe"):
        v = m.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return float("-inf")


def best(limit=15):
    """Program-wide leaderboard — the running 'best so far' across all cycles + the zoo."""
    recs = [r for r in load_all() if _score(r) > float("-inf")]
    recs.sort(key=_score, reverse=True)
    print(f"{'idea_id':46s} {'verdict':9s} {'score':>6s}  family")
    for r in recs[:limit]:
        print(f"{r.get('idea_id','?')[:46]:46s} {r.get('verdict','?'):9s} "
              f"{_score(r):+6.2f}  {r.get('family','?')}")
    print(f"\n(score = holdable long-only-active Sharpe where available; {len(recs)} scored records)")
    return recs[:limit]


# --------------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("seed")
    sub.add_parser("stats")
    pb = sub.add_parser("best")
    pb.add_argument("--limit", type=int, default=15)

    pa = sub.add_parser("add")
    pa.add_argument("path", help="path to a record JSON, or '-' for stdin")

    pc = sub.add_parser("check")
    pc.add_argument("--family", default=None)
    pc.add_argument("--spec", default=None)
    pc.add_argument("--text", default=None)

    pl = sub.add_parser("list")
    pl.add_argument("--verdict", default=None)
    pl.add_argument("--family", default=None)
    pl.add_argument("--provenance", default=None, help="external | self_derived | hybrid (aliases: self/others)")
    pl.add_argument("--limit", type=int, default=0)

    pk = sub.add_parser("dedupkey")
    pk.add_argument("--family", required=True)
    pk.add_argument("--spec", required=True)

    a = ap.parse_args(argv)
    if a.cmd == "seed":
        seed()
    elif a.cmd == "stats":
        stats()
    elif a.cmd == "best":
        best(a.limit)
    elif a.cmd == "add":
        raw = sys.stdin.read() if a.path == "-" else Path(a.path).read_text(encoding="utf-8")
        obj = json.loads(raw)
        recs = obj if isinstance(obj, list) else [obj]
        for r in recs:
            stored = add_record(r)
            print(f"added {stored['idea_id']} key={stored['dedup_key']} verdict={stored['verdict']}")
    elif a.cmd == "check":
        print(json.dumps(check(a.family, a.spec, a.text), indent=2, ensure_ascii=False))
    elif a.cmd == "list":
        cmd_list(a.verdict, a.family, a.limit, a.provenance)
    elif a.cmd == "dedupkey":
        print(dedup_key(a.family, a.spec))


if __name__ == "__main__":
    main()
