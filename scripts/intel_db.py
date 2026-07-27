#!/usr/bin/env python3
"""
intel_db.py -- Proactive Intelligence registry: schema + Python API + CLI.

A small SQLite-backed store that lets an hourly "collector" scheduled task
persist findings and a daily "brief" scheduled task read them back, so the
brief is built from accumulated structured facts instead of whatever happens
to be in the session context. Ships with two seed task templates:
seed-scheduled-tasks/intel-collector and seed-scheduled-tasks/intel-daily-brief.

Tables (created automatically on first use, see SCHEMA):
  known_facts_registry              facts with domain, source tier, status,
                                     priority, and (since 2026-07-25) publish/
                                     data-as-of/verified dates, confidence
                                     level, validity condition, MASLEN area
  watchlist                         directions worth tracking that are not
                                     yet facts
  decision_log                      recommendations with reasoning and
                                     falsifiability, plus (since 2026-07-25)
                                     the triggering headline, a distinct
                                     conclusion, confidence, and a later
                                     correct/incorrect/unclear verdict
  active_focus                      currently prioritized topics with expiry
  unverified_claims_registry        claims below the known-facts bar:
                                     marketing price, rumor, analyst
                                     expectation, single-source, unofficial,
                                     social media -- never surfaced as fact
  price_benchmark_registry          commodity/FX benchmarks (HRC, CRC, HDG,
                                     PPGI, Brent, TTF, electricity, diesel,
                                     EURHUF, EURRON, ...) with unit, currency,
                                     region, incoterm, delivery basis, price
                                     type (offer/index/transaction)
  competitor_intelligence_registry  competitor pricing/specs with country,
                                     site, product, thickness, coating, VAT,
                                     freight, warranty, verified flag

Database location: store/intel.db next to this repo by default; override
with the INTEL_DB environment variable (absolute path).

CLI (see --help of each subcommand):
  intel_db.py init                          create the schema (idempotent)
  intel_db.py add-fact --title .. --domain .. --source .. --tier 1 --content ..
  intel_db.py add-claim --title .. --domain .. --claim-type .. --source .. --content ..
  intel_db.py add-price --commodity .. --value .. --unit .. --currency .. --price-type .. --data-date .. --source ..
  intel_db.py add-competitor --country .. --product .. --price .. --date .. --source ..
  intel_db.py add-watch --title .. --domain .. --direction ..
  intel_db.py add-focus --topic .. [--mode deep|transient] [--days N]
  intel_db.py log-decision --recommendation .. --reasoning .. ...
  intel_db.py set-verdict --id .. --verdict correct|incorrect|unclear
  intel_db.py dump [--days N]               JSON of everything the brief reads
  intel_db.py                               health counters (row counts)

Usage from Python:
  import sys; sys.path.insert(0, "scripts")
  from intel_db import get_active_registry, get_watchlist, get_active_focus

See docs/intel-registry.md for how the collector and the brief fit together.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

DB_PATH = Path(
    os.environ.get("INTEL_DB", Path(__file__).resolve().parent.parent / "store" / "intel.db")
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS known_facts_registry (
  id TEXT PRIMARY KEY,
  title TEXT,
  domain TEXT,
  source TEXT,
  source_tier INTEGER CHECK(source_tier IN (1,2,3)),
  status TEXT CHECK(status IN ('new','evolving','stable','closed')),
  priority_score REAL,
  content TEXT,
  fact_hash TEXT UNIQUE,
  created_at INTEGER,
  updated_at INTEGER,
  expires_at INTEGER
);
CREATE TABLE IF NOT EXISTS watchlist (
  id TEXT PRIMARY KEY,
  title TEXT,
  domain TEXT,
  direction TEXT,
  days_tracked INTEGER,
  notes TEXT,
  created_at INTEGER,
  updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS decision_log (
  id TEXT PRIMARY KEY,
  date INTEGER,
  recommendation TEXT,
  reasoning TEXT,
  assumption TEXT,
  evidence TEXT,
  what_would_falsify TEXT,
  owner_reaction TEXT,
  outcome TEXT,
  created_at INTEGER
);
CREATE TABLE IF NOT EXISTS active_focus (
  id TEXT PRIMARY KEY,
  topic TEXT,
  mode TEXT CHECK(mode IN ('deep','transient')),
  started_at INTEGER,
  expires_at INTEGER,
  status TEXT CHECK(status IN ('active','closed')),
  notes TEXT
);
CREATE TABLE IF NOT EXISTS unverified_claims_registry (
  id TEXT PRIMARY KEY,
  title TEXT,
  domain TEXT,
  claim_type TEXT CHECK(claim_type IN
    ('marketing_price','rumor','analyst_expectation','single_source','unofficial','social_media')),
  source TEXT,
  published_at INTEGER,
  content TEXT,
  maslen_area TEXT,
  created_at INTEGER,
  updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS price_benchmark_registry (
  id TEXT PRIMARY KEY,
  commodity TEXT,
  value REAL,
  unit TEXT,
  currency TEXT,
  region TEXT,
  incoterm TEXT,
  delivery_basis TEXT CHECK(delivery_basis IN ('exworks','delivered') OR delivery_basis IS NULL),
  price_type TEXT CHECK(price_type IN ('offer','index','transaction')),
  data_as_of INTEGER,
  source TEXT,
  created_at INTEGER
);
CREATE TABLE IF NOT EXISTS competitor_intelligence_registry (
  id TEXT PRIMARY KEY,
  country TEXT,
  site TEXT,
  product TEXT,
  thickness TEXT,
  coating TEXT,
  price REAL,
  vat_included INTEGER CHECK(vat_included IN (0,1)),
  freight TEXT,
  warranty TEXT,
  date INTEGER,
  source TEXT,
  verified INTEGER CHECK(verified IN (0,1)),
  created_at INTEGER,
  updated_at INTEGER
);
"""

