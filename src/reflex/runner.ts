import type { Bot } from 'mineflayer'
import { worldState as realWorldState } from '../bot/perception.ts'
import { abort as realAbort } from '../bot/movement.ts'
import { detect as realDetect, type TriggerName } from './triggers.ts'
import { mitigate as realMitigate, defaultMitigationDeps } from './mitigations.ts'
import type { WorldState, Vec3Like } from '../bot/types.ts'

export interface ReflexEvent {
  trigger: TriggerName
  action: string
  position: Vec3Like
  timestamp: number
  counted: boolean
}

/**
 * Every collaborator the runner needs, injectable as a whole for tests.
 * There is no network or transport in this module (design spec §4:
 * "in-process it is a function call") -- the only reason to fake anything
 * here is to drive the *ordering/cooldown/survival* logic deterministically
 * and synchronously, without a real bot, real world, or real timers.
 * `worldState`/`detect`/`abort`/`mitigate` are each already fully tested at
 * their own seams (perception.test.ts, triggers.test.ts, movement.test.ts,
 * this file's own mitigate() tests); the runner's tests inject trivial
 * stand-ins for all four so only the runner's own control flow is on trial.
 */
export interface ReflexRunnerDeps {
  worldState: (bot: Bot) => WorldState
  detect: (ws: WorldState, previousHealth: number | null) => TriggerName | null
  abort: (bot: Bot) => Promise<{ aborted: true; wasActive: boolean }>
  mitigate: (
    bot: Bot,
    trigger: TriggerName,
    ws: WorldState,
    previousHealth: number | null
  ) => Promise<{ action: string; result?: unknown }>
}

const defaultDeps: ReflexRunnerDeps = {
  worldState: realWorldState,
  detect: realDetect,
  abort: realAbort,
  mitigate: (bot, trigger, ws, previousHealth) => realMitigate(bot, trigger, ws, previousHealth, defaultMitigationDeps),
}

const DEFAULT_COOLDOWN_MS = 5000

/**
 * How many `ReflexEvent`s `recentEvents()` retains. Bounded so a bot that
 * runs for hours doesn't grow this array forever; `get_status` (a later
 * task) only ever wants a recent snapshot, and 50 events comfortably
 * covers several cooldown windows' worth of activity even under
 * back-to-back danger, without holding unbounded history in memory.
 */
const MAX_RECENT_EVENTS = 50

/**
 * Subscribes directly to mineflayer's `health`/`physicsTick` events and
 * reacts in-process -- no polling, no transport, no timeout budget (design
 * spec §4). On every event this observes a fresh `WorldState`, asks
 * `detect()` whether a trigger fires, and if one does: **aborts first,
 * then mitigates**, always in that order and always awaited in sequence
 * (see `handleEvent` below) so an in-flight `moveTo` is guaranteed to have
 * already been preempted before the mitigation itself tries to move the
 * bot anywhere.
 *
 * A retrigger cooldown (default 5s) gates *only* whether a firing counts
 * as a fresh, `recentEvents()`-visible incident -- never whether
 * `mitigate()` runs. A persisting danger (the same trigger true on every
 * tick) mitigates on every single tick regardless of the cooldown; only
 * the `counted` flag on the recorded `ReflexEvent` reflects the gate. This
 * is deliberate: gating the mitigation itself would mean a bot that walks
 * back into a creeper mid-window gets no response for the rest of it,
 * which is exactly when it dies (brief's own rationale).
 *
 * There is no `stop()`/`close()`. The safety layer is not stoppable by
 * design; `_shutdownForTests()` exists purely so tests can remove the
 * listeners and not leak them across test files.
 */
export class ReflexRunner {
  private readonly bot: Bot
  private readonly cooldownMs: number
  private readonly deps: ReflexRunnerDeps
  private previousHealth: number | null = null
  private lastCountedAt: number | null = null
  private readonly events: ReflexEvent[] = []
  private running = false

  /**
   * True while a `handleEvent()` call is mid-flight. `physicsTick` fires
   * roughly every 50ms in real mineflayer, but `abort()`/`mitigate()` can
   * legitimately take up to tens of seconds (design spec: `moveTo` up to
   * 60s) -- without this guard a second tick arriving mid-await would kick
   * off a fully concurrent second `handleEvent()`, racing two `abort()`+
   * `mitigate()` sequences against the same bot and letting whichever one
   * happens to resolve last clobber `previousHealth` with a stale reading.
   * The guard simply drops (not queues) an event that arrives while one is
   * already running: since the next real tick is ~50ms away in production
   * (or fires immediately once a test emits another event), any danger
   * that is still present gets re-evaluated on fresh state and mitigated
   * again right after, so nothing is lost except a redundant concurrent
   * call that would only have stepped on the first one's toes anyway.
   */
  private inFlight = false

