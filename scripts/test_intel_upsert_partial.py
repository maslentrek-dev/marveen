"""Regression tests for upsert_registry_fact's UPDATE branch (kanban 78262376).

The registry is written by repeated collection passes, and a later pass is
normally NARROWER than the first: it may know only the headline and the source.
The UPDATE branch used to write every column unconditionally, so a narrow
re-collection silently reset the row -- closed facts reopened as 'new', tuned
priority scores flattened to 0.5, and the date fields the freshness gate relies
on were blanked.

Measured on the live registry before the fix (2026-07-27): 172 rows, of which 8
carried a non-'new' status (3 of them 'closed') and 147 a priority_score tuned
away from 0.5. Those are the values these tests protect.

The tests drive the CLI as well as the function, because the collector calls the
CLI -- and argparse defaults used to re-introduce the overwrite even after the
function itself was fixed.

Run: pytest scripts/test_intel_upsert_partial.py  (or run this file directly --
the __main__ block at the bottom re-enters through pytest, so a direct call
cannot silently collect zero tests and exit 0).
"""

import importlib
import sqlite3
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


def run_cli(module, *args):
    """Drive _cli(), which reads sys.argv directly (intel_db.py:707).

    Patched here rather than adding an argv parameter to the production entry
    point -- the diff should carry the fix, not testability scaffolding.
    """
    with mock.patch.object(sys, "argv", ["intel_db.py", *args]):
        return module._cli()


@pytest.fixture()
def intel_db(tmp_path, monkeypatch):
    """A fresh registry per test, isolated from the real store/intel.db.

    The variable is INTEL_DB (intel_db.py:71). Getting this name wrong does not
    fail -- it silently points every test at the production registry and seeds
    it with fixture facts, so assert the isolation rather than trusting it.
    """
    db_path = tmp_path / "intel.db"
    monkeypatch.setenv("INTEL_DB", str(db_path))
    import intel_db as module
    importlib.reload(module)
    assert module.DB_PATH == db_path, "fixture is not isolated from the live registry"
    module.init_db()
    return module


def _row(module, fact_id):
    with sqlite3.connect(module.DB_PATH) as con:
        con.row_factory = sqlite3.Row
        return dict(con.execute(
            "SELECT * FROM known_facts_registry WHERE id = ?", (fact_id,)
        ).fetchone())


def _seed_enriched(module, fact_id="fact-1"):
    """A fact as it looks after enrichment: closed, tuned, fully dated."""
    module.upsert_registry_fact(
        id=fact_id, title="EUR/HUF close", domain="finance",
        source="https://mnb.hu", source_tier=1, content="EUR/HUF 395.2",
        status="closed", priority_score=0.9,
        published_at=1_700_000_000, data_as_of=1_700_000_000,
        verified_at=1_700_000_500, confidence_level="high",
        validity="until the next MNB fixing", maslen_area="FX exposure",
    )
    return fact_id


