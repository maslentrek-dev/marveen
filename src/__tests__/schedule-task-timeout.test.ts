import { describe, expect, it } from 'vitest'
import {
  decideTaskTimeout,
  paneProgressSignature,
  TASK_FIRE_GRACE_MS,
  TASK_FIRE_STALL_MS,
  TASK_FIRE_TIMEOUT_MS,
} from '../web/schedule-runner.js'
import type { TaskInflightEntry } from '../web/schedule-runner.js'

// Tests for the post-fire timeout watchdog.
//
// The watchdog detects a scheduled task/heartbeat that was injected into a
// tmux session and is still running (session busy) past TASK_FIRE_TIMEOUT_MS.
// It closes the gap in the pending_task_retries path, which only triggers when
// a NEW task tries to inject into the already-busy session.
//
// decideTaskTimeout is pure (no I/O, no Map), so the decision logic is fully
// exercisable here without tmux mocks. The fix-revert test at the bottom
// guards against the test becoming a false guard.

const GRACE = TASK_FIRE_GRACE_MS   // 30_000
const TIMEOUT = TASK_FIRE_TIMEOUT_MS // 300_000
const STALL = TASK_FIRE_STALL_MS   // 300_000
const MAX_TRACK = 6 * 60 * 60_000   // 6 hours

const BASE_OPTS = { graceMs: GRACE, timeoutMs: TIMEOUT, maxTrackMs: MAX_TRACK, stallMs: STALL }

type Entry = Pick<TaskInflightEntry, 'injectedAt' | 'alerted' | 'lastProgressAt'>

// lastProgressAt defaults to the injection time, i.e. "nothing has moved since
// the task started". That is the shape the pre-existing cases below already
// meant by "still busy", so they keep asserting what they always asserted.
// Progress is opted INTO via the override, in the stall-gate block.
function makeEntry(overrides: Partial<Entry> = {}): Entry {
  return { injectedAt: 0, alerted: false, lastProgressAt: 0, ...overrides }
}

// --- Grace period ---

describe('decideTaskTimeout: grace period', () => {
  it('holds during the grace window even when the pane is busy', () => {
    const entry = makeEntry({ injectedAt: 1000 })
    const now = 1000 + GRACE - 1
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('hold')
  })

  it('holds at exactly the grace boundary (< timeout)', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = GRACE
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('hold')
  })
})

// --- Idle clear ---

describe('decideTaskTimeout: idle clear', () => {
  it('clears immediately when the pane is idle (task completed before timeout)', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = GRACE + 1000
    expect(decideTaskTimeout(entry, 'idle', now, BASE_OPTS)).toBe('clear')
  })

  it('clears even before the grace period if somehow idle', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = GRACE - 5000
    expect(decideTaskTimeout(entry, 'idle', now, BASE_OPTS)).toBe('clear')
  })

  it('clears when idle even after the timeout has elapsed', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = TIMEOUT + 1000
    expect(decideTaskTimeout(entry, 'idle', now, BASE_OPTS)).toBe('clear')
  })
})

// --- Timeout alert (the load-bearing case) ---

describe('decideTaskTimeout: timeout alert', () => {
  it('alerts when the session is still busy past the timeout threshold', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = TIMEOUT + 1
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('alert')
  })

  it('alerts at a much later elapsed time if still busy', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = TIMEOUT * 3
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('alert')
  })

  it('holds when elapsed is exactly one ms below the timeout', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = TIMEOUT - 1
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('hold')
  })
})

// --- Stall gate (why the alert stopped crying wolf) ---
//
// Measured 2026-07-27: the duration-only alert fired 12 times in 3 days across
// 4 tasks and 4 agents, every one of them on a task that then finished fine.
// Spock's hirszerzo genuinely takes up to 13.5 min (11m45s on the run Arnold
// reported), while the threshold was 5 min -- so the alert was guaranteed to
// fire on healthy work. Duration alone cannot separate the two: the real wedge
// on 2026-07-26 sat still for 8m51s, INSIDE the legitimate duration range.
// Movement is what separates them.

describe('decideTaskTimeout: stall gate', () => {
  it('holds a long-running task that is still producing output', () => {
    // 20 minutes in -- far past the duration threshold -- but the pane moved
    // one second ago. This is the exact case that used to false-alarm.
    const now = TIMEOUT * 4
    const entry = makeEntry({ injectedAt: 0, lastProgressAt: now - 1_000 })
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('hold')
  })

  it('alerts once the pane has been silent for the stall window', () => {
    const now = TIMEOUT + STALL
    const entry = makeEntry({ injectedAt: 0, lastProgressAt: 0 })
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('alert')
  })

  it('holds one ms before the stall window closes', () => {
    const now = TIMEOUT * 4
    const entry = makeEntry({ injectedAt: 0, lastProgressAt: now - STALL + 1 })
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('hold')
  })

  it('still requires the duration gate: fresh task frozen from the start holds', () => {
    // Silent since injection, but only 1 min in. Both gates must pass, so a
    // slow start is not enough to raise an alarm.
    const entry = makeEntry({ injectedAt: 0, lastProgressAt: 0 })
    expect(decideTaskTimeout(entry, 'busy', 60_000, BASE_OPTS)).toBe('hold')
  })

  it('does not alert a task that went quiet only briefly after a long run', () => {
    const now = TIMEOUT * 10
    const entry = makeEntry({ injectedAt: 0, lastProgressAt: now - 30_000 })
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('hold')
  })
})

