#!/usr/bin/env python3
"""Normalized idea-card schema — the shared contract between the Scout (Track A), the
deterministic Triage (Track B), and the Data-Unlock manager (Track C).

A *card* is one candidate research idea. The Scout may emit messy/partial cards (a model
wrote them); `normalize_card` coerces any such dict into the canonical shape below so the
deterministic stages can reason over a stable schema. Pure stdlib except an OPTIONAL, cheap
import of `combo_signals.BLOCKS` (a static dict — importing it does NOT load the heavy panel)
to decide whether a card's required inputs already exist on the factor_lab panel.

Canonical card fields
---------------------
  id                stable, unique, kebab/colon slug (derived if missing)
  scout_id          which scout run produced it (provenance of the *card*, not the idea)
  date_found        ISO timestamp the card was normalized
  title             one-line human title
  hypothesis        the economic mechanism / why it should predict returns
  mechanism         short "expected signal mechanism" (falls back to hypothesis)
  category          on_panel | needs_data | monitor_only      (the triage-relevant axis)
  needs_data        bool mirror of category=="needs_data"     (back-compat with old cards)
  family            technical|fundamental|macro|combo|conditional|event|other
  provenance        external | self_derived | hybrid           (registry.PROVENANCE)
  source_url        primary URL (if any)
  citation          free-text citation / source description
  design            structured design dict the runner understands (or {} if not yet testable)
  required_inputs   exact panel inputs the design needs (friendly block names or raw cols)
  panel_cols        back-compat alias kept in sync with required_inputs
  pit_risks         point-in-time / look-ahead / survivorship risks to watch
  universe          intended universe (default "factor_lab US large-cap monthly")
  frequency         rebalance frequency (default "M")
  difficulty        1-5 estimated implementation difficulty (5 = hardest)
  priority          1-10 (10 = test first)
  novelty           why this is not a re-blend of something already rejected
  fingerprint       stable dedup hash (canonical design key, or family+mechanism)
  next_action       the single concrete next step
  raw               the original scout dict (kept for audit)

This module is import-only; it never calls a model and never writes files.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import registry as REG  # noqa: E402  pure stdlib, cheap

CATEGORIES = {"on_panel", "needs_data", "monitor_only"}

# A frozen snapshot of combo_signals.BLOCKS friendly names, used ONLY as a fallback if that
# import fails (it should not). Keep loosely in sync; the live import is authoritative.
_BLOCKS_FALLBACK = {
    "value", "quality", "momentum", "improvement", "momentum6", "earnings_yield",
    "ebit_yield", "fcf_yield", "sales_yield", "book_to_market", "gross_profitability", "roic",
    "roa", "cash_profitability", "accruals", "low_leverage", "op_margin", "earnings_stability",
    "fscore", "earnings_surprise", "mom_12_1", "mom_6_1", "net_issuance", "residual_momentum",
    "asset_growth", "investment", "noa", "total_accruals", "ohlson_distress", "rd_intensity",
    "intan_adj_profit", "cfo_yield", "composite_issuance", "reversal_1m", "low_vol", "high_52w",
    "lt_reversal", "max_lottery", "amihud", "seasonality", "low_beta", "div_yield", "low_skew",
    # ... plus any private point-in-time alternative-data blocks the live panel adds via the
    # data-unlock track (e.g. insider-transaction and innovation/patent families) — the exact
    # column names are omitted from this public snapshot.
}


def panel_inputs() -> set[str]:
    """Friendly block names AND their resolved column names available on the panel, WITHOUT
    loading the panel (reads the static combo_signals.BLOCKS dict). Falls back to a snapshot."""
    try:
        import combo_signals as CS  # static BLOCKS dict; does not call get_panel()
        return set(CS.BLOCKS.keys()) | set(CS.BLOCKS.values())
    except Exception:
        return set(_BLOCKS_FALLBACK)


_ALIASES_FALLBACK = {
    "quality_accel": "improvement", "quality_acceleration": "improvement",
    "quality_improvement": "improvement", "fundamental_improvement": "improvement",
    "fundamental_momentum": "improvement", "improving_quality": "improvement",
    "quality_change": "improvement", "delta_quality": "improvement",
    "price_momentum": "momentum",
}


def aliases() -> dict:
    """Scout-invented synonyms -> canonical on-panel block names (authoritative copy lives in
    combo_signals.ALIASES; falls back to a local snapshot if that import fails)."""
    try:
        import combo_signals as CS
        return dict(CS.ALIASES)
    except Exception:
        return dict(_ALIASES_FALLBACK)


def resolve_alias(name, amap: dict | None = None) -> str:
    amap = amap if amap is not None else aliases()
    return amap.get(str(name).strip().lower(), name) if isinstance(name, str) else name


def alias_design(design: dict, amap: dict | None = None) -> dict:
    """Copy of a design with block-bearing keys mapped through ALIASES to canonical on-panel
    names, so the triage on-panel check, the canonical dedup key, and combo_signals all agree.
    Design PARAMETERS (type/keep/frac/...) are untouched."""
    if not isinstance(design, dict):
        return design
    amap = amap if amap is not None else aliases()
    out = dict(design)
    for k in _BLOCK_KEYS:
        if k not in out:
            continue
        v = out[k]
        if isinstance(v, str):
            out[k] = resolve_alias(v, amap)
        elif isinstance(v, list):
            out[k] = [resolve_alias(x, amap) if isinstance(x, str) else x for x in v]
    return out


def _slug(text: str, maxlen: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    return s[:maxlen] or "idea"


# The design keys that carry FACTOR-BLOCK references, per combo_signals.build_signal:
#   raw:block · blend:blocks · conditional:rank_by,filter_by · interact:a,b ·
#   orthogonalize:block,controls · macro_blend:risk_on,risk_off · disp_tilt:leg_hi,leg_lo
# Everything else (type/keep/frac/weights/kind/schedule/sign/...) is a parameter, not an input.
_BLOCK_KEYS = ("block", "blocks", "rank_by", "filter_by", "a", "b", "controls",
               "leg_hi", "leg_lo", "risk_on", "risk_off")


def _design_blocks(design: dict) -> list[str]:
    """Factor-block names referenced by a design, read ONLY from block-bearing keys so design
    PARAMETERS (kind='bear', schedule='M', ...) are never mistaken for required panel inputs."""
    if not isinstance(design, dict):
        return []
    out: list[str] = []
    for k in _BLOCK_KEYS:
        v = design.get(k)
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            out.extend(str(x) for x in v if isinstance(x, str))
    return out


def _dedupe(seq) -> list[str]:
    seen, out = set(), []
    for b in seq:
        b = str(b)
        if b not in seen:
            seen.add(b)
            out.append(b)
    return out


def required_inputs_of(card: dict) -> list[str]:
    """The factor blocks a card needs. The structured DESIGN is authoritative (it is what the
    runner actually builds), so when a design with block references exists we use that and
    IGNORE the free-text `panel_cols`/`required_inputs` — those are model prose and routinely
    over-declare engine-computed things (regimes, prices) as if they were inputs. Only when the
    design carries no block references do we fall back to the explicit fields."""
    blocks = _design_blocks(card.get("design") or {})
    if blocks:
        return _dedupe(blocks)
    for key in ("required_inputs", "panel_cols"):
        v = card.get(key)
        if isinstance(v, list) and v:
            return _dedupe(v)
    return []


def inputs_on_panel(inputs: list[str], panel: set[str] | None = None) -> bool:
    """True iff EVERY required input already exists on the panel (so the card is testable now).
    An empty input list is NOT considered on-panel (we can't test nothing)."""
    if not inputs:
        return False
    panel = panel if panel is not None else panel_inputs()
    return all(str(i) in panel for i in inputs)


def fingerprint(card: dict) -> str:
    """Stable dedup fingerprint for a card. Uses the runner's canonical design key when a
    design dict exists (so it collides with what run_cycle_tests would assign), else a
    family+mechanism hash. This is the inbox/backlog-level 'have I seen this idea' key."""
    design = card.get("design")
    if isinstance(design, dict) and design:
        bt = card.get("bt") if isinstance(card.get("bt"), dict) else {}
        return REG.canonical_key(design, bt)
    basis = f"{(card.get('family') or 'other').strip().lower()}::" \
            f"{REG.normalize_spec(card.get('mechanism') or card.get('hypothesis') or card.get('title') or '')}"
    return hashlib.sha1(basis.encode()).hexdigest()[:16]


def infer_category(card: dict, panel: set[str] | None = None) -> str:
    """on_panel / needs_data / monitor_only. Explicit `category` wins if valid. A testable design
    whose (alias-resolved) inputs are ALL on the panel is on_panel even when the scout guessed
    needs_data — the deterministic panel check overrides a stale needs_data flag. This is what
    lets a 'derivable' idea (e.g. quality-acceleration == the on-panel improvement block) route
    to testing instead of sitting in data-unlock limbo. Otherwise an explicit needs_data flag, or
    a design with off-panel inputs, routes to needs_data; no design -> monitor_only."""
    cat = (card.get("category") or "").strip().lower()
    if cat in CATEGORIES:
        return cat
    design = card.get("design")
    has_design = isinstance(design, dict) and bool(design)
    if has_design and inputs_on_panel(required_inputs_of(card), panel):
        return "on_panel"
    if card.get("needs_data") is True:
        return "needs_data"
    if not has_design:
        return "monitor_only"          # nothing concrete to test -> watch only
    return "needs_data"                 # has a design but needs inputs we don't have yet


def _now_iso(now_iso: str | None) -> str:
    return now_iso or _dt.datetime.now().isoformat(timespec="seconds")


def normalize_card(raw: dict, *, scout_id: str | None = None,
                   now_iso: str | None = None, panel: set[str] | None = None) -> dict:
    """Coerce an arbitrary scout dict into the canonical card schema. Deterministic given
    `now_iso` (pass it in tests). Never raises on a partial/odd dict — fills sane defaults."""
    raw = raw if isinstance(raw, dict) else {}
    panel = panel if panel is not None else panel_inputs()

    family = (raw.get("family") or "other").strip().lower()
    if family not in REG.FAMILIES:
        family = "other"
    amap = aliases()
    design = alias_design(raw.get("design") if isinstance(raw.get("design"), dict) else {}, amap)
    inputs = [resolve_alias(x, amap) for x in required_inputs_of({**raw, "design": design})]

    card = {
        "id": str(raw.get("id") or raw.get("idea_id")
                  or f"{family}:{_slug(raw.get('title') or raw.get('hypothesis') or 'idea')}"),
        "scout_id": scout_id or raw.get("scout_id") or "",
        "date_found": raw.get("date_found") or _now_iso(now_iso),
        "title": str(raw.get("title") or raw.get("id") or "untitled idea")[:240],
        "hypothesis": str(raw.get("hypothesis") or "")[:2000],
        "mechanism": str(raw.get("mechanism") or raw.get("expected_mechanism")
                         or raw.get("hypothesis") or "")[:1000],
        "family": family,
        "provenance": REG.norm_provenance(raw.get("provenance", "")),
        "source_url": str(raw.get("source_url") or raw.get("url") or ""),
        "citation": str(raw.get("citation") or raw.get("source") or ""),
        "design": design,
        "required_inputs": [str(x) for x in inputs],
        "panel_cols": [resolve_alias(str(x), amap) for x in (raw.get("panel_cols") or inputs)],
        "pit_risks": str(raw.get("pit_risks") or raw.get("pit_risk") or ""),
        "universe": str(raw.get("universe") or "factor_lab US large-cap (~3877 names, 2010-25)"),
        "frequency": str(raw.get("frequency") or (design.get("schedule") if isinstance(design, dict) else "") or "M"),
        "difficulty": _clamp_int(raw.get("difficulty"), 1, 5, default=3),
        "priority": _clamp_int(raw.get("priority"), 1, 10, default=5),
        "novelty": str(raw.get("novelty") or raw.get("novelty_rationale") or "")[:1500],
        "next_action": str(raw.get("next_action") or "")[:500],
    }
    card["category"] = infer_category({**raw, **card}, panel)
    card["needs_data"] = (card["category"] == "needs_data")
    card["fingerprint"] = fingerprint(card)
    # keep the original around for audit, but strip a nested raw to avoid unbounded growth
    keep = {k: v for k, v in raw.items() if k != "raw"}
    card["raw"] = keep
    return card


def _clamp_int(v, lo, hi, default):
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def card_summary(card: dict) -> str:
    return (f"[{card.get('category','?'):11s} p{card.get('priority','?'):<2}] "
            f"{card.get('id','?')}  ({card.get('family','?')})")


if __name__ == "__main__":  # tiny self-demo / manual check
    demo = {"title": "Value among repurchasers", "family": "conditional",
            "design": {"type": "conditional", "rank_by": "value", "filter_by": "net_issuance",
                       "keep": "bottom", "frac": 0.5}, "priority": 7, "provenance": "self"}
    print(json.dumps(normalize_card(demo, scout_id="demo", now_iso="2026-06-28T12:00:00"),
                     indent=2, ensure_ascii=False))
