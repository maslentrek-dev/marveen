#!/usr/bin/env python3
"""
intel_quality_gate.py -- pre-publish quality gate for the intel v4 daily brief.

Deterministic (no LLM) validation of a structured brief-input "signal"
against the mandatory quality rules from the proaktiv-hirszerzo-v4-setup
skill / brief-vezerlo prompt (Arnold, 2026-07-25 + v2 additions same day),
run BEFORE a signal is allowed to appear as a verified fact in the daily
brief.

Checks, run per signal (v2):
  has_source                    source field present
  has_published_date            published_at present
  has_data_as_of                data_as_of present -- CRITICAL whenever the
                                 signal carries a decision-affecting NUMBER,
                                 i.e. is_decision_signal=true OR it is
                                 price/FX-relevant OR it carries a non-empty
                                 `figures` list -- regardless of whether the
                                 data_category classifier recognised it. Also
                                 critical for the fast-changing categories
                                 (fast_changing=true / fx / energy /
                                 steel_spot_index / diesel). Informational
                                 only for a signal that carries no number at
                                 all (plain news), and for one whose `figures`
                                 are ALL individually dated -- those numbers
                                 already carry their dates, and demanding one
                                 more date on top of them would force the
                                 collector to invent a consolidated timestamp
  sufficient_sources            >=2 INDEPENDENT sources -- only checked when
                                 the signal is price/FX-relevant (a
                                 `price_type` key present at all). Counts
                                 distinct `origin` values in a structured
                                 `sources: [{outlet, origin, is_syndication}]`
                                 list (3 URLs syndicating the same Reuters
                                 feed = 1 independent source, not 3) -- falls
                                 back to the older `sources_count` int for
                                 signals that don't yet send structured
                                 sources
  price_type_valid               price_type in {offer,transaction,index,
                                 spot,estimate} -- same applicability as above
  fact_conclusion_separated      fact and conclusion both present and
                                 distinct -- CRITICAL (v2)
  maslen_impact_present          maslen_impact present (informational)
  maslen_impact_derivable        for decision signals (is_decision_signal=
                                 true): maslen_impact AND derived_from (a
                                 pointer back to the underlying figure/data)
                                 must both be present -- CRITICAL (v2), only
                                 applies to decision signals
  wording_clean                  none of the banned overclaiming words appear
                                 in `wording` (biztosan/megerositve/tartosan/
                                 egyertelmuen/kozvetlenul/elkerulhetetlenul)
  marketing_price_has_spec       if is_marketing_price: has_spec must be True
                                 -- CRITICAL
  contradicting_evidence_marked  the `contradicting_evidence` KEY must be
                                 present (value may be None/empty -- that
                                 means "checked, none found"; a MISSING key
                                 means nobody checked)
  not_duplicate                  dup_key (or, if absent, `claim`) is hashed
                                 the same way as intel_db.upsert_registry_
                                 fact's fact_hash and checked against the
                                 real known_facts_registry for an existing
                                 match
  freshness_ok                   data_as_of within the per-category max age
                                 (fx/energy: 24h, steel spot/index: 5
                                 business days, diesel: 7 days, competitor
                                 price: 30 days). A stale signal is NOT a
                                 critical failure -- it degrades to a
                                 separate "stale reference" label instead of
                                 the DEGRADED verdict, distinct from a
                                 critical failure, because a stale price is
                                 still useful for a trend comparison.
                                 UNDATED is not the same as stale: a signal
                                 carrying a decision number with no
                                 data_as_of fails this check WITHOUT the
                                 stale label (it is not old, it is unknown --
                                 calling it "usable for trend comparison"
                                 would be the overclaim this gate exists to
                                 stop). No category and no number to date =
                                 genuinely not applicable, and passes.
                                 Measured against the signal's own data_as_of,
                                 or -- when it has none but every figure is
                                 dated -- against the OLDEST figure date: a
                                 signal is only as fresh as the stalest number
                                 in it. That worst-case date is used to CHECK,
                                 never stored as if it were the signal's date
  legal_primary_source_ok         if signal_type == "legal": the source must
                                 be a primary legal source (EUR-Lex / EU
                                 Bizottsag / EU Tanacs); otherwise flagged
                                 and the effective confidence is capped at
                                 "medium" (see result["confidence_cap"])
  figures_have_sources            if a structured `figures` list is given,
                                 every entry needs its own `source` (no
                                 shared, unsplittable citation for multiple
                                 numbers)
  figures_have_data_as_of         the date half of the same rule: every
                                 `figures` entry needs its own `data_as_of`
                                 -- CRITICAL. One signal-level date must not
                                 launder several numbers that were measured
                                 at different (or unknown) times
  mixed_date_comparison_marked    if `figures` combines entries with
                                 different `data_as_of` values, the signal
                                 MUST set mixed_date_comparison=true
  fx_primary_reference_ok         if data_category == "fx" and the source is
                                 not ECB/MNB: provider+timestamp+timezone+
                                 price_type must all be present AND a
                                 methodology_note explaining the difference
                                 from the ECB/MNB reference must be given

CRITICAL checks (any one failing forces verdict=DEGRADED with the fixed
label below, REGARDLESS of how many other checks passed): has_source,
fact_conclusion_separated, and CONDITIONALLY sufficient_sources +
price_type_valid (price/FX-relevant signals only), marketing_price_has_spec
(marketing-price signals only), has_data_as_of (any signal carrying a
decision number, plus the fast-changing categories),
figures_have_data_as_of (signals with a `figures` list),
maslen_impact_derivable (decision signals only).
  DEGRADED_LABEL = "Nem kelloen ellenorzott - vezetoi dontesre nem hasznalhato."

All other failing checks are reported in result["failed"] for visibility
but do NOT by themselves force degradation. freshness_ok failing sets
result["stale"]=True with its own STALE_LABEL instead.

Input: a JSON object {"signals": [ {..fields..}, ... ]} (or a single object,
treated as one signal).

Run log: validate_batch() appends ONE line per run to store/intel-gate-log.jsonl
(override with INTEL_GATE_LOG, disable with INTEL_GATE_LOG=off). It records the
verdict, the failed checks and the SHAPE of each signal -- never its content --
so questions like "how many signals would fail if figures_have_sources became
critical?" can be answered from evidence instead of guessed. Until 2026-07-27
the gate's inputs were built in a prompt, piped in, and lost: there was no way
to look back at what the gate had let through. Writing the log can never fail
the run (see _log_batch_run).

CLI:
  intel_quality_gate.py --file signals.json   validate a batch (JSON + human summary)
  intel_quality_gate.py --stdin               same, reading JSON from stdin
  intel_quality_gate.py --selftest            run the built-in test cases

Usage from Python:
  from intel_quality_gate import validate_signal, validate_batch
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import intel_db  # noqa: E402  (path insert must precede this import)

VALID_PRICE_TYPES = ("offer", "transaction", "index", "spot", "estimate")

# Case-insensitive substring match against the exact Hungarian forms the
# skill enumerates. Deliberately NOT stemmed/normalized: matching the literal
# forms keeps false positives out (e.g. "kozvetlen koltseg" should not trip
# "kozvetlenul"), at the cost of missing inflected variants the collector
# didn't use verbatim -- acceptable since this is a deterministic guard, not
# an exhaustive linter; a human (Seven's audit pass) still reads the brief.
BANNED_WORDS = (
    "biztosan", "megerősítve", "megerositve", "tartósan", "tartosan",
    "egyértelműen", "egyertelmuen", "közvetlenül", "kozvetlenul",
    "elkerülhetetlenül", "elkerulhetetlenul",
)

DEGRADED_LABEL = "Nem kelloen ellenorzott - vezetoi dontesre nem hasznalhato."
STALE_LABEL = "Elavult referencia - trendosszehasonlitasra."

# Substring match (case-insensitive) against the signal's `source` field.
PRIMARY_FX_SOURCES = ("ecb", "european central bank", "mnb", "magyar nemzeti bank")
PRIMARY_LEGAL_SOURCES = (
    "eur-lex", "eur lex", "european commission", "eu bizottsag",
    "european council", "council of the european union", "eu tanacs",
)

FX_COMMODITIES = ("EURHUF", "EURRON")
ENERGY_COMMODITIES = ("Brent", "TTF", "electricity")
STEEL_COMMODITIES = ("HRC", "CRC", "HDG", "PPGI")

DAY_S = 86400
FRESHNESS_MAX_SECONDS = {
    "fx": DAY_S,
    "energy": DAY_S,
    "diesel": 7 * DAY_S,
    "competitor_price": 30 * DAY_S,
    # "steel_spot_index" is handled separately (business days, not wall-clock)
}
STEEL_SPOT_INDEX_MAX_BUSINESS_DAYS = 5

FAST_CHANGING_CATEGORIES = ("fx", "energy", "steel_spot_index", "diesel")


def _is_price_relevant(signal: dict[str, Any]) -> bool:
    """A signal is price/FX-relevant iff it carries a price_type key at all."""
    return "price_type" in signal


def _data_category(signal: dict[str, Any]) -> str | None:
    """Best-effort data category for the freshness/fast-changing/FX rules.

    Prefers an explicit `data_category` field (fx/energy/steel_spot_index/
    diesel/competitor_price); falls back to inferring it from commodity/
    price_type/competitor-shaped fields so signals written before this field
    existed still get sensible freshness handling.
    """
    explicit = signal.get("data_category")
    if explicit:
        return explicit
    if signal.get("is_fx"):
        return "fx"
    commodity = signal.get("commodity")
    if commodity in FX_COMMODITIES:
        return "fx"
    if commodity in ENERGY_COMMODITIES:
        return "energy"
    if commodity in STEEL_COMMODITIES and signal.get("price_type") in ("spot", "index"):
        return "steel_spot_index"
    if commodity == "diesel":
        return "diesel"
    if signal.get("is_competitor_price") or ("country" in signal and "product" in signal and not commodity):
        return "competitor_price"
    return None


def _is_fast_changing(signal: dict[str, Any], price_relevant: bool, data_category: str | None) -> bool:
    if signal.get("fast_changing") is True:
        return True
    if price_relevant:
        return True
    return data_category in FAST_CHANGING_CATEGORIES


def _has_figures(signal: dict[str, Any]) -> bool:
    figures = signal.get("figures")
    return isinstance(figures, list) and bool(figures)


def _figures_all_dated(signal: dict[str, Any]) -> bool:
    """True iff there is a `figures` list and every entry carries its own date."""
    figures = signal.get("figures")
    if not _has_figures(signal):
        return False
    return all(bool(f.get("data_as_of")) for f in figures if isinstance(f, dict))


def _effective_data_as_of(signal: dict[str, Any]) -> float | None:
    """The date to measure freshness against.

    The signal-level `data_as_of` when there is one. Otherwise, if every figure
    carries its own date, the OLDEST of them -- the worst case is the honest
    one: a signal is only as fresh as the stalest number in it.

    Deliberately not written back anywhere. We use it to CHECK, we never store
    it as if it were the signal's date, because a consolidated timestamp over
    numbers measured at different moments is a fact nobody observed.
    """
    own = signal.get("data_as_of")
    if own:
        return own
    if not _figures_all_dated(signal):
        return None
    return min(f["data_as_of"] for f in signal["figures"] if isinstance(f, dict))


def _carries_decision_number(signal: dict[str, Any], price_relevant: bool) -> bool:
    """Does this signal put a NUMBER in front of a decision?

    Deliberately independent of _data_category. That classifier answers a
    different question ("how fast does this kind of number go stale?") and
    returns None when it doesn't recognise the signal -- so gating the date
    requirement on it meant the unrecognised signals, i.e. exactly the ones
    that slip through, switched the date check off for themselves. A 6.25% MNB
    base rate reached the brief that way on 2026-07-27: not price_relevant, in
    no commodity category, therefore never date-checked. That number was real
    until 2026-06-24 and four weeks out of date by the time it was collected,
    which is the sharper illustration: with no data_as_of, a figure that was
    true in June is indistinguishable from one that is true today.

    The three markers below are properties the collector states directly about
    the signal, not inferences drawn from its wording.
    """
    return (
        bool(signal.get("is_decision_signal"))
        or price_relevant
        or _has_figures(signal)
    )


def _business_days_between(start_s: float, end_s: float) -> int:
    """Count weekday (Mon-Fri) boundaries crossed between two unix timestamps.

    Simple calendar-day-based count, NOT holiday-aware (documented
    limitation -- good enough for a freshness gate, not a settlement
    calculation). Negative/zero if end <= start.

    Uses localtime (not gmtime) for the weekday, matching how
    intel_db._parse_date builds date-only timestamps via time.mktime --
    gmtime would misread the weekday by a day near local midnight in any
    non-UTC timezone (e.g. CEST, UTC+2: local midnight is 22:00 UTC the
    PREVIOUS day).
    """
    if end_s <= start_s:
        return 0
    days = int((end_s - start_s) // DAY_S)
    full_weeks, remainder = divmod(days, 7)
    business_days = full_weeks * 5
    start_weekday = time.localtime(start_s).tm_wday  # 0=Mon .. 6=Sun
    for i in range(remainder):
        if (start_weekday + i) % 7 < 5:
            business_days += 1
    return business_days


def _freshness_status(
    signal: dict[str, Any],
    data_category: str | None,
    carries_decision_number: bool,
    now: float,
) -> str:
    """One of: "ok" | "stale" | "undated" | "na".

    This used to return None for two unrelated reasons -- "no category, so
    there is no age limit to apply" and "no data_as_of, so there is nothing to
    measure" -- and the caller counted both as passing. The second one is not a
    non-applicable check, it is an unanswerable one: a number nobody dated.
    Splitting them is what lets an undated decision number fail here while a
    dateless piece of plain news still legitimately passes.

    "undated" is kept distinct from "stale" on purpose: stale carries the
    "usable for trend comparison" label, which would be a claim about an age we
    precisely do not know.
    """
    data_as_of = _effective_data_as_of(signal)
    if not data_as_of:
        return "undated" if carries_decision_number else "na"
    if not data_category:
        return "na"
    if data_category == "steel_spot_index":
        fresh = _business_days_between(data_as_of, now) <= STEEL_SPOT_INDEX_MAX_BUSINESS_DAYS
        return "ok" if fresh else "stale"
    limit = FRESHNESS_MAX_SECONDS.get(data_category)
    if limit is None:
        # A dated category with no age limit of its own (e.g. "macro"): the
        # date is present and recorded, there is simply no threshold to test.
        return "na"
    return "ok" if (now - data_as_of) <= limit else "stale"


def _independent_source_count(signal: dict[str, Any]) -> int:
    sources = signal.get("sources")
    if isinstance(sources, list) and sources:
        origins = {s.get("origin") for s in sources if isinstance(s, dict) and s.get("origin")}
        return len(origins)
    return int(signal.get("sources_count") or 0)


def _fact_hash(content: str) -> str:
    """Same scheme as intel_db.upsert_registry_fact's fact_hash column."""
    return hashlib.sha256(content.encode()).hexdigest()[:32]


