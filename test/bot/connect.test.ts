import { test } from 'node:test'
import assert from 'node:assert/strict'
import minecraftData from 'minecraft-data'
import pathfinderPkg from 'mineflayer-pathfinder'
import {
  resolveBotOptions,
  groundMovements,
  LEAF_FLOOR_PENALTY,
  WATER_STEP_PENALTY,
  PATH_THINK_TIMEOUT_MS,
} from '../../src/bot/connect.ts'

const { Movements } = pathfinderPkg
const registry = minecraftData('1.21.4')

test('resolves connection options from the environment with sane defaults', () => {
  assert.deepEqual(resolveBotOptions({}), { host: '127.0.0.1', port: 25565, username: 'mc_agent' })
  assert.deepEqual(
    resolveBotOptions({ MC_HOST: 'example', MC_PORT: '1234', MC_USERNAME: 'bob' }),
    { host: 'example', port: 1234, username: 'bob' }
  )
})

test('a non-numeric port falls back to the default rather than NaN', () => {
  assert.equal(resolveBotOptions({ MC_PORT: 'banana' }).port, 25565)
})

test('standing on leaves is penalised but never impossible', () => {
  // Real Movements over the real registry; only blockAt is faked.
  const leafId = registry.blocksByName.oak_leaves!.id
  const bot: any = {
    registry,
    blockAt: () => ({ type: leafId, name: 'oak_leaves', boundingBox: 'block' }),
    entity: { position: { x: 0, y: 64, z: 0 } },
  }
  const moves = groundMovements(bot, Movements)
  assert.ok(Array.isArray(moves.exclusionAreasStep))
  const cost = moves.exclusionAreasStep
    .map((fn: any) => fn({ position: { offset: () => ({ x: 0, y: 63, z: 0 }) } }))
    .reduce((a: number, b: number) => a + b, 0)
  assert.equal(cost, LEAF_FLOOR_PENALTY)
  assert.ok(LEAF_FLOOR_PENALTY > 0 && LEAF_FLOOR_PENALTY < 100,
    'must be finite: an infinite penalty strands a bot already on the canopy')
})

test('a block with no position from pathfinder\'s own neighbor search does not crash the exclusion step', () => {
  // Observed live: mineflayer-pathfinder's neighbor-search cache can hand
  // this callback a block reference with no `.position` (a chunk-load-edge
  // artifact) -- `.position.offset(...)` on that used to throw, and since
  // this runs inside pathfinder's synchronous neighbor computation with no
  // surrounding try/catch, the throw took down the entire process, not just
  // the in-flight move. The fix must return a safe fallback cost instead.
  const leafId = registry.blocksByName.oak_leaves!.id
  const bot: any = {
    registry,
    blockAt: () => ({ type: leafId, name: 'oak_leaves', boundingBox: 'block' }),
    entity: { position: { x: 0, y: 64, z: 0 } },
  }
  const moves = groundMovements(bot, Movements)
  assert.doesNotThrow(() => {
    const cost = moves.exclusionAreasStep
      .map((fn: any) => fn({ position: undefined }))
      .reduce((a: number, b: number) => a + b, 0)
    assert.equal(cost, 0, 'no position means no penalty can be computed -- fall back to zero, not a crash')
  })
})

test('water is penalised well past the library default but never hard-blocked', () => {
  // mineflayer-pathfinder's own default (`Movements.liquidCost = 1`) is set
  // deep inside the library's private getMoveForward/getMoveDiagonal cost
  // accumulation, not through any seam this codebase owns (unlike
  // exclusionAreasStep, which is our own callback and directly invokable) --
  // so, matching this file's own precedent for PATH_THINK_TIMEOUT_MS
  // (another raw config value the library consumes internally), this checks
  // the value groundMovements actually sets and its safety bounds, rather
  // than re-deriving the library's private cost-accumulation logic.
  const bot: any = { registry, blockAt: () => null, entity: { position: { x: 0, y: 64, z: 0 } } }
  const moves = groundMovements(bot, Movements) as any
  assert.equal(moves.liquidCost, WATER_STEP_PENALTY)
  assert.ok(WATER_STEP_PENALTY > 1, 'must be a real deterrent, not the library default of 1')
  assert.ok(WATER_STEP_PENALTY < 100, 'a preference, never a hard block: water must stay reachable when it is genuinely the destination')
})

test('the think budget beats the library default and fits under the tool timeout', () => {
  assert.ok(PATH_THINK_TIMEOUT_MS > 5000, 'the 5s default was the real cause of path timeouts')
  assert.ok(PATH_THINK_TIMEOUT_MS < 60000)
})
