"""Tests for the quality gate's run log (kanban 78262376, Picard 2026-07-27).

The log exists to answer coverage questions with evidence instead of guesses --
the first one being "how many signals would fail if figures_have_sources became
a critical check?", which on 2026-07-27 was unanswerable because the gate's
inputs were built in a prompt, piped in, and lost.

Three properties are non-negotiable, and each has a test here:
  1. writing the log can NEVER fail the run (the daily brief sends nothing at
     all when the gate errors, so a logging failure would cause silence);
  2. the log records SHAPE, never signal content;
  3. every entry is linkable back to a brief (run timestamp + signal id).

Run: pytest scripts/test_intel_gate_log.py  (or run this file directly -- the
__main__ block at the bottom re-enters through pytest, so a direct call cannot
silently collect zero tests and exit 0).
"""

import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture()
def gate(tmp_path, monkeypatch):
    """The gate module with its run log pointed at a temp file.

    Also isolates the registry: validate_batch() reads known_facts_registry for
    the duplicate check, and a test has no business touching the live one.
    """
    log_path = tmp_path / "gate-log.jsonl"
    monkeypatch.setenv("INTEL_GATE_LOG", str(log_path))
    monkeypatch.setenv("INTEL_DB", str(tmp_path / "intel.db"))
    import intel_db
    importlib.reload(intel_db)
    import intel_quality_gate as module
    importlib.reload(module)
    assert module._gate_log_path() == log_path, "fixture is not isolated from the real log"
    module.log_path = log_path
    return module


def read_log(gate):
    return [json.loads(line) for line in gate.log_path.read_text().splitlines() if line.strip()]


def a_signal(**overrides):
    """A price signal with two figures, one of them missing its source."""
    signal = {
        "claim": "HDG ar emelkedett",
        "source": "ArcelorMittal arlista",
        "published_at": 1_700_000_000,
        "data_as_of": 1_700_000_000,
        "price_type": "offer",
        "sources": [
            {"outlet": "Reuters", "origin": "Reuters"},
            {"outlet": "Fastmarkets", "origin": "Fastmarkets"},
        ],
        "fact": "650 EUR/t -> 682 EUR/t.",
        "conclusion": "Magasabb alapanyagarral kell szamolni.",
        "maslen_impact": "HDG bemenet.",
        "contradicting_evidence": None,
        "figures": [
            {"value": 650, "source": "MEPS", "data_as_of": 1_700_000_000},
            {"value": 682, "data_as_of": 1_700_000_000},
        ],
        "dup_key": "hdg-2026-07-27",
    }
    signal.update(overrides)
    return signal


class TestLoggingNeverBreaksTheRun:
    """Property 1. The brief's fail-safe turns any gate error into silence."""

    def test_unwritable_log_path_does_not_raise(self, gate, tmp_path, monkeypatch):
        # A directory where the file should be: open(..., "a") raises IsADirectoryError.
        blocked = tmp_path / "blocked.jsonl"
        blocked.mkdir()
        monkeypatch.setenv("INTEL_GATE_LOG", str(blocked))

        results = gate.validate_batch([a_signal()])

        assert len(results) == 1
        assert results[0]["verdict"] in ("PASS", "DEGRADED")
        assert blocked.is_dir(), "the blocked path should be untouched, not replaced"

    def test_unserializable_signal_does_not_raise(self, gate):
        """A signal field json can't encode must not take the run down."""
        results = gate.validate_batch([a_signal(figures=[{"value": object(), "source": "x"}])])

        assert len(results) == 1

    def test_logging_can_be_switched_off(self, gate, monkeypatch):
        monkeypatch.setenv("INTEL_GATE_LOG", "off")

        gate.validate_batch([a_signal()])

        assert not gate.log_path.exists()


class TestLogRecordsShapeNotContent:
    """Property 2. The log must not become a second copy of the brief."""

    def test_no_signal_prose_in_the_log(self, gate):
        signal = a_signal(
            fact="TITKOS-TENY-MARKER",
            conclusion="TITKOS-KOVETKEZTETES-MARKER",
            claim="TITKOS-CLAIM-MARKER",
            maslen_impact="TITKOS-HATAS-MARKER",
        )
        gate.validate_batch([signal])

        raw = gate.log_path.read_text()
        for marker in ("TITKOS-TENY", "TITKOS-KOVETKEZTETES", "TITKOS-CLAIM", "TITKOS-HATAS"):
            assert marker not in raw

    def test_claim_only_signal_is_logged_as_a_hash(self, gate):
        """Without a dup_key the claim is the only handle -- log its hash."""
        signal = a_signal(claim="EGYEDI-CLAIM-SZOVEG")
        del signal["dup_key"]

        gate.validate_batch([signal])

        entry = read_log(gate)[0]["signals"][0]
        assert "EGYEDI-CLAIM-SZOVEG" not in gate.log_path.read_text()
        assert entry["id"].startswith("claim_sha256:")

    def test_figure_coverage_counts_are_recorded(self, gate):
        """The counts that make the figures_have_sources question answerable."""
        gate.validate_batch([a_signal()])

        shape = read_log(gate)[0]["signals"][0]["shape"]
        assert shape["n_figures"] == 2
        assert shape["figures_with_source"] == 1      # one figure has no source
        assert shape["figures_with_data_as_of"] == 2
        assert shape["price_relevant"] is True
        assert shape["independent_sources"] == 2


class TestLogIsLinkableAndAppendOnly:
    """Property 3, plus the append semantics the measurement depends on."""

    def test_entry_carries_timestamp_verdict_and_id(self, gate):
        gate.validate_batch([a_signal()])

        run = read_log(gate)[0]
        assert run["run_at"] > 0
        assert run["run_at_local"]
        assert run["n_signals"] == 1
        entry = run["signals"][0]
        assert entry["id"] == "hdg-2026-07-27"
        assert entry["verdict"] in ("PASS", "DEGRADED")
        assert isinstance(entry["failed"], list)

    def test_each_run_appends_one_line(self, gate):
        gate.validate_batch([a_signal(), a_signal(dup_key="masodik")])
        gate.validate_batch([a_signal(dup_key="harmadik")])

        runs = read_log(gate)
        assert len(runs) == 2, "one line per run, not per signal"
        assert [r["n_signals"] for r in runs] == [2, 1]
        assert [s["id"] for s in runs[1]["signals"]] == ["harmadik"]

    def test_validate_signal_alone_writes_nothing(self, gate):
        """The single-signal path is used by tests and ad-hoc checks."""
        gate.validate_signal(a_signal(), known_hashes=set())

        assert not gate.log_path.exists()


if __name__ == "__main__":
    # Without this, `python3 scripts/test_intel_gate_log.py` collects nothing,
    # prints nothing and exits 0 -- silence that reads as success.
    raise SystemExit(pytest.main([__file__, "-q"]))
