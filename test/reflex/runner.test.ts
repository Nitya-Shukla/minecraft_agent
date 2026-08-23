import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { ReflexRunner } from '../../src/reflex/runner.ts'
import type { WorldState, EntityRef } from '../../src/bot/types.ts'
import type { TriggerName } from '../../src/reflex/triggers.ts'

// Same baseline helper as triggers.test.ts/mitigations.test.ts: a
// fully-healthy, fully-safe WorldState that every test overrides only the
// field(s) it cares about.
function ws(overrides: Partial<WorldState> = {}): WorldState {
  return {
    position: { x: 0, y: 64, z: 0 },
    health: 20,
    food: 20,
    air: 20,
    isOnGround: true,
    velocityY: 0,
    distanceToGroundBelow: 0,
    standingOn: 'stone',
    inventory: [],
    notableBlocks: {},
    nearbyEntities: [],
    nearbyHostiles: [],
    ...overrides,
  }
}

function hostile(distance: number, x = distance): EntityRef {
  return { name: 'zombie', position: { x, y: 64, z: 0 }, distance }
}

interface RunnerDepsOverride {
  worldState?: (bot: unknown) => WorldState
  detect?: (ws: WorldState, previousHealth: number | null) => TriggerName | null
  abort?: (bot: unknown) => Promise<{ aborted: true; wasActive: boolean }>
  mitigate?: (bot: unknown, trigger: TriggerName, ws: WorldState, previousHealth: number | null) => Promise<{ action: string; result?: unknown }>
}

/**
 * The bot itself only needs to be a real `EventEmitter`: `ReflexRunner`
 * only ever calls `.on`/`.removeListener`/`.emit` on it, and every other
 * collaborator (`worldState`/`detect`/`abort`/`mitigate`) is fully
 * injected below. That is deliberate -- see `ReflexRunnerDeps`'s doc
 * comment in runner.ts -- since this suite's entire job is proving the
 * runner's own control flow (ordering, cooldown gating, throw-survival),
 * not re-testing perception/triggers/movement/mitigations, each of which
 * already has its own suite.
 */
function makeRunner(overrides: RunnerDepsOverride, cooldownMs?: number) {
  const bot = new EventEmitter() as any
  const runner = new ReflexRunner(bot, { cooldownMs, deps: overrides as any })
  return { bot, runner }
}

function flush(): Promise<void> {
  return new Promise((resolve) => setImmediate(resolve))
}

test('a fully-safe WorldState triggers no abort and no mitigation', async () => {
  let abortCalled = false
  let mitigateCalled = false
  const { bot, runner } = makeRunner({
    worldState: () => ws(),
    detect: () => null,
    abort: async () => { abortCalled = true; return { aborted: true, wasActive: false } },
    mitigate: async () => { mitigateCalled = true; return { action: 'noop' } },
  })
  runner.start()
  bot.emit('physicsTick')
  await flush()
  assert.equal(abortCalled, false)
  assert.equal(mitigateCalled, false)
  assert.equal(runner.recentEvents().length, 0)
  runner._shutdownForTests()
})

test('on a trigger firing, abort is awaited to completion before mitigate is ever invoked', async () => {
  const log: string[] = []
  let resolveAbort: (() => void) | null = null
  const abortPromise = new Promise<{ aborted: true; wasActive: boolean }>((resolve) => {
    resolveAbort = () => resolve({ aborted: true, wasActive: true })
  })
  const { bot, runner } = makeRunner({
    worldState: () => ws({ nearbyHostiles: [hostile(1)] }),
    detect: () => 'hostileNearby',
    abort: async () => {
      log.push('abort-called')
      return abortPromise
    },
    mitigate: async () => {
      log.push('mitigate-called')
      return { action: 'flee' }
    },
  })
  runner.start()
  bot.emit('health')

  // Flush microtasks without ever resolving abortPromise. If the runner
  // incorrectly kicked off mitigate concurrently with abort (e.g. via
  // Promise.all, or a missing await), mitigate-called would appear here.
  await flush()
  await flush()
  assert.deepEqual(log, ['abort-called'], 'mitigate must not run until abort has resolved')

  resolveAbort!()
  await flush()
  await flush()
  assert.deepEqual(log, ['abort-called', 'mitigate-called'])
  runner._shutdownForTests()
})

