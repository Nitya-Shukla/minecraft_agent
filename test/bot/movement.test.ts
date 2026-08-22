import { test } from 'node:test'
import assert from 'node:assert/strict'
import pathfinderPkg from 'mineflayer-pathfinder'
import { moveTo, abort } from '../../src/bot/movement.ts'

const { goals } = pathfinderPkg

function pathfinderError(name: string, message: string): Error {
  const err = new Error(message)
  err.name = name
  return err
}

function fakeBot(overrides: {
  position?: { x: number; y: number; z: number }
  goto?: (goal: unknown) => Promise<void>
  goal?: unknown
  isMoving?: () => boolean
  setGoal?: (goal: unknown) => void
  stopDigging?: () => void
} = {}) {
  const position = overrides.position ?? { x: 0, y: 64, z: 0 }
  const setGoalCalls: unknown[] = []
  const stopDiggingCalls: number[] = []
  const bot = {
    entity: { position },
    pathfinder: {
      goal: overrides.goal ?? null,
      isMoving: overrides.isMoving ?? (() => false),
      goto: overrides.goto ?? (async () => {}),
      setGoal: overrides.setGoal ?? ((g: unknown) => setGoalCalls.push(g)),
    },
    stopDigging: overrides.stopDigging ?? (() => stopDiggingCalls.push(1)),
  }
  return { bot: bot as any, setGoalCalls, stopDiggingCalls }
}

// --- moveTo: arrival is judged by proximity, not by goto() resolving -----

test('goto() resolving does not by itself mean arrival: the bot must actually be near the target', async () => {
  // The bot never moves (goto resolves immediately, as pathfinder's
  // no-path listener does on an empty path) but is left far from the
  // target. An implementation that reports arrived:true purely because
  // goto() resolved would pass this test wrongly -- it must not.
  const { bot } = fakeBot({ position: { x: 0, y: 64, z: 0 }, goto: async () => {} })
  const result = await moveTo(bot, { x: 100, y: 64, z: 100 })
  assert.equal(result.arrived, false)
  assert.equal(result.aborted, false)
  assert.deepEqual(result.position, { x: 0, y: 64, z: 0 })
})

test('goto() resolving with the bot actually near the target reports arrival', async () => {
  const { bot } = fakeBot({ position: { x: 10, y: 64, z: 10 }, goto: async () => {} })
  const result = await moveTo(bot, { x: 10, y: 64, z: 11 })
  assert.equal(result.arrived, true)
  assert.equal(result.aborted, false)
})

test('arrival tolerance is small: being 2 blocks off still counts, far off does not', async () => {
  const near = fakeBot({ position: { x: 0, y: 64, z: 2 }, goto: async () => {} })
  const nearResult = await moveTo(near.bot, { x: 0, y: 64, z: 0 })
  assert.equal(nearResult.arrived, true)

  const far = fakeBot({ position: { x: 0, y: 64, z: 10 }, goto: async () => {} })
  const farResult = await moveTo(far.bot, { x: 0, y: 64, z: 0 })
  assert.equal(farResult.arrived, false)
})

test('a real GoalNear is passed to pathfinder.goto', async () => {
  let seenGoal: unknown
  const { bot } = fakeBot({
    goto: async (goal) => {
      seenGoal = goal
    },
  })
  await moveTo(bot, { x: 5, y: 64, z: 5 })
  assert.ok(seenGoal instanceof goals.GoalNear)
})

// --- moveTo: external abort is preemption, not failure --------------------

test('GoalChanged from an in-flight goto becomes {arrived:false, aborted:true} and does not throw', async () => {
  const { bot } = fakeBot({
    goto: async () => {
      throw pathfinderError('GoalChanged', 'The goal was changed before it could be completed!')
    },
  })
  const result = await moveTo(bot, { x: 5, y: 64, z: 5 })
  assert.deepEqual(result.arrived, false)
  assert.deepEqual(result.aborted, true)
})

test('PathStopped from an in-flight goto becomes {arrived:false, aborted:true} and does not throw', async () => {
  const { bot } = fakeBot({
    goto: async () => {
      throw pathfinderError('PathStopped', 'Path was stopped before it could be completed!')
    },
  })
  const result = await moveTo(bot, { x: 5, y: 64, z: 5 })
  assert.deepEqual(result.arrived, false)
  assert.deepEqual(result.aborted, true)
})

test('a genuine pathfinder error (NoPath) still propagates as an error', async () => {
  const { bot } = fakeBot({
    goto: async () => {
      throw pathfinderError('NoPath', 'No path to the goal!')
    },
  })
  await assert.rejects(() => moveTo(bot, { x: 5, y: 64, z: 5 }), /No path to the goal!/)
})

test('a genuine pathfinder error (Timeout) still propagates as an error', async () => {
  const { bot } = fakeBot({
    goto: async () => {
      throw pathfinderError('Timeout', 'Took to long to decide path to goal!')
    },
  })
  await assert.rejects(() => moveTo(bot, { x: 5, y: 64, z: 5 }), /Took to long to decide path to goal!/)
})

// --- abort ------------------------------------------------------------

test('abort on an idle bot returns wasActive:false and does not throw', async () => {
  const { bot, setGoalCalls, stopDiggingCalls } = fakeBot({ goal: null, isMoving: () => false })
  const result = await abort(bot)
  assert.deepEqual(result, { aborted: true, wasActive: false })
  assert.equal(setGoalCalls.length, 1)
  assert.equal(setGoalCalls[0], null)
  assert.equal(stopDiggingCalls.length, 1)
})

test('abort while a goal is set returns wasActive:true', async () => {
  const { bot } = fakeBot({ goal: new goals.GoalNear(1, 2, 3, 1), isMoving: () => true })
  const result = await abort(bot)
  assert.deepEqual(result, { aborted: true, wasActive: true })
})