# Columns added to pre-existing tables after their initial release. Each entry
# is (table, column, ddl_type_and_default) -- applied with ALTER TABLE ADD
# COLUMN, which SQLite supports but only unconditionally (no IF NOT EXISTS),
# so _migrate_columns() checks pragma table_info first to stay idempotent.
# CHECK constraints can't be added via ALTER TABLE, so confidence_level and
# later_verdict are validated in Python (see CONFIDENCE_LEVELS / LATER_VERDICTS)
# instead of at the schema level.
COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("known_facts_registry", "published_at", "INTEGER"),
    ("known_facts_registry", "data_as_of", "INTEGER"),
    ("known_facts_registry", "verified_at", "INTEGER"),
    ("known_facts_registry", "confidence_level", "TEXT"),
    ("known_facts_registry", "validity", "TEXT"),
    ("known_facts_registry", "maslen_area", "TEXT"),
    ("decision_log", "headline_fact", "TEXT"),
    ("decision_log", "conclusion", "TEXT"),
    ("decision_log", "confidence_level", "TEXT"),
    ("decision_log", "later_verdict", "TEXT"),
    ("decision_log", "rule_to_amend", "TEXT"),
]

# English slugs everywhere in the DB (the brief prompt renders these as
# magas/kozepes/alacsony/nem_ellenorzott to the operator).
CONFIDENCE_LEVELS = ("high", "medium", "low", "unverified")
LATER_VERDICTS = ("correct", "incorrect", "unclear")
UNVERIFIED_CLAIM_TYPES = (
    "marketing_price", "rumor", "analyst_expectation",
    "single_source", "unofficial", "social_media",
)
PRICE_TYPES = ("offer", "index", "transaction")
DELIVERY_BASES = ("exworks", "delivered")