test('an event arriving while handleEvent is still in flight does not start a concurrent second abort/mitigate', async () => {
  let abortCalls = 0
  let mitigateCalls = 0
  let resolveAbort: (() => void) | null = null
  let resolveMitigate: (() => void) | null = null

  const { bot, runner } = makeRunner({
    worldState: () => ws({ nearbyHostiles: [hostile(1)] }),
    detect: () => 'hostileNearby',
    abort: async () => {
      abortCalls += 1
      await new Promise<void>((resolve) => { resolveAbort = resolve })
      return { aborted: true, wasActive: true }
    },
    mitigate: async () => {
      mitigateCalls += 1
      await new Promise<void>((resolve) => { resolveMitigate = resolve })
      return { action: 'flee' }
    },
  })
  runner.start()

  // Tick 1 starts and blocks inside abort().
  bot.emit('physicsTick')
  await flush()
  assert.equal(abortCalls, 1)

  // Tick 2 arrives while tick 1 is still awaiting abort() -- it must be
  // dropped outright, never starting a second, concurrent abort() call.
  bot.emit('physicsTick')
  await flush()
  assert.equal(abortCalls, 1, 'a second concurrent abort() must not start while the first is in flight')

  resolveAbort!()
  await flush()
  assert.equal(mitigateCalls, 1)

  // Tick 3 arrives while tick 1 is now awaiting mitigate() -- also dropped.
  bot.emit('physicsTick')
  await flush()
  assert.equal(mitigateCalls, 1, 'a second concurrent mitigate() must not start while the first is in flight')

  resolveMitigate!()
  await flush()
  await flush()

  // Only once tick 1 has fully finished does the runner accept a fresh
  // tick again -- proving the guard drops overlapping events without
  // getting permanently stuck.
  bot.emit('physicsTick')
  await flush()
  assert.equal(abortCalls, 2, 'the guard must release once the in-flight call has settled')

  resolveAbort!()
  await flush()
  resolveMitigate!()
  await flush()
  assert.equal(mitigateCalls, 2)

  runner._shutdownForTests()
})

test('previousHealth is not corrupted by an overlapping tick carrying a fresher health reading', async () => {
  const seenPreviousHealth: Array<number | null> = []
  let worldStateCalls = 0
  let resolveMitigate: (() => void) | null = null

  const { bot, runner } = makeRunner({
    // Reproduces the review's exact repro: tick 1 observes an
    // earlier/staler health (15) and has the SLOWER mitigate; a would-be
    // tick 2 would observe a later/more-current health (5) and (in the
    // pre-fix code) could resolve concurrently and clobber
    // `previousHealth` back to a stale value depending on resolution
    // order. With the in-flight guard, tick 2 must never even observe
    // world state -- it is dropped before `worldState()` is called.
    worldState: () => {
      worldStateCalls += 1
      return ws({ health: worldStateCalls === 1 ? 15 : 5, nearbyHostiles: [hostile(1)] })
    },
    detect: () => 'hostileNearby',
    abort: async () => ({ aborted: true, wasActive: true }),
    mitigate: async (_bot, _trigger, _ws, previousHealth) => {
      seenPreviousHealth.push(previousHealth)
      // Tick 1's mitigate is the slow one -- it stays pending until the
      // test explicitly resolves it.
      await new Promise<void>((resolve) => { resolveMitigate = resolve })
      return { action: 'flee' }
    },
  })
  runner.start()

  // Tick 1: health=15, mitigate blocks mid-flight.
  bot.emit('physicsTick')
  await flush()
  assert.equal(worldStateCalls, 1)

  // Tick 2 arrives while tick 1's mitigate is still pending.
  bot.emit('physicsTick')
  await flush()
  assert.equal(worldStateCalls, 1, 'tick 2 must be dropped while tick 1 is in flight, not observe fresh state')

  resolveMitigate!()
  await flush()
  await flush()

  // A subsequent, non-overlapping tick must see previousHealth = 15
  // (tick 1's health) -- never a corrupted or stale value, and proving
  // the guard did not get the runner permanently stuck.
  bot.emit('physicsTick')
  await flush()
  resolveMitigate!()
  await flush()

  assert.deepEqual(seenPreviousHealth, [null, 15])
  runner._shutdownForTests()
})