def _known_fact_hashes() -> set[str]:
    with intel_db._conn() as con:  # noqa: SLF001 -- reusing the module's own connection helper
        rows = con.execute("SELECT fact_hash FROM known_facts_registry WHERE fact_hash IS NOT NULL").fetchall()
    return {r[0] for r in rows}


def _source_matches(source: str, keywords: tuple[str, ...]) -> bool:
    s = (source or "").lower()
    return any(k in s for k in keywords)


def validate_signal(
    signal: dict[str, Any],
    known_hashes: set[str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Run every check against one signal dict. Returns the per-signal result.

    known_hashes: precomputed set of known_facts_registry.fact_hash values,
    so validate_batch() queries the DB once instead of once per signal.
    Queries it itself if not given (single-signal convenience path).
    now: injectable clock for freshness tests; defaults to time.time().
    """
    now = time.time() if now is None else now
    checks: dict[str, bool] = {}
    price_relevant = _is_price_relevant(signal)
    data_category = _data_category(signal)
    fast_changing = _is_fast_changing(signal, price_relevant, data_category)
    is_decision = bool(signal.get("is_decision_signal"))
    carries_decision_number = _carries_decision_number(signal, price_relevant)

    checks["has_source"] = bool(signal.get("source"))
    checks["has_published_date"] = bool(signal.get("published_at"))
    checks["has_data_as_of"] = bool(signal.get("data_as_of"))

    if price_relevant:
        checks["sufficient_sources"] = _independent_source_count(signal) >= 2
        checks["price_type_valid"] = signal.get("price_type") in VALID_PRICE_TYPES
    else:
        checks["sufficient_sources"] = True   # not applicable
        checks["price_type_valid"] = True      # not applicable

    fact = signal.get("fact")
    conclusion = signal.get("conclusion")
    checks["fact_conclusion_separated"] = bool(fact) and bool(conclusion) and fact != conclusion

    checks["maslen_impact_present"] = bool(signal.get("maslen_impact"))
    if is_decision:
        checks["maslen_impact_derivable"] = bool(signal.get("maslen_impact")) and bool(signal.get("derived_from"))
    else:
        checks["maslen_impact_derivable"] = True  # not applicable

    wording = (signal.get("wording") or "").lower()
    checks["wording_clean"] = not any(w in wording for w in BANNED_WORDS)

    if signal.get("is_marketing_price"):
        checks["marketing_price_has_spec"] = bool(signal.get("has_spec"))
    else:
        checks["marketing_price_has_spec"] = True  # not applicable

    checks["contradicting_evidence_marked"] = "contradicting_evidence" in signal

    dedup_source = signal.get("dup_key") or signal.get("claim") or ""
    if known_hashes is None:
        known_hashes = _known_fact_hashes()
    checks["not_duplicate"] = (not dedup_source) or (_fact_hash(dedup_source) not in known_hashes)

    freshness = _freshness_status(signal, data_category, carries_decision_number, now)
    checks["freshness_ok"] = freshness in ("ok", "na")

    confidence_cap: str | None = None
    if signal.get("signal_type") == "legal":
        checks["legal_primary_source_ok"] = _source_matches(signal.get("source", ""), PRIMARY_LEGAL_SOURCES)
        if not checks["legal_primary_source_ok"]:
            confidence_cap = "medium"
    else:
        checks["legal_primary_source_ok"] = True  # not applicable

    figures = signal.get("figures")
    if _has_figures(signal):
        checks["figures_have_sources"] = all(bool(f.get("source")) for f in figures if isinstance(f, dict))
        checks["figures_have_data_as_of"] = all(
            bool(f.get("data_as_of")) for f in figures if isinstance(f, dict)
        )
        distinct_dates = {f.get("data_as_of") for f in figures if isinstance(f, dict)}
        distinct_dates.discard(None)
        needs_mixed_marker = len(distinct_dates) > 1
        checks["mixed_date_comparison_marked"] = (not needs_mixed_marker) or bool(signal.get("mixed_date_comparison"))
    else:
        checks["figures_have_sources"] = True             # not applicable
        checks["figures_have_data_as_of"] = True           # not applicable
        checks["mixed_date_comparison_marked"] = True      # not applicable

    if data_category == "fx" and not _source_matches(signal.get("source", ""), PRIMARY_FX_SOURCES):
        has_meta = all(signal.get(k) for k in ("provider", "timestamp", "timezone", "price_type"))
        checks["fx_primary_reference_ok"] = has_meta and bool(signal.get("methodology_note"))
    else:
        checks["fx_primary_reference_ok"] = True  # not applicable / is the primary reference

    critical_checks = {"has_source", "fact_conclusion_separated"}
    if price_relevant:
        critical_checks |= {"sufficient_sources", "price_type_valid"}
    if signal.get("is_marketing_price"):
        critical_checks.add("marketing_price_has_spec")
    # The date requirement no longer waits for the classifier to recognise the
    # signal: carrying a decision number is enough on its own. fast_changing
    # stays in the OR so an explicitly flagged or categorised signal without
    # any of the three markers is still covered.
    #
    # Exception: fully dated figures already satisfy the rule. Demanding a
    # signal-level date ON TOP of them would push a collector with figures from
    # different days to pick one of those days as "the" date -- inventing a
    # consolidated timestamp nobody measured. That is the same fabrication as
    # backfilling a guessed date, only pointed forwards, so the per-figure
    # dates are accepted as the answer.
    if (carries_decision_number or fast_changing) and not _figures_all_dated(signal):
        critical_checks.add("has_data_as_of")
    if _has_figures(signal):
        critical_checks.add("figures_have_data_as_of")
    if is_decision:
        critical_checks.add("maslen_impact_derivable")

    failed = [name for name, ok in checks.items() if not ok]
    critical_failed = any(name in failed for name in critical_checks)

    result: dict[str, Any] = {
        "checks": checks,
        "failed": failed,
        "critical_checks_applied": sorted(critical_checks),
        "critical_failed": critical_failed,
        "freshness_status": freshness,
        "verdict": "DEGRADED" if critical_failed else "PASS",
    }
    if critical_failed:
        result["degraded_label"] = DEGRADED_LABEL
    if freshness == "stale":
        result["stale"] = True
        result["stale_label"] = STALE_LABEL
    if confidence_cap:
        result["confidence_cap"] = confidence_cap
    return result


DEFAULT_GATE_LOG_PATH = Path(__file__).resolve().parent.parent / "store" / "intel-gate-log.jsonl"
GATE_LOG_DISABLED_VALUES = ("off", "0", "false", "none", "")


def _gate_log_path() -> Path | None:
    """The run-log path, or None when logging is switched off."""
    override = os.environ.get("INTEL_GATE_LOG")
    if override is None:
        return DEFAULT_GATE_LOG_PATH
    if override.strip().lower() in GATE_LOG_DISABLED_VALUES:
        return None
    return Path(override)


def _signal_identifier(signal: dict[str, Any]) -> str:
    """A stable handle for a signal that is NOT its content.

    `dup_key` is an identifier and goes in as-is. `claim` is a sentence, so
    when it is the only handle we log its hash: the log has to be linkable back
    to a brief without becoming a second copy of the brief.
    """
    dup_key = signal.get("dup_key")
    if dup_key:
        return str(dup_key)
    claim = signal.get("claim")
    if claim:
        return "claim_sha256:" + hashlib.sha256(str(claim).encode()).hexdigest()[:12]
    return "unidentified"


def _signal_shape(signal: dict[str, Any]) -> dict[str, Any]:
    """Counts and booleans only -- the questions we need to answer are about
    coverage ("how many figures carry their own source?"), never about wording.
    """
    figures = signal.get("figures")
    figures = figures if isinstance(figures, list) else []
    entries = [f for f in figures if isinstance(f, dict)]
    return {
        "price_relevant": _is_price_relevant(signal),
        "is_decision_signal": bool(signal.get("is_decision_signal")),
        "data_category": _data_category(signal),
        "signal_type": signal.get("signal_type"),
        "has_signal_data_as_of": bool(signal.get("data_as_of")),
        "has_published_at": bool(signal.get("published_at")),
        "independent_sources": _independent_source_count(signal),
        "n_figures": len(entries),
        "figures_with_source": sum(1 for f in entries if f.get("source")),
        "figures_with_data_as_of": sum(1 for f in entries if f.get("data_as_of")),
    }


def _log_batch_run(signals: list[dict[str, Any]], results: list[dict[str, Any]]) -> None:
    """Append one line describing this run. NEVER raises.

    The blanket except is deliberate and load-bearing. The daily brief treats
    any gate failure as "send no brief at all", so an unwritable disk or a
    read-only store directory must not turn into silence about the actual
    signals. The audit trail is allowed to be missing; the brief is not allowed
    to disappear because the audit trail was missing.
    """
    try:
        path = _gate_log_path()
        if path is None:
            return
        record = {
            "run_at": int(time.time()),
            "run_at_local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "n_signals": len(results),
            "signals": [
                {
                    "id": _signal_identifier(signal),
                    "verdict": r["verdict"],
                    "failed": r["failed"],
                    "critical_failed": r["critical_failed"],
                    "freshness_status": r.get("freshness_status"),
                    "stale": bool(r.get("stale")),
                    "shape": _signal_shape(signal),
                }
                for signal, r in zip(signals, results)
            ],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 -- see the docstring; swallowing is the point
        pass


def validate_batch(signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate a list of signals against the DB's known-fact hashes ONCE."""
    known_hashes = _known_fact_hashes()
    results = []
    for i, signal in enumerate(signals):
        r = validate_signal(signal, known_hashes=known_hashes)
        r["signal_index"] = i
        r["signal_dup_key"] = signal.get("dup_key") or signal.get("claim")
        results.append(r)
    _log_batch_run(signals, results)
    return results


def format_human_summary(results: list[dict[str, Any]]) -> str:
    lines = []
    for r in results:
        tag = "PASS" if r["verdict"] == "PASS" else "DEGRADED"
        ident = r.get("signal_dup_key") or f"signal[{r.get('signal_index')}]"
        lines.append(f"[{tag}] {ident}")
        if r["failed"]:
            lines.append(f"  failed: {', '.join(r['failed'])}")
        if r["verdict"] == "DEGRADED":
            lines.append(f"  -> {r['degraded_label']}")
        if r.get("stale"):
            lines.append(f"  -> {r['stale_label']}")
        if r.get("freshness_status") == "undated":
            # Spelled out because "freshness_ok" in the failed list reads like
            # "old", and the point of the split is that this one is not old.
            lines.append("  -> Datum nelkuli dontesi szam: nincs data_as_of -- nem elavult, hanem ismeretlen koru.")
        if r.get("confidence_cap"):
            lines.append(f"  -> confidence capped at {r['confidence_cap']} (needs primary legal source)")
    return "\n".join(lines)


# --- self-test --------------------------------------------------------------

def _selftest_cases() -> list[tuple[str, dict[str, Any], str, frozenset[str], dict[str, Any]]]:
    """(label, signal, expected_verdict, expected_failed_checks, expected_extras) tuples.

    expected_extras checks any of "stale"/"confidence_cap" present in the
    result and their values. Kept inline (not JSON) so the intent of each
    case is readable next to its expected outcome.
    """
    now = time.time()
    good = {
        "claim": "HDG ar 5%-kal emelkedett az ArcelorMittal Q3 arlistajaban",
        "source": "ArcelorMittal hivatalos arlista",
        "published_at": now - 5 * DAY_S,
        "data_as_of": now - 3600,  # 1h old -> fresh for "energy"-class thresholds too
        "sources": [
            {"outlet": "Reuters", "origin": "Reuters", "is_syndication": False},
            {"outlet": "Fastmarkets", "origin": "Fastmarkets", "is_syndication": False},
        ],
        "price_type": "offer",
        "fact": "Az ArcelorMittal Q3 HDG ajanlati ara 650 EUR/t-rol 682 EUR/t-re emelkedett.",
        "conclusion": "A kovetkezo HDG beszerzesnel szamolni kell a magasabb alapanyagarral.",
        "maslen_impact": "HDG alapanyagar kozvetlen bemenet a tetőfedő termekekhez.",
        "wording": "Az arlista szerint az ar emelkedett.",
        "is_marketing_price": False,
        "has_spec": False,
        "contradicting_evidence": None,
        "dup_key": "hdg-price-2026-07-24-arcelormittal",
    }

    no_source = dict(good, source="", dup_key="test-no-source")

    # 3 URLs, all syndicating ONE Fastmarkets feed -> 1 independent origin, not 3.
    syndicated_sources = dict(
        good,
        sources=[
            {"outlet": "url1.example", "origin": "Fastmarkets", "is_syndication": True},
            {"outlet": "url2.example", "origin": "Fastmarkets", "is_syndication": True},
            {"outlet": "url3.example", "origin": "Fastmarkets", "is_syndication": True},
        ],
        dup_key="test-syndicated-not-independent",
    )

    missing_price_type = dict(good, price_type=None, dup_key="test-missing-price-type")

    marketing_no_spec = dict(
        good, is_marketing_price=True, has_spec=False,
        dup_key="test-marketing-no-spec",
    )
    del marketing_no_spec["price_type"]

    fact_equals_conclusion = dict(good, conclusion=good["fact"], dup_key="test-fact-eq-conclusion")

    fast_changing_no_data_date = dict(good, dup_key="test-fx-no-data-date")
    del fast_changing_no_data_date["data_as_of"]

    non_fast_changing_no_data_date = dict(good, dup_key="test-plain-news-no-data-date")
    del non_fast_changing_no_data_date["data_as_of"]
    del non_fast_changing_no_data_date["price_type"]
    non_fast_changing_no_data_date["sources_count"] = 1

    # The real escape from 2026-07-27: a central-bank rate that never existed.
    # No price_type, no commodity, data_category "macro" -> the classifier says
    # nothing, which used to switch the date check off for exactly this signal.
    undated_macro_decision = {
        "claim": "Az MNB alapkamat 6,25%",
        "source": "MNB",
        "published_at": now - DAY_S,
        "data_category": "macro",
        "is_decision_signal": True,
        "derived_from": "mnb-alapkamat-2026-07",
        "fact": "Az MNB alapkamata 6,25%.",
        "conclusion": "A HUF finanszirozasi koltseg ujraszamolando.",
        "maslen_impact": "A forintos beszerzesi hitelkeret koltsege.",
        "wording": "Az alapkamat 6,25%.",
        "contradicting_evidence": None,
        "dup_key": "test-undated-macro-decision",
    }
    dated_macro_decision = dict(
        undated_macro_decision, data_as_of=now - 2 * DAY_S,
        dup_key="test-dated-macro-decision",
    )

    decision_no_derivation = dict(
        good, is_decision_signal=True, dup_key="test-decision-no-derived-from",
    )

    decision_with_derivation = dict(
        good, is_decision_signal=True, derived_from="price_benchmark_registry:HRC-20260724-abc123",
        dup_key="test-decision-with-derived-from",
    )

    stale_energy = dict(
        good,
        data_category="energy",
        commodity="Brent",
        data_as_of=now - 3 * DAY_S,  # 3 days old, energy limit is 24h
        dup_key="test-stale-energy",
    )

    stale_steel_index = dict(
        good,
        data_category="steel_spot_index",
        commodity="HRC",
        price_type="index",
        data_as_of=now - 12 * DAY_S,  # far more than 5 business days
        dup_key="test-stale-steel-index",
    )

    legal_bad_source = dict(
        good, signal_type="legal", source="valami hirportal",
        dup_key="test-legal-not-primary",
    )
    legal_good_source = dict(
        good, signal_type="legal", source="EUR-Lex 2026/1384",
        dup_key="test-legal-primary-ok",
    )

    figures_shared_source = dict(
        good,
        figures=[
            {"value": 5.2, "source": None, "data_as_of": now},
            {"value": 7.7, "source": None, "data_as_of": now},
        ],
        dup_key="test-figures-shared-source",
    )

    figures_undated = dict(
        good,
        figures=[
            {"value": 650, "source": "MEPS", "data_as_of": now - DAY_S},
            {"value": 682, "source": "Fastmarkets"},  # sourced, but nobody dated it
        ],
        dup_key="test-figures-undated-entry",
    )

    # Every figure dated, no signal-level date: the numbers ARE dated, so the
    # signal must not be forced to name one summary date for all of them.
    figures_dated_no_signal_date = dict(
        good,
        figures=[
            {"value": 650, "source": "MEPS", "data_as_of": now - 2 * DAY_S},
            {"value": 682, "source": "Fastmarkets", "data_as_of": now - DAY_S},
        ],
        mixed_date_comparison=True,
        dup_key="test-figures-dated-no-signal-date",
    )
    del figures_dated_no_signal_date["data_as_of"]

    # Same, but one figure is undated -> the signal-level date is required
    # again, and the per-figure check fails too. Both critical.
    figures_partly_dated_no_signal_date = dict(
        figures_dated_no_signal_date,
        figures=[
            {"value": 650, "source": "MEPS", "data_as_of": now - 2 * DAY_S},
            {"value": 682, "source": "Fastmarkets"},
        ],
        dup_key="test-figures-partly-dated-no-signal-date",
    )

    # Freshness falls back to the OLDEST figure date, not the newest: this one
    # is an energy signal (24h limit) whose older figure is 3 days old.
    figures_dated_oldest_is_stale = dict(
        figures_dated_no_signal_date,
        data_category="energy",
        commodity="Brent",
        figures=[
            {"value": 78.1, "source": "ICE", "data_as_of": now - 3 * DAY_S},
            {"value": 79.4, "source": "Reuters", "data_as_of": now - 1800},
        ],
        dup_key="test-figures-oldest-figure-stale",
    )

    figures_mixed_dates_unmarked = dict(
        good,
        figures=[
            {"value": 650, "source": "MEPS", "data_as_of": now - 10 * DAY_S},
            {"value": 682, "source": "MEPS", "data_as_of": now},
        ],
        dup_key="test-figures-mixed-dates-unmarked",
    )
    figures_mixed_dates_marked = dict(
        figures_mixed_dates_unmarked, mixed_date_comparison=True,
        dup_key="test-figures-mixed-dates-marked",
    )

    fx_other_provider_no_methodology = dict(
        good, data_category="fx", commodity="EURHUF", source="XE.com",
        dup_key="test-fx-other-provider-no-methodology",
    )
    fx_other_provider_with_methodology = dict(
        fx_other_provider_no_methodology,
        provider="XE.com", timestamp=int(now), timezone="UTC", price_type="spot",
        methodology_note="XE realtime midpoint, differs from ECB's once-daily reference fixing.",
        dup_key="test-fx-other-provider-with-methodology",
    )
    fx_ecb_source = dict(
        good, data_category="fx", commodity="EURHUF", source="ECB reference rate",
        dup_key="test-fx-ecb-source",
    )

    return [
        ("clean signal: 2 independent sources, fresh, everything present",
         good, "PASS", frozenset(), {}),
        ("CRITICAL: no source",
         no_source, "DEGRADED", frozenset({"has_source"}), {}),
        ("CRITICAL: 3 URLs syndicating one origin = NOT 2 independent sources",
         syndicated_sources, "DEGRADED", frozenset({"sufficient_sources"}), {}),
        ("CRITICAL: price/FX signal missing a valid price_type",
         missing_price_type, "DEGRADED", frozenset({"price_type_valid"}), {}),
        ("CRITICAL: marketing price with no spec",
         marketing_no_spec, "DEGRADED", frozenset({"marketing_price_has_spec"}), {}),
        ("CRITICAL (v2): fact and conclusion identical",
         fact_equals_conclusion, "DEGRADED", frozenset({"fact_conclusion_separated"}), {}),
        ("CRITICAL (v2): fast-changing (price-relevant) signal missing data_as_of",
         fast_changing_no_data_date, "DEGRADED",
         frozenset({"has_data_as_of", "freshness_ok"}), {"freshness_status": "undated"}),
        ("non-critical: plain news signal missing data_as_of carries no number -> stays PASS",
         non_fast_changing_no_data_date, "PASS", frozenset({"has_data_as_of"}),
         {"freshness_status": "na"}),
        ("CRITICAL (v3): decision signal with a number, no data_as_of, classifier says nothing "
         "(the 6,25% MNB case) -> DEGRADED, and NOT labelled stale",
         undated_macro_decision, "DEGRADED",
         frozenset({"has_data_as_of", "freshness_ok"}),
         {"freshness_status": "undated", "stale": None}),
        ("same macro decision signal WITH data_as_of -> PASS (the rule is satisfiable)",
         dated_macro_decision, "PASS", frozenset(), {"freshness_status": "na"}),
        ("CRITICAL (v2): decision signal with maslen_impact but no derived_from",
         decision_no_derivation, "DEGRADED", frozenset({"maslen_impact_derivable"}), {}),
        ("decision signal WITH derived_from -> PASS",
         decision_with_derivation, "PASS", frozenset(), {}),
        ("non-critical: energy price 3 days old (limit 24h) -> stale, not degraded",
         stale_energy, "PASS", frozenset({"freshness_ok"}), {"stale": True}),
        ("non-critical: steel index 12 calendar days old (limit 5 business days) -> stale",
         stale_steel_index, "PASS", frozenset({"freshness_ok"}), {"stale": True}),
        ("non-critical: legal fact from a non-primary source -> confidence capped",
         legal_bad_source, "PASS", frozenset({"legal_primary_source_ok"}), {"confidence_cap": "medium"}),
        ("legal fact from EUR-Lex -> no cap",
         legal_good_source, "PASS", frozenset(), {}),
        ("non-critical: two figures sharing one unsplittable (missing) source",
         figures_shared_source, "PASS", frozenset({"figures_have_sources"}), {}),
        ("CRITICAL (v3): one figure carries no data_as_of of its own -- the signal-level "
         "date must not stand in for it",
         figures_undated, "DEGRADED", frozenset({"figures_have_data_as_of"}), {}),
        ("every figure dated, no signal-level date -> PASS (per-figure dates ARE the answer; "
         "demanding one more would invent a consolidated timestamp)",
         figures_dated_no_signal_date, "PASS", frozenset({"has_data_as_of"}), {"freshness_status": "na"}),
        ("CRITICAL (v3): one figure undated -> the signal-level date is required again",
         figures_partly_dated_no_signal_date, "DEGRADED",
         frozenset({"has_data_as_of", "figures_have_data_as_of", "freshness_ok"}),
         {"freshness_status": "undated"}),
        ("freshness falls back to the OLDEST figure, not the newest -> stale, not degraded",
         figures_dated_oldest_is_stale, "PASS", frozenset({"has_data_as_of", "freshness_ok"}),
         {"stale": True, "freshness_status": "stale"}),
        ("non-critical: figures at different dates without the mixed_date_comparison marker",
         figures_mixed_dates_unmarked, "PASS", frozenset({"mixed_date_comparison_marked"}), {}),
        ("figures at different dates, properly marked -> PASS",
         figures_mixed_dates_marked, "PASS", frozenset(), {}),
        ("non-critical: FX from a non-ECB/MNB provider with no methodology note",
         fx_other_provider_no_methodology, "PASS", frozenset({"fx_primary_reference_ok"}), {}),
        ("FX from a non-ECB/MNB provider WITH full methodology note -> PASS",
         fx_other_provider_with_methodology, "PASS", frozenset(), {}),
        ("FX from ECB -> no methodology note needed, PASS",
         fx_ecb_source, "PASS", frozenset(), {}),
    ]


def run_selftest() -> int:
    cases = _selftest_cases()
    known_hashes: set[str] = set()  # self-test never touches the real DB for dedup
    now = time.time()
    passed = 0
    failed = 0
    for label, signal, expected_verdict, expected_failed, expected_extras in cases:
        result = validate_signal(signal, known_hashes=known_hashes, now=now)
        got_failed = frozenset(result["failed"])
        ok = result["verdict"] == expected_verdict and got_failed == expected_failed
        for key, val in expected_extras.items():
            ok = ok and result.get(key) == val
        status = "OK" if ok else "MISMATCH"
        print(f"[{status}] {label}")
        print(f"    verdict={result['verdict']} failed={sorted(got_failed)}"
              f"{' stale=' + str(result.get('stale')) if 'stale' in result else ''}"
              f"{' confidence_cap=' + str(result.get('confidence_cap')) if 'confidence_cap' in result else ''}")
        if not ok:
            print(f"    EXPECTED verdict={expected_verdict} failed={sorted(expected_failed)} extras={expected_extras}")
        if result["verdict"] == "DEGRADED":
            assert result["degraded_label"] == DEGRADED_LABEL
        if ok:
            passed += 1
        else:
            failed += 1
    print(f"\nself-test: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


def _cli() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Pre-publish quality gate for the intel v4 daily brief")
    ap.add_argument("--file", help="path to a JSON file: {\"signals\": [...]} or a single signal object")
    ap.add_argument("--stdin", action="store_true", help="read the same JSON shape from stdin")
    ap.add_argument("--selftest", action="store_true", help="run the built-in test cases")
    args = ap.parse_args()

    if args.selftest:
        return run_selftest()

    if args.file:
        raw = Path(args.file).read_text()
    elif args.stdin:
        raw = sys.stdin.read()
    else:
        ap.print_help()
        return 1

    data = json.loads(raw)
    signals = data["signals"] if isinstance(data, dict) and "signals" in data else (
        data if isinstance(data, list) else [data]
    )
    results = validate_batch(signals)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    print("\n--- summary ---")
    print(format_human_summary(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