def _migrate_columns(con: sqlite3.Connection) -> None:
    for table, column, ddl_type in COLUMN_MIGRATIONS:
        existing = {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def _conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    _migrate_columns(con)
    return con


def init_db() -> None:
    """Create the database and all tables (idempotent)."""
    with _conn():
        pass


# Attached to every row the brief reads, so the "undated rows are not number
# sources" rule travels WITH the data instead of living only in a prompt file.
# That distinction is the whole lesson of 2026-07-27: filling in data_as_of was
# also "just a prompt rule", and it stayed empty in 172 rows out of 172. A rule
# that exists only in a prompt lasts exactly as long as someone reads it.
NUMBER_CITATION_BLOCKED = (
    "NINCS data_as_of -- ez a tetel HIR-FORRAS, NEM SZAM-FORRAS. "
    "Temakent hivatkozhato, de szamot (arat, arfolyamot, szazalekot) NEM szabad "
    "belole idezni dontesi jelkent. Ha kell a szam, szerezz ra elsodleges forrast "
    "friss --data-date ertekkel. Visszamenoleg tippelt datummal feltolteni TILOS."
)


def _mark_number_citability(row: dict) -> dict:
    """Flag a registry row that must not be quoted for its numbers.

    Grandfathering for the rows written before data_as_of was enforced: they
    keep their place in the brief as topics, they just stop being evidence for
    a figure. Backfilling a guessed date would be the fabrication the whole
    fix exists to remove, so the row is marked, never invented into shape.
    """
    row["citable_as_number"] = row.get("data_as_of") is not None
    if not row["citable_as_number"]:
        row["citation_limit"] = NUMBER_CITATION_BLOCKED
    return row


def get_active_registry(days: int = 14) -> list[dict]:
    """Return known_facts_registry rows updated within `days` days, excluding closed.

    Each row carries a `citable_as_number` flag (see _mark_number_citability):
    False means the row has no data_as_of and may appear as a topic but not as
    the source of a figure. The quality gate enforces the same rule on the way
    out -- a signal carrying a number without a date is DEGRADED there -- so a
    grandfathered row cannot reach the brief as a fact through either path.
    """
    cutoff = int(time.time()) - days * 86400
    with _conn() as con:
        rows = con.execute(
            """
            SELECT * FROM known_facts_registry
            WHERE status != 'closed'
              AND updated_at >= ?
            ORDER BY priority_score DESC, updated_at DESC
            """,
            (cutoff,),
        ).fetchall()
    return [_mark_number_citability(dict(r)) for r in rows]


def get_watchlist() -> list[dict]:
    """Return all watchlist entries ordered by creation date desc."""
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM watchlist ORDER BY created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_active_focus() -> list[dict]:
    """Return active_focus rows with status='active' and not yet expired."""
    now = int(time.time())
    with _conn() as con:
        rows = con.execute(
            """
            SELECT * FROM active_focus
            WHERE status = 'active'
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY started_at DESC
            """,
            (now,),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_registry_fact(
    id: str,
    title: str,
    domain: str,
    source: str,
    source_tier: int,
    content: str,
    status: str | None = None,
    priority_score: float | None = None,
    published_at: int | None = None,
    data_as_of: int | None = None,
    verified_at: int | None = None,
    confidence_level: str | None = None,
    validity: str | None = None,
    maslen_area: str | None = None,
) -> str:
    """Insert or update a fact in known_facts_registry. Returns the id.

    Every optional argument means "leave whatever is already there" when None,
    NOT "reset to the default". This matters because re-collection is normally
    NARROWER than the first sighting: a later pass may know only the headline
    and the source, and it must not silently wipe the enrichment a previous
    pass (or a human) put on the row.

    The UPDATE branch therefore sets only the columns actually supplied. An
    earlier version overwrote all of them unconditionally, so any narrower
    re-collection reset status to 'new' -- reopening closed facts -- flattened
    a tuned priority_score back to 0.5, and blanked published_at/data_as_of/
    verified_at/confidence_level. A COALESCE cannot fix status/priority_score:
    'new' and 0.5 are legitimate values, indistinguishable from "unspecified"
    once they reach SQL. The distinction has to survive in Python, hence None.

    On INSERT the documented defaults still apply (status 'new', priority 0.5,
    empty validity/maslen_area).

    published_at/data_as_of/verified_at are unix timestamps (None if unknown --
    e.g. a source with no clear publication date). confidence_level, if given,
    must be one of CONFIDENCE_LEVELS (high/medium/low/unverified).
    """
    if confidence_level is not None and confidence_level not in CONFIDENCE_LEVELS:
        raise ValueError(f"confidence_level must be one of {CONFIDENCE_LEVELS}, got {confidence_level!r}")
    now = int(time.time())
    fact_hash = hashlib.sha256(content.encode()).hexdigest()[:32]
    with _conn() as con:
        existing = con.execute(
            "SELECT id FROM known_facts_registry WHERE id = ?", (id,)
        ).fetchone()
        if existing:
            # Required arguments are always written; optional ones only when the
            # caller actually supplied them.
            sets = ["title=?", "domain=?", "source=?", "source_tier=?",
                    "content=?", "fact_hash=?", "updated_at=?"]
            params: list[Any] = [title, domain, source, source_tier,
                                 content, fact_hash, now]
            optional = (
                ("status", status),
                ("priority_score", priority_score),
                ("published_at", published_at),
                ("data_as_of", data_as_of),
                ("verified_at", verified_at),
                ("confidence_level", confidence_level),
                ("validity", validity),
                ("maslen_area", maslen_area),
            )
            for column, value in optional:
                if value is not None:
                    sets.append(f"{column}=?")
                    params.append(value)
            params.append(id)
            con.execute(
                f"UPDATE known_facts_registry SET {', '.join(sets)} WHERE id=?",
                params,
            )
        else:
            status = "new" if status is None else status
            priority_score = 0.5 if priority_score is None else priority_score
            validity = "" if validity is None else validity
            maslen_area = "" if maslen_area is None else maslen_area
            con.execute(
                """
                INSERT INTO known_facts_registry
                  (id, title, domain, source, source_tier, status,
                   priority_score, content, fact_hash, created_at, updated_at, expires_at,
                   published_at, data_as_of, verified_at, confidence_level, validity, maslen_area)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (id, title, domain, source, source_tier, status,
                 priority_score, content, fact_hash, now, now,
                 published_at, data_as_of, verified_at, confidence_level,
                 validity, maslen_area),
            )
    return id


def add_watchlist(
    title: str,
    domain: str,
    direction: str,
    notes: str = "",
) -> str:
    """Add a new entry to the watchlist. Returns the generated id."""
    now = int(time.time())
    wid = str(uuid.uuid4())
    with _conn() as con:
        con.execute(
            """
            INSERT INTO watchlist (id, title, domain, direction, days_tracked, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (wid, title, domain, direction, notes, now, now),
        )
    return wid


def add_focus(
    topic: str,
    mode: str = "transient",
    days: int | None = None,
    notes: str = "",
) -> str:
    """Add an active_focus topic; expires after `days` days if given. Returns the id."""
    now = int(time.time())
    fid = str(uuid.uuid4())
    expires_at = now + days * 86400 if days else None
    with _conn() as con:
        con.execute(
            """
            INSERT INTO active_focus (id, topic, mode, started_at, expires_at, status, notes)
            VALUES (?, ?, ?, ?, ?, 'active', ?)
            """,
            (fid, topic, mode, now, expires_at, notes),
        )
    return fid


def log_decision(
    recommendation: str,
    reasoning: str,
    assumption: str,
    evidence: str,
    what_would_falsify: str,
    owner_reaction: str = "",
    outcome: str = "",
    headline_fact: str = "",
    conclusion: str = "",
    confidence_level: str | None = None,
    later_verdict: str | None = None,
    rule_to_amend: str = "",
) -> str:
    """Append a record to decision_log. Returns the generated id.

    later_verdict is normally set later, once the outcome is known -- pass
    None (the default) when logging the original decision.
    """
    if confidence_level is not None and confidence_level not in CONFIDENCE_LEVELS:
        raise ValueError(f"confidence_level must be one of {CONFIDENCE_LEVELS}, got {confidence_level!r}")
    if later_verdict is not None and later_verdict not in LATER_VERDICTS:
        raise ValueError(f"later_verdict must be one of {LATER_VERDICTS}, got {later_verdict!r}")
    now = int(time.time())
    did = str(uuid.uuid4())
    with _conn() as con:
        con.execute(
            """
            INSERT INTO decision_log
              (id, date, recommendation, reasoning, assumption, evidence,
               what_would_falsify, owner_reaction, outcome, created_at,
               headline_fact, conclusion, confidence_level, later_verdict, rule_to_amend)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (did, now, recommendation, reasoning, assumption, evidence,
             what_would_falsify, owner_reaction, outcome, now,
             headline_fact, conclusion, confidence_level, later_verdict, rule_to_amend),
        )
    return did


def set_decision_verdict(decision_id: str, later_verdict: str, rule_to_amend: str = "") -> bool:
    """Retrospectively stamp a decision_log row once its outcome is known.

    Returns False if no row with that id exists.
    """
    if later_verdict not in LATER_VERDICTS:
        raise ValueError(f"later_verdict must be one of {LATER_VERDICTS}, got {later_verdict!r}")
    with _conn() as con:
        cur = con.execute(
            "UPDATE decision_log SET later_verdict=?, rule_to_amend=? WHERE id=?",
            (later_verdict, rule_to_amend, decision_id),
        )
        return cur.rowcount > 0


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()[:8]


def _deterministic_id(prefix: str, content: str, date_str: str | None = None) -> str:
    day = date_str or time.strftime("%Y%m%d")
    return f"{prefix}-{day}-{_content_hash(content)}"


def make_fact_id(domain: str, content: str, date_str: str | None = None) -> str:
    """Deterministic fact id: <domain>-<YYYYMMDD>-<sha256(content)[:8]>.

    The same finding collected twice on the same day maps to the same id, so
    the collector's repeated hourly runs hit the UPDATE path of
    upsert_registry_fact instead of piling up duplicates.
    """
    return _deterministic_id(domain, content, date_str)


def make_claim_id(domain: str, content: str, date_str: str | None = None) -> str:
    """Deterministic id for unverified_claims_registry, same scheme as make_fact_id."""
    return _deterministic_id(domain, content, date_str)


def make_price_id(commodity: str, content: str, date_str: str | None = None) -> str:
    """Deterministic id for price_benchmark_registry, same scheme as make_fact_id."""
    return _deterministic_id(commodity, content, date_str)


def make_competitor_id(country: str, content: str, date_str: str | None = None) -> str:
    """Deterministic id for competitor_intelligence_registry, same scheme as make_fact_id."""
    return _deterministic_id(country, content, date_str)


def upsert_unverified_claim(
    id: str,
    title: str,
    domain: str,
    claim_type: str,
    source: str,
    content: str,
    published_at: int | None = None,
    maslen_area: str = "",
) -> str:
    """Insert or update a row in unverified_claims_registry. Returns the id."""
    if claim_type not in UNVERIFIED_CLAIM_TYPES:
        raise ValueError(f"claim_type must be one of {UNVERIFIED_CLAIM_TYPES}, got {claim_type!r}")
    now = int(time.time())
    with _conn() as con:
        existing = con.execute(
            "SELECT id FROM unverified_claims_registry WHERE id = ?", (id,)
        ).fetchone()
        if existing:
            con.execute(
                """
                UPDATE unverified_claims_registry
                SET title=?, domain=?, claim_type=?, source=?, published_at=?,
                    content=?, maslen_area=?, updated_at=?
                WHERE id=?
                """,
                (title, domain, claim_type, source, published_at, content, maslen_area, now, id),
            )
        else:
            con.execute(
                """
                INSERT INTO unverified_claims_registry
                  (id, title, domain, claim_type, source, published_at, content,
                   maslen_area, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (id, title, domain, claim_type, source, published_at, content, maslen_area, now, now),
            )
    return id


def get_unverified_claims(days: int = 14) -> list[dict]:
    """Return unverified_claims_registry rows updated within `days` days."""
    cutoff = int(time.time()) - days * 86400
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM unverified_claims_registry WHERE updated_at >= ? ORDER BY updated_at DESC",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_price_benchmark(
    id: str,
    commodity: str,
    value: float,
    unit: str,
    currency: str,
    price_type: str,
    data_as_of: int,
    source: str,
    region: str = "",
    incoterm: str = "",
    delivery_basis: str | None = None,
) -> str:
    """Insert or update a row in price_benchmark_registry. Returns the id.

    No UPDATE path collapses same-day repeats onto the newest sample the way
    upsert_registry_fact's content-hash does -- price benchmarks are expected
    to change value on every sighting, so an explicit id (see make_price_id)
    keyed by commodity+day+content is what causes intentional same-day
    re-collection to overwrite rather than pile up duplicate rows.
    """
    if price_type not in PRICE_TYPES:
        raise ValueError(f"price_type must be one of {PRICE_TYPES}, got {price_type!r}")
    if delivery_basis is not None and delivery_basis not in DELIVERY_BASES:
        raise ValueError(f"delivery_basis must be one of {DELIVERY_BASES}, got {delivery_basis!r}")
    now = int(time.time())
    with _conn() as con:
        existing = con.execute(
            "SELECT id FROM price_benchmark_registry WHERE id = ?", (id,)
        ).fetchone()
        if existing:
            con.execute(
                """
                UPDATE price_benchmark_registry
                SET commodity=?, value=?, unit=?, currency=?, region=?, incoterm=?,
                    delivery_basis=?, price_type=?, data_as_of=?, source=?
                WHERE id=?
                """,
                (commodity, value, unit, currency, region, incoterm,
                 delivery_basis, price_type, data_as_of, source, id),
            )
        else:
            con.execute(
                """
                INSERT INTO price_benchmark_registry
                  (id, commodity, value, unit, currency, region, incoterm,
                   delivery_basis, price_type, data_as_of, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (id, commodity, value, unit, currency, region, incoterm,
                 delivery_basis, price_type, data_as_of, source, now),
            )
    return id


def get_price_benchmarks(days: int = 14) -> list[dict]:
    """Return price_benchmark_registry rows with data_as_of within `days` days."""
    cutoff = int(time.time()) - days * 86400
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM price_benchmark_registry WHERE data_as_of >= ? ORDER BY data_as_of DESC",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_competitor_intel(
    id: str,
    country: str,
    product: str,
    price: float,
    date: int,
    source: str,
    site: str = "",
    thickness: str = "",
    coating: str = "",
    vat_included: bool | None = None,
    freight: str = "",
    warranty: str = "",
    verified: bool = False,
) -> str:
    """Insert or update a row in competitor_intelligence_registry. Returns the id."""
    now = int(time.time())
    vat_val = None if vat_included is None else (1 if vat_included else 0)
    with _conn() as con:
        existing = con.execute(
            "SELECT id FROM competitor_intelligence_registry WHERE id = ?", (id,)
        ).fetchone()
        if existing:
            con.execute(
                """
                UPDATE competitor_intelligence_registry
                SET country=?, site=?, product=?, thickness=?, coating=?, price=?,
                    vat_included=?, freight=?, warranty=?, date=?, source=?,
                    verified=?, updated_at=?
                WHERE id=?
                """,
                (country, site, product, thickness, coating, price,
                 vat_val, freight, warranty, date, source, int(verified), now, id),
            )
        else:
            con.execute(
                """
                INSERT INTO competitor_intelligence_registry
                  (id, country, site, product, thickness, coating, price,
                   vat_included, freight, warranty, date, source, verified,
                   created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (id, country, site, product, thickness, coating, price,
                 vat_val, freight, warranty, date, source, int(verified), now, now),
            )
    return id


def get_competitor_intelligence(days: int = 90) -> list[dict]:
    """Return competitor_intelligence_registry rows updated within `days` days.

    Wider default window than the fact registry: competitor pricing/spec data
    moves slower than news, so a 14-day cutoff would drop still-relevant rows.
    """
    cutoff = int(time.time()) - days * 86400
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM competitor_intelligence_registry WHERE updated_at >= ? ORDER BY updated_at DESC",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def dump_active(days: int = 14) -> dict:
    """Everything the daily brief reads, as one JSON-serializable dict.

    price_benchmark and competitor_intelligence are surfaced as their own
    top-level keys (not folded into "registry") so the brief template can
    address them separately -- their fields and refresh cadence differ from
    known_facts_registry. unverified_claims is included too, distinctly
    labeled, so the brief can mention it without treating it as a fact.
    """
    registry = get_active_registry(days)
    not_citable = [r["id"] for r in registry if not r["citable_as_number"]]
    return {
        "registry": registry,
        # Surfaced as a top-level count as well as a per-row flag: a rule
        # hidden in row N+37 of a long list is a rule that gets skimmed past.
        "registry_number_citation_blocked": {
            "count": len(not_citable),
            "of_total": len(registry),
            "ids": not_citable,
            "rule": NUMBER_CITATION_BLOCKED,
        },
        "watchlist": get_watchlist(),
        "active_focus": get_active_focus(),
        "price_benchmark": get_price_benchmarks(days),
        "competitor_intelligence": get_competitor_intelligence(),
        "unverified_claims": get_unverified_claims(days),
    }


def _parse_date(date_str: str | None) -> int | None:
    """Parse a CLI '--foo-date YYYY-MM-DD' value into a unix timestamp (UTC midnight).

    None/empty in -> None out, so an omitted date flag stores NULL instead of
    a false "now" timestamp.
    """
    if not date_str:
        return None
    return int(time.mktime(time.strptime(date_str, "%Y-%m-%d")))


def _cli() -> int:
    """argparse CLI so agent prompts can write the registry without inline Python."""
    import argparse
    import json
    import sys

    # The daily-brief task calls `intel_db.py --dump`; accept the flag form as
    # an alias for the subcommand so that contract keeps working.
    argv = sys.argv[1:]
    if argv and argv[0] == "--dump":
        argv = ["dump"] + argv[1:]

    parser = argparse.ArgumentParser(description="Proactive Intelligence registry CLI")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("init", help="Create the database and schema (idempotent)")

    p_fact = sub.add_parser("add-fact", help="Upsert a fact into known_facts_registry")
    p_fact.add_argument("--id", help="Fact id; omitted -> deterministic <domain>-<YYYYMMDD>-<hash8>")
    p_fact.add_argument("--title", required=True)
    p_fact.add_argument("--domain", required=True, help="free-form topic slug, e.g. market / finance / legal")
    p_fact.add_argument("--source", required=True, help="URL or source name")
    p_fact.add_argument("--tier", required=True, type=int, choices=(1, 2, 3), help="source tier (1=primary)")
    p_fact.add_argument("--content", required=True)
    # No argparse defaults on the optional enrichment fields: a default here
    # would be indistinguishable from an explicit value by the time it reaches
    # upsert_registry_fact, which would re-introduce the destructive overwrite
    # the partial UPDATE exists to prevent. Omitted flag -> None -> leave the
    # stored value alone. A brand new fact still gets 'new' / 0.5 on INSERT.
    p_fact.add_argument("--status", choices=("new", "evolving", "stable", "closed"),
                        help="omit to keep the current status (new facts default to 'new')")
    p_fact.add_argument("--priority", type=float,
                        help="priority_score 0..1; omit to keep the current score (new facts default to 0.5)")
    p_fact.add_argument("--published-date", help="YYYY-MM-DD, the source's own publication date")
    p_fact.add_argument("--data-date", help="YYYY-MM-DD, the date the underlying data itself refers to (FX/price snapshots)")
    p_fact.add_argument("--verified-date", help="YYYY-MM-DD, when a second source confirmed this")
    p_fact.add_argument("--confidence", choices=CONFIDENCE_LEVELS, help="magas=high / kozepes=medium / alacsony=low / nem_ellenorzott=unverified")
    p_fact.add_argument("--validity", help="free text: under what condition this fact remains true; omit to keep the current text")
    p_fact.add_argument("--maslen-area", help="MASLEN business area this touches, e.g. 'HDG pricing'; omit to keep the current value")

    p_claim = sub.add_parser("add-claim", help="Upsert a claim into unverified_claims_registry (below the known-facts bar)")
    p_claim.add_argument("--id", help="omitted -> deterministic <domain>-<YYYYMMDD>-<hash8>")
    p_claim.add_argument("--title", required=True)
    p_claim.add_argument("--domain", required=True)
    p_claim.add_argument("--claim-type", required=True, choices=UNVERIFIED_CLAIM_TYPES)
    p_claim.add_argument("--source", required=True)
    p_claim.add_argument("--content", required=True)
    p_claim.add_argument("--published-date", help="YYYY-MM-DD")
    p_claim.add_argument("--maslen-area", default="")

    p_price = sub.add_parser("add-price", help="Upsert a row into price_benchmark_registry")
    p_price.add_argument("--id", help="omitted -> deterministic <commodity>-<YYYYMMDD>-<hash8>")
    p_price.add_argument("--commodity", required=True, help="e.g. HRC / CRC / HDG / PPGI / Brent / TTF / electricity / diesel / EURHUF / EURRON")
    p_price.add_argument("--value", required=True, type=float)
    p_price.add_argument("--unit", required=True, help="e.g. EUR/t, HUF, ...")
    p_price.add_argument("--currency", required=True)
    p_price.add_argument("--price-type", required=True, choices=PRICE_TYPES, help="ajanlati=offer / index=index / tranzakcios=transaction")
    p_price.add_argument("--data-date", required=True, help="YYYY-MM-DD, the date this price/rate refers to")
    p_price.add_argument("--source", required=True)
    p_price.add_argument("--region", default="")
    p_price.add_argument("--incoterm", default="")
    p_price.add_argument("--delivery-basis", choices=DELIVERY_BASES, default=None)

    p_comp = sub.add_parser("add-competitor", help="Upsert a row into competitor_intelligence_registry")
    p_comp.add_argument("--id", help="omitted -> deterministic <country>-<YYYYMMDD>-<hash8>")
    p_comp.add_argument("--country", required=True)
    p_comp.add_argument("--product", required=True)
    p_comp.add_argument("--price", required=True, type=float)
    p_comp.add_argument("--date", required=True, help="YYYY-MM-DD")
    p_comp.add_argument("--source", required=True)
    p_comp.add_argument("--site", default="")
    p_comp.add_argument("--thickness", default="")
    p_comp.add_argument("--coating", default="")
    p_comp.add_argument("--vat-included", choices=("yes", "no"), default=None)
    p_comp.add_argument("--freight", default="")
    p_comp.add_argument("--warranty", default="")
    p_comp.add_argument("--verified", action="store_true")

    p_watch = sub.add_parser("add-watch", help="Add a watchlist entry")
    p_watch.add_argument("--title", required=True)
    p_watch.add_argument("--domain", required=True)
    p_watch.add_argument("--direction", required=True, help="what movement/direction is being tracked")
    p_watch.add_argument("--notes", default="")

    p_focus = sub.add_parser("add-focus", help="Add an active_focus topic")
    p_focus.add_argument("--topic", required=True)
    p_focus.add_argument("--mode", default="transient", choices=("deep", "transient"))
    p_focus.add_argument("--days", type=int, help="expire after N days (omit = no expiry)")
    p_focus.add_argument("--notes", default="")

    p_dec = sub.add_parser("log-decision", help="Append a decision_log record")
    p_dec.add_argument("--recommendation", required=True)
    p_dec.add_argument("--reasoning", required=True)
    p_dec.add_argument("--assumption", default="")
    p_dec.add_argument("--evidence", default="")
    p_dec.add_argument("--what-would-falsify", default="")
    p_dec.add_argument("--owner-reaction", default="")
    p_dec.add_argument("--outcome", default="")
    p_dec.add_argument("--headline-fact", default="", help="the news item that triggered this decision")
    p_dec.add_argument("--conclusion", default="", help="distinct from --reasoning: for later retrospective review")
    p_dec.add_argument("--confidence", choices=CONFIDENCE_LEVELS, default=None)

    p_verdict = sub.add_parser("set-verdict", help="Stamp a past decision_log row with its later-known outcome")
    p_verdict.add_argument("--id", required=True, help="decision_log id (printed by log-decision)")
    p_verdict.add_argument("--verdict", required=True, choices=LATER_VERDICTS)
    p_verdict.add_argument("--rule-to-amend", default="")

    p_dump = sub.add_parser("dump", help="Print registry + watchlist + active_focus + price_benchmark + competitor_intelligence + unverified_claims as JSON")
    p_dump.add_argument("--days", default=14, type=int)

    args = parser.parse_args(argv)

    if args.cmd == "init":
        init_db()
        print(f"OK: schema ready at {DB_PATH}")
        return 0

    if args.cmd == "add-fact":
        fact_id = args.id or make_fact_id(args.domain, args.content)
        try:
            upsert_registry_fact(
                id=fact_id, title=args.title, domain=args.domain, source=args.source,
                source_tier=args.tier, content=args.content, status=args.status,
                # Clamp only a supplied score; None has to stay None so the
                # upsert can tell "not specified" from "specified as 0.5".
                priority_score=None if args.priority is None else max(0.0, min(1.0, args.priority)),
                published_at=_parse_date(args.published_date),
                data_as_of=_parse_date(args.data_date),
                verified_at=_parse_date(args.verified_date),
                confidence_level=args.confidence,
                validity=args.validity,
                maslen_area=args.maslen_area,
            )
        except sqlite3.IntegrityError:
            # fact_hash is UNIQUE: same content under a DIFFERENT id means the
            # fact is already known -- a repeat sighting, not an error.
            print(f"DUPLICATE content already in registry (id={fact_id} skipped)")
            return 0
        print(fact_id)
        return 0

    if args.cmd == "add-claim":
        claim_id = args.id or make_claim_id(args.domain, args.content)
        upsert_unverified_claim(
            id=claim_id, title=args.title, domain=args.domain, claim_type=args.claim_type,
            source=args.source, content=args.content,
            published_at=_parse_date(args.published_date), maslen_area=args.maslen_area,
        )
        print(claim_id)
        return 0

    if args.cmd == "add-price":
        content_for_id = f"{args.commodity}|{args.value}|{args.data_date}|{args.source}"
        price_id = args.id or make_price_id(args.commodity, content_for_id)
        upsert_price_benchmark(
            id=price_id, commodity=args.commodity, value=args.value, unit=args.unit,
            currency=args.currency, price_type=args.price_type,
            data_as_of=_parse_date(args.data_date), source=args.source,
            region=args.region, incoterm=args.incoterm, delivery_basis=args.delivery_basis,
        )
        print(price_id)
        return 0

    if args.cmd == "add-competitor":
        content_for_id = f"{args.country}|{args.product}|{args.price}|{args.date}|{args.source}"
        comp_id = args.id or make_competitor_id(args.country, content_for_id)
        upsert_competitor_intel(
            id=comp_id, country=args.country, product=args.product, price=args.price,
            date=_parse_date(args.date), source=args.source, site=args.site,
            thickness=args.thickness, coating=args.coating,
            vat_included=(None if args.vat_included is None else args.vat_included == "yes"),
            freight=args.freight, warranty=args.warranty, verified=args.verified,
        )
        print(comp_id)
        return 0

    if args.cmd == "add-watch":
        print(add_watchlist(args.title, args.domain, args.direction, args.notes))
        return 0

    if args.cmd == "add-focus":
        print(add_focus(args.topic, args.mode, args.days, args.notes))
        return 0

    if args.cmd == "log-decision":
        print(log_decision(
            args.recommendation, args.reasoning, args.assumption, args.evidence,
            args.what_would_falsify, args.owner_reaction, args.outcome,
            headline_fact=args.headline_fact, conclusion=args.conclusion,
            confidence_level=args.confidence,
        ))
        return 0

    if args.cmd == "set-verdict":
        ok = set_decision_verdict(args.id, args.verdict, args.rule_to_amend)
        print("OK" if ok else f"NOT FOUND: {args.id}")
        return 0 if ok else 1

    if args.cmd == "dump":
        print(json.dumps(dump_active(args.days), ensure_ascii=False, indent=2))
        return 0

    # No subcommand: health counters (also creates the schema on first run).
    print(f"DB: {DB_PATH}")
    active = get_active_registry()
    blocked = sum(1 for r in active if not r["citable_as_number"])
    print(f"Active registry (14d): {len(active)} rows"
          f" ({blocked} without data_as_of -- topic only, not quotable as a figure)")
    print(f"Watchlist: {len(get_watchlist())} rows")
    print(f"Active focus: {len(get_active_focus())} rows")
    print(f"Unverified claims (14d): {len(get_unverified_claims())} rows")
    print(f"Price benchmarks (14d): {len(get_price_benchmarks())} rows")
    print(f"Competitor intelligence (90d): {len(get_competitor_intelligence())} rows")
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
