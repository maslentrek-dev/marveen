import { describe, it, expect } from 'vitest'
import { decideStuckInputRestart, applyStuckRestartBusyGuard } from '../web/channel-monitor.js'

// The reliable backstop: when soft stuck-input recovery (Enter + clear+re-inject)
// is exhausted but the main channel input is STILL parked, escalate to a hard
// restart (respawn-pane). decideStuckInputRestart is the pure gate -- rate
// limited and capped so a wedge a restart cannot clear never loops forever.

const MAX_ATTEMPTS = 4
const MIN_INTERVAL = 5 * 60 * 1000 // 5 min
const MAX_CONSEC = 3
const NOW = 10_000_000

const decide = (over: Partial<{ parked: boolean; attempts: number; last: number; count: number }> = {}) =>
  decideStuckInputRestart(
    over.parked ?? true,
    over.attempts ?? MAX_ATTEMPTS,
    MAX_ATTEMPTS,
    NOW,
    over.last ?? 0,
    over.count ?? 0,
    MIN_INTERVAL,
    MAX_CONSEC,
  )

describe('decideStuckInputRestart', () => {
  it('restarts when soft recovery is exhausted and input is still parked', () => {
    expect(decide()).toBe('restart')
  })

  it('skips when the input is not parked (nothing wedged)', () => {
    expect(decide({ parked: false })).toBe('skip')
  })

  it('skips while soft recovery is still in progress (attempts < max)', () => {
    expect(decide({ attempts: MAX_ATTEMPTS - 1 })).toBe('skip')
  })

  it('skips when rate-limited (a restart fired within the interval)', () => {
    expect(decide({ last: NOW - (MIN_INTERVAL - 1) })).toBe('skip')
    // ...but allows it once the interval has passed
    expect(decide({ last: NOW - MIN_INTERVAL })).toBe('restart')
  })

  it('alerts exactly once when restarts cannot clear the wedge (cap reached)', () => {
    expect(decide({ count: MAX_CONSEC })).toBe('alert')
    // already alerted (counter ticked past the cap) -> stop acting
    expect(decide({ count: MAX_CONSEC + 1 })).toBe('skip')
  })

  it('keeps restarting up to the cap', () => {
    expect(decide({ count: 1 })).toBe('restart')
    expect(decide({ count: MAX_CONSEC - 1 })).toBe('restart')
  })
})

// False-positive fix (2026-06-26): #452's escalation used to hard-restart the
// main session whenever a <channel> block sat parked at the prompt -- including
// while the main agent was simply BUSY generating a long turn (the TUI can't
// submit inbound text mid-turn). That destroyed the live conversation every
// ~5min during normal work. The busy-guard suppresses the restart while the
// pane is busy/typing; a genuine wedge reads idle/unknown and still escalates.
describe('applyStuckRestartBusyGuard', () => {
  it('suppresses a would-be restart while the pane is busy (working, not wedged)', () => {
    expect(applyStuckRestartBusyGuard('busy', 'restart')).toBe('skip')
    expect(applyStuckRestartBusyGuard('typing', 'restart')).toBe('skip')
  })

  it('suppresses the alert too while busy -- a busy pane is never a wedge', () => {
    expect(applyStuckRestartBusyGuard('busy', 'alert')).toBe('skip')
  })

  it('lets a genuine wedge escalate when the pane is idle (not generating)', () => {
    expect(applyStuckRestartBusyGuard('idle', 'restart')).toBe('restart')
    expect(applyStuckRestartBusyGuard('idle', 'alert')).toBe('alert')
  })

  it('fails open on an unreadable/unknown pane so recovery is never blocked', () => {
    expect(applyStuckRestartBusyGuard('unknown', 'restart')).toBe('restart')
    expect(applyStuckRestartBusyGuard(null, 'restart')).toBe('restart')
    expect(applyStuckRestartBusyGuard('error', 'restart')).toBe('restart')
  })

  it('never invents an action -- a skip stays a skip regardless of pane state', () => {
    expect(applyStuckRestartBusyGuard('idle', 'skip')).toBe('skip')
    expect(applyStuckRestartBusyGuard('busy', 'skip')).toBe('skip')
  })

  // Deadlock carve-out (2026-07-25 hermes incident): a parked machine-injected
  // block with NO soft remedy must not defer forever -- the keepalive backstop
  // defers on the same 'typing' signal, so the blanket defer muted the channel
  // permanently. Restart is allowed ONLY for machine-origin + no-remedy.
  describe('typing deadlock carve-out', () => {
    it('restarts a machine-origin parked input that soft recovery cannot fix', () => {
      expect(applyStuckRestartBusyGuard('typing', 'restart', { machineOrigin: true, softRemedy: false })).toBe('restart')
      expect(applyStuckRestartBusyGuard('typing', 'alert', { machineOrigin: true, softRemedy: false })).toBe('alert')
    })

    it('keeps deferring while soft recovery still has a move (channel-block re-inject)', () => {
      expect(applyStuckRestartBusyGuard('typing', 'restart', { machineOrigin: true, softRemedy: true })).toBe('skip')
    })

    it('keeps deferring for a possibly human draft (not machine-origin)', () => {
      expect(applyStuckRestartBusyGuard('typing', 'restart', { machineOrigin: false, softRemedy: false })).toBe('skip')
    })

    it('a busy pane always defers, carve-out or not', () => {
      expect(applyStuckRestartBusyGuard('busy', 'restart', { machineOrigin: true, softRemedy: false })).toBe('skip')
    })

    it('without carve-out facts the legacy blanket typing-defer applies', () => {
      expect(applyStuckRestartBusyGuard('typing', 'restart')).toBe('skip')
    })
  })
})