test('a persisting danger mitigates on every tick but counts only once per cooldown window', async (t) => {
  t.mock.timers.enable({ apis: ['Date'] })
  let mitigateCalls = 0
  const { bot, runner } = makeRunner(
    {
      worldState: () => ws({ nearbyHostiles: [hostile(1)] }),
      detect: () => 'hostileNearby',
      abort: async () => ({ aborted: true, wasActive: true }),
      mitigate: async () => { mitigateCalls += 1; return { action: 'flee' } },
    },
    5000
  )
  runner.start()

  for (let i = 0; i < 4; i++) {
    bot.emit('physicsTick')
    await flush()
  }

  assert.equal(mitigateCalls, 4, 'mitigate must run every tick the danger persists')
  const events = runner.recentEvents()
  assert.equal(events.length, 4, 'every firing records an event')
  assert.deepEqual(
    events.map((e) => e.counted),
    [true, false, false, false]
  )

  // Advance past the cooldown window: the next firing counts again, but
  // mitigation still would have run on every tick in between regardless.
  t.mock.timers.tick(5001)
  bot.emit('physicsTick')
  await flush()

  assert.equal(mitigateCalls, 5)
  const eventsAfter = runner.recentEvents()
  assert.equal(eventsAfter.length, 5)
  assert.equal(eventsAfter[4]?.counted, true)
  runner._shutdownForTests()
})

test('recentEvents() reports trigger/action/position/timestamp for a counted event', async (t) => {
  t.mock.timers.enable({ apis: ['Date'] })
  const { bot, runner } = makeRunner({
    worldState: () => ws({ position: { x: 3, y: 4, z: 5 }, nearbyHostiles: [hostile(1)] }),
    detect: () => 'hostileNearby',
    abort: async () => ({ aborted: true, wasActive: true }),
    mitigate: async () => ({ action: 'flee', result: { arrived: false } }),
  })
  runner.start()
  bot.emit('health')
  await flush()

  const [event] = runner.recentEvents()
  assert.ok(event)
  assert.equal(event.trigger, 'hostileNearby')
  assert.equal(event.action, 'flee')
  assert.deepEqual(event.position, { x: 3, y: 4, z: 5 })
  assert.equal(event.counted, true)
  assert.equal(typeof event.timestamp, 'number')
  runner._shutdownForTests()
})

test('the runner survives a mitigate() that throws and keeps handling later ticks', async () => {
  let calls = 0
  const { bot, runner } = makeRunner({
    worldState: () => ws({ nearbyHostiles: [hostile(1)] }),
    detect: () => 'hostileNearby',
    abort: async () => ({ aborted: true, wasActive: true }),
    mitigate: async () => {
      calls += 1
      throw new Error('boom')
    },
  })
  runner.start()

  bot.emit('physicsTick')
  await flush()
  assert.equal(runner.isRunning(), true, 'a throwing mitigation must not take the runner down')

  bot.emit('physicsTick')
  await flush()
  assert.equal(calls, 2, 'the listener must still be handling ticks after the first throw')

  const events = runner.recentEvents()
  assert.equal(events.length, 2)
  assert.equal(events[0]?.action, 'mitigation_error')
  runner._shutdownForTests()
})

test('the runner survives an abort() that throws and still attempts mitigation', async () => {
  let mitigateCalled = false
  const { bot, runner } = makeRunner({
    worldState: () => ws({ nearbyHostiles: [hostile(1)] }),
    detect: () => 'hostileNearby',
    abort: async () => { throw new Error('setGoal blew up') },
    mitigate: async () => { mitigateCalled = true; return { action: 'flee' } },
  })
  runner.start()
  bot.emit('physicsTick')
  await flush()
  assert.equal(mitigateCalled, true, 'a broken abort must not prevent the mitigation attempt')
  assert.equal(runner.isRunning(), true)
  runner._shutdownForTests()
})

