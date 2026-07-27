#!/usr/bin/env python3
"""
wedge-classifier.py -- Layer-3 wedge detector for the agent fleet (kanban:
card-1783620166-wedge-classifier, Scotty's 2026-07-09 analysis).

Classifies each agent tmux session's Claude Code pane from the OUTSIDE with
deterministic regexes over `tmux capture-pane` output. ZERO Claude tokens, no
LLM. Complements (does not replace) layer 1 (channel-watchdog keepalive) and
layer 2 (inbound-probe transcript deafness).

States:
  IDLE           a ready prompt box (❯) is visible, no busy footer -- this
                 ALWAYS wins over a background-shells indicator elsewhere in
                 the footer, a lingering shell there is common/benign and the
                 REPL is provably live and ready for the next prompt
  BUSY           `esc to interrupt` visible (normal working state)
  PERMISSION     a permission prompt is parked ("Do you want to proceed?")
  SESSION-LIMIT  the quota modal ("What do you want to do?" / "Stop and wait")
  WEDGED         background-shells indicator present, NO ready prompt visible
                 anywhere in the capture (a torn/non-ready render pinned by an
                 orphaned shell), AND the whole pane is byte-identical across
                 2 polls >=120s apart
  STUCK          busy timer frozen: same elapsed-seconds token AND identical
                 pane content across 2 polls >=120s apart
  UNKNOWN        none of the above (e.g. capture failed mid-render, or a
                 not-yet-confirmed no-prompt+shells first sighting)

Auto-resolve (Arnold, 2026-07-09): with --resolve, a SESSION-LIMIT modal is
answered with option 1 ("Stop and wait") -- NEVER option 2 (upgrade) -- so a
shared-quota agent frees itself when the limit resets, no manual click needed.

Alerts go through scripts/notify.sh with a 30-minute per-session+state
cooldown persisted in store/wedge-classifier-state.json (same file carries the
previous poll's busy-timer/shells tokens for the two-sample STUCK/WEDGED
logic). Designed for a type=command scheduled task every 3 minutes.

Usage:
  wedge-classifier.py                    poll all agent-* + main sessions, print states
  wedge-classifier.py --resolve          same + auto-answer SESSION-LIMIT with "1"
  wedge-classifier.py --sessions a,b     restrict to the given tmux sessions
  wedge-classifier.py --file pane.txt    classify a saved pane text (test seam;
                                         no tmux, no state, no alerts)
  wedge-classifier.py --json             machine-readable output
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "store" / "wedge-classifier-state.json"
NOTIFY = ROOT / "scripts" / "notify.sh"

ALERT_COOLDOWN_S = 30 * 60
# States worth an operator alert. SESSION-LIMIT only alerts when --resolve is
# off (with --resolve it is handled, and the resolution itself is the news).
ALERT_STATES = {"WEDGED", "STUCK", "PERMISSION"}

# --- deterministic pane signals (aligned with src/pane-state.ts) -------------
RX_ESC_INTERRUPT = re.compile(r"esc to interrupt")
# elapsed-seconds token in the busy footer, e.g. "(12s ·" or "· 347s"
RX_BUSY_ELAPSED = re.compile(r"\((\d+)s\b|\b(\d+)s\s*·")
RX_SHELLS = re.compile(r"·\s*(\d+)\s+shells?\s*·")
RX_PROMPT_BOX = re.compile(r"^❯", re.MULTILINE)
RX_PERMISSION = re.compile(
    r"Do you want to proceed\?|Do you want to (?:make this edit|create|allow|run)", re.IGNORECASE)
RX_SESSION_LIMIT = re.compile(r"What do you want to do\?[\s\S]{0,200}Stop and wait")
RX_UPGRADE_OPT = re.compile(r"\b2\.\s*(?:Upgrade|Add funds)", re.IGNORECASE)


def classify(text: str, prev: dict | None = None) -> tuple[str, dict]:
    """Classify one pane capture. Returns (state, sample) where sample carries
    the tokens the NEXT poll compares against (two-sample STUCK/WEDGED logic).
    `prev` is the previous poll's sample for this session, or None.

    Both STUCK and WEDGED require genuine STAGNATION, not just a recurring
    surface token: a narrow signal (same elapsed digit, shells indicator
    present) matching on its own is corroborated by the whole pane's content
    hash also being unchanged, with >=120s between samples. A live session's
    pane always renders *something* different turn to turn (a new completion
    word, a new message, an advancing spinner) even while a legitimate
    background shell lingers for many polls -- a truly wedged pane does not
    change at all. (2026-07-19/20: picard-channels showed "1 shell still
    running" across many consecutive polls while actively answering Telegram
    in between -- a false WEDGED every time on the old shells-presence-only
    check; agent-spock hit a coincidental same-elapsed-second false STUCK
    across two different turns. Both close with the content-hash gate.)
    """
    sample: dict = {"ts": int(time.time())}
    content_hash = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16]

    if RX_SESSION_LIMIT.search(text):
        return "SESSION-LIMIT", sample
    if RX_PERMISSION.search(text):
        return "PERMISSION", sample

    m = RX_BUSY_ELAPSED.search(text)
    busy_elapsed = next((g for g in m.groups() if g), None) if m else None
    if RX_ESC_INTERRUPT.search(text):
        sample["busy_elapsed"] = busy_elapsed
        sample["content_hash"] = content_hash
        # Frozen timer: identical elapsed token on two polls far enough apart
        # that a live turn MUST have advanced it, AND the surrounding pane
        # content is also unchanged (guards against two different turns
        # coincidentally landing on the same elapsed-seconds digit).
        if (prev and prev.get("busy_elapsed") is not None
                and prev.get("busy_elapsed") == busy_elapsed
                and prev.get("content_hash") == content_hash
                and sample["ts"] - prev.get("ts", 0) >= 120):
            return "STUCK", sample
        return "BUSY", sample

    # Ready idle prompt: the REPL box is live and waiting for input. This is
    # NEVER a wedge, regardless of a background-shells indicator elsewhere in
    # the footer -- a lingering shell is common/benign, and checked BEFORE the
    # shells branch so a ready prompt always wins. (2026-07-20/21: the
    # content-hash gate below was written for the opposite case -- shells
    # present + pane CHANGING = benign -- and doesn't help a genuinely idle
    # pane, which is ALSO byte-identical poll to poll between two 30-min
    # heartbeats; picard-channels alerted false WEDGED all night on exactly
    # this idle-and-fine steady state. A visible ready prompt is a stronger,
    # direct signal that the session can accept a prompt right now, which is
    # the only thing the scheduler actually needs to know.)
    if RX_PROMPT_BOX.search(text):
        return "IDLE", sample

    shells = RX_SHELLS.search(text)
    if shells:
        sample["shells"] = shells.group(1)
        sample["content_hash"] = content_hash
        # No ready prompt AND a shells indicator: the narrow case the WEDGED
        # state actually targets -- a torn/non-ready render with an orphaned
        # shell pinning it, not a calm idle-with-background-shell steady
        # state (that already returned IDLE above). Still gate on 2-sample
        # stagnation (content-hash + 120s) to avoid single-poll render noise.
        if (prev and prev.get("shells") is not None
                and prev.get("content_hash") == content_hash
                and sample["ts"] - prev.get("ts", 0) >= 120):
            return "WEDGED", sample
        return "UNKNOWN", sample  # first sighting, or still changing: not yet confirmed

    return "UNKNOWN", sample


# --- tmux + state plumbing ---------------------------------------------------

def tmux(*args: str) -> str:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10).stdout


def list_target_sessions() -> list[str]:
    out = tmux("list-sessions", "-F", "#{session_name}")
    names = [l.strip() for l in out.splitlines() if l.strip()]
    return [n for n in names if n.startswith("agent-") or n.endswith("-channels")]


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_PATH)


def alert(state: dict, session: str, label: str, msg: str) -> None:
    key = f"alert:{session}:{label}"
    now = int(time.time())
    if now - state.get(key, 0) < ALERT_COOLDOWN_S:
        return
    state[key] = now
    if NOTIFY.exists():
        subprocess.run(["bash", str(NOTIFY), f"[wedge-classifier] {msg}"], timeout=15)


def resolve_session_limit(session: str) -> bool:
    """Answer the quota modal with option 1 ("Stop and wait"). NEVER option 2.
    Verifies on a re-capture that the modal is gone."""
    tmux("send-keys", "-t", session, "1", "Enter")
    time.sleep(1.0)
    after = tmux("capture-pane", "-t", session, "-p")
    return not RX_SESSION_LIMIT.search(after)


def main() -> int:
    ap = argparse.ArgumentParser(description="Layer-3 tmux wedge classifier (no LLM)")
    ap.add_argument("--sessions", help="comma-separated tmux session names (default: auto)")
    ap.add_argument("--file", help="classify a saved pane capture instead of tmux (test seam)")
    ap.add_argument("--resolve", action="store_true", help="auto-answer SESSION-LIMIT with 1")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args()

    if args.file:
        label, _ = classify(Path(args.file).read_text())
        print(label)
        return 0

    sessions = ([s.strip() for s in args.sessions.split(",") if s.strip()]
                if args.sessions else list_target_sessions())
    state = load_state()
    results = {}

    for s in sessions:
        try:
            text = tmux("capture-pane", "-t", s, "-p")
        except Exception:
            results[s] = "UNKNOWN"
            continue
        if not text.strip():
            results[s] = "UNKNOWN"
            continue
        label, sample = classify(text, prev=state.get(f"sample:{s}"))
        state[f"sample:{s}"] = sample

        if label == "SESSION-LIMIT" and args.resolve:
            ok = resolve_session_limit(s)
            label = "SESSION-LIMIT-RESOLVED" if ok else "SESSION-LIMIT"
            alert(state, s, "SESSION-LIMIT",
                  f"{s}: session-limit modal {'auto-resolved (1 = stop and wait)' if ok else 'FENNAKADT, kezi beavatkozas kell'}")
        elif label in ALERT_STATES:
            alert(state, s, label, f"{s}: {label} allapotban (layer-3 pane-osztalyozo)")

        results[s] = label

    save_state(state)
    if args.as_json:
        print(json.dumps(results, ensure_ascii=False))
    else:
        for s, label in results.items():
            print(f"{s}\t{label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