// --- Progress signature ---

describe('paneProgressSignature', () => {
  const withClock = (clock: string, tokens: string, tail = '') =>
    `⏺ Running a search\n\n✻ Accomplishing… (${clock} · ↓ ${tokens} tokens)\n${tail}`

  it('ignores the elapsed clock, which ticks even when nothing is happening', () => {
    // THE load-bearing case. A wedged agent still renders a rising clock, so a
    // raw hash would report progress forever and the stall gate would never
    // close. Same token count + same output = same signature.
    expect(paneProgressSignature(withClock('3m 8s', '9.3k')))
      .toBe(paneProgressSignature(withClock('9m 42s', '9.3k')))
  })

  it('sees a rising token counter as progress', () => {
    expect(paneProgressSignature(withClock('3m 8s', '9.3k')))
      .not.toBe(paneProgressSignature(withClock('3m 8s', '12.1k')))
  })

  it('sees new tool output as progress even when the counter is unchanged', () => {
    expect(paneProgressSignature(withClock('3m 8s', '9.3k', '')))
      .not.toBe(paneProgressSignature(withClock('3m 8s', '9.3k', '⏺ Ran 1 shell command')))
  })

  it('treats a failed capture as empty rather than as fake progress', () => {
    expect(paneProgressSignature(null)).toBe('')
    expect(paneProgressSignature(null)).toBe(paneProgressSignature(''))
  })

  it('is stable across repeated calls on identical input', () => {
    const pane = withClock('1m 0s', '2.2k')
    expect(paneProgressSignature(pane)).toBe(paneProgressSignature(pane))
  })
})

// --- Already alerted (one-shot) ---

describe('decideTaskTimeout: one-shot alert flag', () => {
  it('holds after the first alert has been sent (no repeat alerts)', () => {
    const entry = makeEntry({ injectedAt: 0, alerted: true })
    const now = TIMEOUT + 60_000
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('hold')
  })

  it('still clears when idle even after alerted', () => {
    const entry = makeEntry({ injectedAt: 0, alerted: true })
    const now = TIMEOUT + 60_000
    expect(decideTaskTimeout(entry, 'idle', now, BASE_OPTS)).toBe('clear')
  })
})

// --- Non-busy pane states ---

describe('decideTaskTimeout: non-busy pane states hold (owned by other watchdogs)', () => {
  const pastTimeout = TIMEOUT + 1000

  it('holds on unknown (session may be restarting)', () => {
    expect(decideTaskTimeout(makeEntry(), 'unknown', pastTimeout, BASE_OPTS)).toBe('hold')
  })

  it('holds on null capture (no signal -- be conservative)', () => {
    expect(decideTaskTimeout(makeEntry(), null, pastTimeout, BASE_OPTS)).toBe('hold')
  })

  it('holds on error (thinking-block API error -- channel-monitor owns that)', () => {
    expect(decideTaskTimeout(makeEntry(), 'error', pastTimeout, BASE_OPTS)).toBe('hold')
  })

  it('holds on typing (post-send resubmit loop is active)', () => {
    expect(decideTaskTimeout(makeEntry(), 'typing', pastTimeout, BASE_OPTS)).toBe('hold')
  })
})

// --- Max track age eviction ---

describe('decideTaskTimeout: max tracking age', () => {
  it('evicts the entry regardless of pane state after maxTrackMs', () => {
    const entry = makeEntry({ injectedAt: 0, alerted: true })
    const now = MAX_TRACK + 1
    expect(decideTaskTimeout(entry, 'busy', now, BASE_OPTS)).toBe('clear')
  })

  it('evicts even if the pane is unknown at max age', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const now = MAX_TRACK + 1
    expect(decideTaskTimeout(entry, 'unknown', now, BASE_OPTS)).toBe('clear')
  })
})

// --- Fix-revert guard ---
//
// This test verifies the test is a REAL guard: if the 'alert' case were
// removed from decideTaskTimeout (returning 'hold' for all busy states),
// the test below would turn RED. A test that stays green after the fix is
// reverted is a false guard and must be discarded.
//
// How to verify: temporarily change decideTaskTimeout so it never returns
// 'alert' (comment out the `if (paneState === 'busy' && elapsed >= ...) return 'alert'`
// line) and confirm this test fails.

describe('fix-revert guard: alert case is load-bearing', () => {
  it('returns alert for a busy session past the threshold -- proves the alert branch fires', () => {
    const entry = makeEntry({ injectedAt: 0 })
    const result = decideTaskTimeout(entry, 'busy', TIMEOUT + 1, BASE_OPTS)
    // If the fix (the alert branch) were removed, result would be 'hold' and
    // this assertion would fail: that is the correct behaviour.
    expect(result).toBe('alert')
    expect(result).not.toBe('hold')
  })
})
