"""pytest configuration for scripts/.

test_ollama_stuck_watchdog.py is not a pytest suite: it runs its checks at
import time and ends with `raise SystemExit(...)`. pytest hits that during
COLLECTION, which aborts the whole session with an INTERNALERROR -- measured
2026-07-27: `pytest scripts/` ran 0 of the 19 real tests and exited 3.

Ignoring it here keeps `pytest scripts/` honest. The file still runs the way its
own docstring says: `python3 scripts/test_ollama_stuck_watchdog.py`.
"""

collect_ignore = ["test_ollama_stuck_watchdog.py"]