// Main parked-input operator alert (2026-07-08 policy): REAL typed input
// wedging the main session gets an ALERT -- never an auto-clear, never a
// restart while 'typing'. One-shot per parked-text signature.
import { shouldAlertMainParkedInput } from '../web/channel-monitor.js'

describe('shouldAlertMainParkedInput', () => {
  it('alerts when typing + exhausted + not yet alerted for this text', () => {
    expect(shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-a', null)).toBe(true)
  })

  it('does not alert twice for the same parked text (one-shot per spell)', () => {
    expect(shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-a', 'sig-a')).toBe(false)
  })

  it('alerts again when a DIFFERENT text parks after a previous alert', () => {
    expect(shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-b', 'sig-a')).toBe(true)
  })

  it('stays silent while soft recovery still has attempts left', () => {
    expect(shouldAlertMainParkedInput('typing', MAX_ATTEMPTS - 1, MAX_ATTEMPTS, 'sig-a', null)).toBe(false)
  })

  it('stays silent when the pane is busy (working, not wedged) or idle', () => {
    expect(shouldAlertMainParkedInput('busy', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-a', null)).toBe(false)
    expect(shouldAlertMainParkedInput('idle', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-a', null)).toBe(false)
    expect(shouldAlertMainParkedInput(null, MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-a', null)).toBe(false)
  })

  it('stays silent when nothing is parked', () => {
    expect(shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, null, null)).toBe(false)
  })
})

// Hand-merge regression guard (2026-07-25): maybeRestartWedgedMainChannel's
// human-alert block (6fce639, the Balogh-near-miss policy) was reconciled
// with the upstream deadlock carve-out (d5eaee8, the hermes-incident fix) by
// gating the alert on `action === 'skip' && !machineOrigin`. These cases
// exercise BOTH real exported pure functions in the exact sequence the merged
// integration code uses, proving the composition -- not just each function
// in isolation -- behaves per the Balogh/hermes policy: one event is never
// both a restart AND an alert.
describe('merged deadlock-carveout + human-alert policy (2026-07-25 hand-merge)', () => {
  it('machine-origin, no soft remedy: busy-guard escalates past skip -- the human-alert block (gated on action===skip) never runs, so this event is a restart, not an alert', () => {
    const action = applyStuckRestartBusyGuard('typing', 'restart', { machineOrigin: true, softRemedy: false })
    expect(action).toBe('restart')
  })

  it('human-origin wedged draft: busy-guard defers to skip, the alert fires exactly once for this text, then stays silent on repeat ticks', () => {
    const action = applyStuckRestartBusyGuard('typing', 'restart', { machineOrigin: false, softRemedy: false })
    expect(action).toBe('skip')
    const machineOrigin = false
    // merged code's guard: action === 'skip' && !machineOrigin && shouldAlertMainParkedInput(...)
    expect(action === 'skip' && !machineOrigin &&
      shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-x', null)).toBe(true)
    // second tick, same parked text, already alerted -> one-shot dedup holds
    expect(action === 'skip' && !machineOrigin &&
      shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-x', 'sig-x')).toBe(false)
  })

  it('recoverable machine-origin (soft remedy still available): defers to skip WITHOUT alerting -- not yet a genuine wedge, give the soft retry another tick', () => {
    const action = applyStuckRestartBusyGuard('typing', 'restart', { machineOrigin: true, softRemedy: true })
    expect(action).toBe('skip')
    const machineOrigin = true
    expect(action === 'skip' && !machineOrigin &&
      shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-y', null)).toBe(false)
  })

  it('never both: for any single machineOrigin/softRemedy combination, exactly one of {restart escalates, alert fires} is possible, never both', () => {
    for (const machineOrigin of [true, false]) {
      for (const softRemedy of [true, false]) {
        const action = applyStuckRestartBusyGuard('typing', 'restart', { machineOrigin, softRemedy })
        const escalates = action !== 'skip'
        const alerts = action === 'skip' && !machineOrigin &&
          shouldAlertMainParkedInput('typing', MAX_ATTEMPTS, MAX_ATTEMPTS, 'sig-z', null)
        expect(escalates && alerts).toBe(false)
      }
    }
  })
})