test('isRunning reflects start() and _shutdownForTests()', () => {
  const { runner } = makeRunner({ worldState: () => ws(), detect: () => null, abort: async () => ({ aborted: true, wasActive: false }), mitigate: async () => ({ action: 'noop' }) })
  assert.equal(runner.isRunning(), false)
  runner.start()
  assert.equal(runner.isRunning(), true)
  runner._shutdownForTests()
  assert.equal(runner.isRunning(), false)
})

test('_shutdownForTests() removes the listeners so a subsequent event does nothing', async () => {
  let calls = 0
  const { bot, runner } = makeRunner({
    worldState: () => { calls += 1; return ws() },
    detect: () => null,
    abort: async () => ({ aborted: true, wasActive: false }),
    mitigate: async () => ({ action: 'noop' }),
  })
  runner.start()
  runner._shutdownForTests()
  bot.emit('physicsTick')
  bot.emit('health')
  await flush()
  assert.equal(calls, 0, 'no listener should still be attached after shutdown')
})

test('there is no stop() or close() method: the safety layer is not stoppable by design', () => {
  const { runner } = makeRunner({ worldState: () => ws(), detect: () => null, abort: async () => ({ aborted: true, wasActive: false }), mitigate: async () => ({ action: 'noop' }) })
  assert.equal((runner as any).stop, undefined)
  assert.equal((runner as any).close, undefined)
})

test('previousHealth tracked across ticks is exactly what gets passed to mitigate', async () => {
  const seenPreviousHealth: Array<number | null> = []
  const healths = [12, 8]
  let i = 0
  const { bot, runner } = makeRunner({
    worldState: () => ws({ health: healths[i++] ?? 8, nearbyHostiles: [hostile(1)] }),
    detect: () => 'hostileNearby',
    abort: async () => ({ aborted: true, wasActive: true }),
    mitigate: async (_bot, _trigger, _ws, previousHealth) => {
      seenPreviousHealth.push(previousHealth)
      return { action: 'flee' }
    },
  })
  runner.start()
  bot.emit('health')
  await flush()
  bot.emit('health')
  await flush()
  assert.deepEqual(seenPreviousHealth, [null, 12])
  runner._shutdownForTests()
})

test('jump control is released once drowning stops being the active trigger, including on a tick with no trigger at all', async () => {
  // mitigateDrowning (mitigations.ts) holds the bot's real `jump` control
  // directly rather than pathfinding, because that is what actually beats
  // real Minecraft's ~3-second-to-death air budget. Nothing else ever
  // touches this bot's jump control, so the runner itself is responsible
  // for releasing it once drowning is no longer the trigger -- otherwise a
  // resolved drowning episode would leave the bot jumping indefinitely.
  // `mitigate` itself is never called on a no-trigger tick, so this
  // specifically proves the runner's own cleanup, not mitigate()'s.
  let trigger: TriggerName | null = 'drowning'
  const controlStateCalls: Array<{ control: string; state: boolean }> = []
  const { bot, runner } = makeRunner({
    worldState: () => ws({ air: 2 }),
    detect: () => trigger,
    abort: async () => ({ aborted: true, wasActive: false }),
    mitigate: async () => ({ action: 'swim-up' }),
  })
  bot.setControlState = (control: string, state: boolean) => controlStateCalls.push({ control, state })
  runner.start()

  bot.emit('physicsTick')
  await flush()
  assert.deepEqual(controlStateCalls, [], 'drowning ticks are mitigate()\'s job, not the runner\'s -- it must not touch jump itself while still drowning')

  trigger = null // air has recovered; drowning is no longer the active trigger
  bot.emit('physicsTick')
  await flush()
  assert.deepEqual(controlStateCalls, [{ control: 'jump', state: false }])
  runner._shutdownForTests()
})

test('jump control is released even if setControlState throws, and does not crash the reflex loop', async () => {
  const { bot, runner } = makeRunner({
    worldState: () => ws(),
    detect: () => null,
    abort: async () => ({ aborted: true, wasActive: false }),
    mitigate: async () => ({ action: 'noop' }),
  })
  bot.setControlState = () => { throw new Error('control state rejected') }
  runner.start()
  await assert.doesNotReject(async () => {
    bot.emit('physicsTick')
    await flush()
  })
  runner._shutdownForTests()
})