class TestNarrowRecollectionPreservesEnrichment:
    def test_status_survives(self, intel_db):
        fact_id = _seed_enriched(intel_db)
        intel_db.upsert_registry_fact(
            id=fact_id, title="EUR/HUF close", domain="finance",
            source="https://mnb.hu", source_tier=1, content="EUR/HUF 396.0",
        )
        # A closed fact must not reopen just because a later pass said less.
        assert _row(intel_db, fact_id)["status"] == "closed"

    def test_priority_score_survives(self, intel_db):
        fact_id = _seed_enriched(intel_db)
        intel_db.upsert_registry_fact(
            id=fact_id, title="EUR/HUF close", domain="finance",
            source="https://mnb.hu", source_tier=1, content="EUR/HUF 396.0",
        )
        assert _row(intel_db, fact_id)["priority_score"] == 0.9

    def test_date_and_confidence_fields_survive(self, intel_db):
        fact_id = _seed_enriched(intel_db)
        intel_db.upsert_registry_fact(
            id=fact_id, title="EUR/HUF close", domain="finance",
            source="https://mnb.hu", source_tier=1, content="EUR/HUF 396.0",
        )
        row = _row(intel_db, fact_id)
        assert row["published_at"] == 1_700_000_000
        assert row["data_as_of"] == 1_700_000_000
        assert row["verified_at"] == 1_700_000_500
        assert row["confidence_level"] == "high"

    def test_free_text_fields_survive(self, intel_db):
        fact_id = _seed_enriched(intel_db)
        intel_db.upsert_registry_fact(
            id=fact_id, title="EUR/HUF close", domain="finance",
            source="https://mnb.hu", source_tier=1, content="EUR/HUF 396.0",
        )
        row = _row(intel_db, fact_id)
        assert row["validity"] == "until the next MNB fixing"
        assert row["maslen_area"] == "FX exposure"

    def test_supplied_content_still_updates(self, intel_db):
        """Preserving the unsaid must not freeze what WAS said."""
        fact_id = _seed_enriched(intel_db)
        intel_db.upsert_registry_fact(
            id=fact_id, title="EUR/HUF close, revised", domain="finance",
            source="https://mnb.hu", source_tier=1, content="EUR/HUF 396.0",
        )
        row = _row(intel_db, fact_id)
        assert row["content"] == "EUR/HUF 396.0"
        assert row["title"] == "EUR/HUF close, revised"

    def test_explicit_values_still_overwrite(self, intel_db):
        fact_id = _seed_enriched(intel_db)
        intel_db.upsert_registry_fact(
            id=fact_id, title="EUR/HUF close", domain="finance",
            source="https://mnb.hu", source_tier=1, content="EUR/HUF 396.0",
            status="evolving", priority_score=0.4, data_as_of=1_800_000_000,
        )
        row = _row(intel_db, fact_id)
        assert row["status"] == "evolving"
        assert row["priority_score"] == 0.4
        assert row["data_as_of"] == 1_800_000_000


class TestInsertDefaultsUnchanged:
    def test_new_fact_gets_documented_defaults(self, intel_db):
        intel_db.upsert_registry_fact(
            id="fact-new", title="t", domain="market",
            source="https://example.test", source_tier=2, content="something",
        )
        row = _row(intel_db, "fact-new")
        assert row["status"] == "new"
        assert row["priority_score"] == 0.5
        assert row["validity"] == ""
        assert row["maslen_area"] == ""


class TestCliDoesNotReintroduceTheOverwrite:
    """The collector calls the CLI, so argparse defaults are part of the bug."""

    def test_narrow_cli_recollection_preserves_enrichment(self, intel_db):
        fact_id = _seed_enriched(intel_db)
        rc = run_cli(
            intel_db,
            "add-fact", "--id", fact_id, "--title", "EUR/HUF close",
            "--domain", "finance", "--source", "https://mnb.hu",
            "--tier", "1", "--content", "EUR/HUF 396.0",
        )
        assert rc == 0
        row = _row(intel_db, fact_id)
        assert row["status"] == "closed"
        assert row["priority_score"] == 0.9
        assert row["data_as_of"] == 1_700_000_000
        assert row["validity"] == "until the next MNB fixing"

    def test_cli_still_applies_explicit_flags(self, intel_db):
        fact_id = _seed_enriched(intel_db)
        rc = run_cli(
            intel_db,
            "add-fact", "--id", fact_id, "--title", "EUR/HUF close",
            "--domain", "finance", "--source", "https://mnb.hu",
            "--tier", "1", "--content", "EUR/HUF 396.0",
            "--status", "evolving", "--priority", "0.75",
        )
        assert rc == 0
        row = _row(intel_db, fact_id)
        assert row["status"] == "evolving"
        assert row["priority_score"] == 0.75

    def test_cli_clamps_a_supplied_score(self, intel_db):
        run_cli(
            intel_db,
            "add-fact", "--id", "fact-clamp", "--title", "t",
            "--domain", "market", "--source", "https://example.test",
            "--tier", "2", "--content", "c", "--priority", "5",
        )
        assert _row(intel_db, "fact-clamp")["priority_score"] == 1.0


if __name__ == "__main__":
    # Without this, `python3 scripts/test_intel_upsert_partial.py` collects
    # nothing, prints nothing and exits 0 -- silence that reads as success.
    raise SystemExit(pytest.main([__file__, "-q"]))