  private readonly onEvent = (): void => {
    if (this.inFlight) return
    this.inFlight = true
    void this.handleEvent().finally(() => {
      this.inFlight = false
    })
  }

  constructor(bot: Bot, opts: { cooldownMs?: number; deps?: Partial<ReflexRunnerDeps> } = {}) {
    this.bot = bot
    this.cooldownMs = opts.cooldownMs ?? DEFAULT_COOLDOWN_MS
    this.deps = { ...defaultDeps, ...opts.deps }
  }

  start(): void {
    this.bot.on('health', this.onEvent)
    this.bot.on('physicsTick', this.onEvent)
    this.running = true
  }

  isRunning(): boolean {
    return this.running
  }

  recentEvents(): ReflexEvent[] {
    return [...this.events]
  }

  /**
   * Test-only teardown. Deliberately not named `stop`/`close` -- see the
   * class doc comment and the brief: the safety layer is not stoppable by
   * design, and this exists only so tests don't leak `health`/
   * `physicsTick` listeners onto a shared fake bot across test cases.
   */
  _shutdownForTests(): void {
    this.bot.removeListener('health', this.onEvent)
    this.bot.removeListener('physicsTick', this.onEvent)
    this.running = false
  }

  private async handleEvent(): Promise<void> {
    let ws: WorldState
    try {
      ws = this.deps.worldState(this.bot)
    } catch {
      // Can't observe the world this tick (e.g. a not-yet-spawned entity);
      // nothing to react to, and the previous health baseline is still
      // valid, so leave it untouched rather than guessing.
      return
    }

    const trigger = this.deps.detect(ws, this.previousHealth)
    // `mitigateDrowning` (mitigations.ts) holds the bot's real `jump`
    // control directly rather than going through a `moveTo`/pathfinder
    // call, because that raw input is what actually beats real Minecraft's
    // ~3-second-to-death air budget. Nothing else ever sets `jump` on this
    // bot, so once drowning genuinely stops being the active trigger --
    // including the "no trigger at all" tick, which never reaches
    // `mitigate()` below -- this is the one place left to release it.
    // Without this, a resolved drowning episode would leave the bot
    // jumping indefinitely on whatever it standing on next.
    if (trigger !== 'drowning') {
      try {
        this.bot.setControlState('jump', false)
      } catch {
        // Best-effort cleanup on a fake/incomplete bot (tests) must not
        // crash the reflex loop.
      }
    }
    if (trigger) {
      // Abort first, then mitigate -- load-bearing order (design spec §4):
      // the in-flight moveTo this preempts must have already rejected
      // (movement.ts converts that to {aborted:true}) before the
      // mitigation's own moveTo/eat/place call ever starts, so the two
      // never race for control of the pathfinder.
      try {
        await this.deps.abort(this.bot)
      } catch {
        // A broken abort must not prevent attempting the mitigation below
        // -- something is better than nothing when the bot is in danger.
      }

      let action = 'mitigation_error'
      let result: unknown
      try {
        const outcome = await this.deps.mitigate(this.bot, trigger, ws, this.previousHealth)
        action = outcome.action
        result = outcome.result
      } catch (err) {
        // mitigate() is documented to never throw, but this listener must
        // survive even a broken injected mitigate (own event handlers on
        // an EventEmitter are not guaranteed to be protected by Node), so
        // the fallback path below is exercised directly by a test rather
        // than left as dead code.
        result = { error: err instanceof Error ? err.message : String(err) }
      }

      const now = Date.now()
      const counted = this.lastCountedAt === null || now - this.lastCountedAt >= this.cooldownMs
      if (counted) this.lastCountedAt = now
      this.record({ trigger, action, position: ws.position, timestamp: now, counted })
    }

    this.previousHealth = ws.health
  }

  private record(event: ReflexEvent): void {
    this.events.push(event)
    if (this.events.length > MAX_RECENT_EVENTS) this.events.shift()
  }
}
