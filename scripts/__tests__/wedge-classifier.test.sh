#!/bin/bash
# Unit tests for scripts/wedge-classifier.py (layer-3 wedge detector).
# Run: bash scripts/__tests__/wedge-classifier.test.sh

set -e

PASS=0
FAIL=0
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

pass() { PASS=$((PASS + 1)); echo "  PASS: $1"; }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL: $1"; }

INSTALL_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
CLI="$INSTALL_DIR/scripts/wedge-classifier.py"

echo "wedge-classifier tests"
echo "======================"

# --- fixtures (pane captures) ---
cat > "$TMP/idle.txt" << 'EOF'
──────────────────────────────────────────────── Data ──
❯
────────────────────────────────────────────────────────
  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents
EOF

cat > "$TMP/busy.txt" << 'EOF'
✻ Compacting conversation… (34s · ↓ 2.1k tokens · esc to interrupt)
────────────────────────────────────────────────────────
❯
EOF

cat > "$TMP/permission.txt" << 'EOF'
  Bash command: rm -rf node_modules && npm ci

  Do you want to proceed?
  ❯ 1. Yes
    2. Yes, and don't ask again
    3. No
EOF

cat > "$TMP/limit.txt" << 'EOF'
  You've reached your usage limit for this session.

  What do you want to do?
  ❯ 1. Stop and wait for the limit to reset
    2. Upgrade to a higher plan
EOF

cat > "$TMP/shells.txt" << 'EOF'
❯
────────────────────────────────────────────────────────
  · 3 shells · ctrl+t to hide tasks · ↓ to manage
EOF

# --- Test 1: single-sample classifications via --file ---
echo ""
echo "Test 1: --file classifications"
for case in "idle IDLE" "busy BUSY" "permission PERMISSION" "limit SESSION-LIMIT" "shells IDLE"; do
  f="${case%% *}"; want="${case##* }"
  got=$(python3 "$CLI" --file "$TMP/$f.txt")
  if [ "$got" = "$want" ]; then pass "$f.txt -> $got"; else fail "$f.txt -> $got (expected $want)"; fi
done

# --- Test 2: two-sample logic (STUCK / WEDGED) via direct import ---
echo ""
echo "Test 2: two-sample STUCK/WEDGED"
python3 - << PYEOF && pass "STUCK needs a stale identical pane; WEDGED needs no-ready-prompt + stale identical pane; a ready prompt is never WEDGED" || fail "two-sample assertions"
import importlib.util, time
spec = importlib.util.spec_from_file_location("wc", "$CLI")
wc = importlib.util.module_from_spec(spec); spec.loader.exec_module(wc)

busy = "✻ Thinking… (34s · esc to interrupt)"
lbl1, s1 = wc.classify(busy)
assert lbl1 == "BUSY", lbl1
# same elapsed token AND identical content, >=120s later -> STUCK
s1_old = dict(s1); s1_old["ts"] = s1["ts"] - 180
lbl2, _ = wc.classify(busy, prev=s1_old)
assert lbl2 == "STUCK", lbl2
# advancing timer -> stays BUSY
lbl3, _ = wc.classify("✻ Thinking… (99s · esc to interrupt)", prev=s1_old)
assert lbl3 == "BUSY", lbl3
# same elapsed digit but a DIFFERENT pane body (a coincidental match across
# two different turns, e.g. agent-spock 2026-07-19 false STUCK) -> stays BUSY
lbl3b, _ = wc.classify("✻ Pondering… (34s · esc to interrupt)", prev=s1_old)
assert lbl3b == "BUSY", lbl3b
# same elapsed token but <120s since the previous sample -> stays BUSY (no
# real turn could have completed and restarted that fast)
s1_recent = dict(s1); s1_recent["ts"] = s1["ts"] - 30
lbl3c, _ = wc.classify(busy, prev=s1_recent)
assert lbl3c == "BUSY", lbl3c

# A ready idle prompt (❯ present, no esc-to-interrupt) is NEVER a wedge, even
# with a shells indicator also present, even byte-identical across two stale
# (>=120s) polls -- this is the actual all-night incident (2026-07-20/21):
# picard-channels sat idle-and-fine between 30-min heartbeats, byte-identical
# poll to poll (nothing to render, nobody talking to it), and the old
# content-hash gate confirmed WEDGED instead of protecting against it because
# "unchanged" is also what a calm idle session looks like.
shells_ready = "❯\\n  · 3 shells · ctrl+t to hide tasks"
lbl4, s4 = wc.classify(shells_ready)
assert lbl4 == "IDLE", lbl4
s4_old = dict(s4); s4_old["ts"] = s4["ts"] - 1800  # a full 30-min heartbeat gap
lbl5, _ = wc.classify(shells_ready, prev=s4_old)
assert lbl5 == "IDLE", lbl5          # still IDLE -- ready prompt always wins

# The narrow surviving WEDGED case: a shells indicator with NO ready prompt
# anywhere in the capture (a torn/non-ready render pinned by an orphaned
# shell) -- first sighting is unconfirmed, matching stale (>=120s) second
# sighting is WEDGED.
shells_no_prompt = "  working…\\n  · 3 shells · ctrl+t to hide tasks"
lbl6, s6 = wc.classify(shells_no_prompt)
assert lbl6 == "UNKNOWN", lbl6       # first sighting: not yet confirmed
s6_old = dict(s6); s6_old["ts"] = s6["ts"] - 180
lbl7, _ = wc.classify(shells_no_prompt, prev=s6_old)
assert lbl7 == "WEDGED", lbl7        # identical, no ready prompt, stale -> real wedge signal
# but if that same no-prompt pane is still changing between polls -> not yet
# confirmed, stays UNKNOWN rather than false-alarming on a mid-render blip
shells_no_prompt_changed = "  still working…\\n  · 3 shells · ctrl+t to hide tasks"
lbl8, _ = wc.classify(shells_no_prompt_changed, prev=s6_old)
assert lbl8 == "UNKNOWN", lbl8
PYEOF

echo ""
echo "======================"
echo "PASS: $PASS  FAIL: $FAIL"
[ "$FAIL" -eq 0 ] || exit 1
