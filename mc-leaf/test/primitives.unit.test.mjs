// mc-leaf/test/primitives.unit.test.mjs
//
// Unit tests for the pure parts of primitives.mjs and the stdio RPC dispatch
// layer, driven by stub bots and in-memory streams. These need NO Minecraft
// server (unlike primitives.integration.test.mjs) and exist because the
// conditions under test -- an entity transiently missing its `position`, a
// reflex `abort` landing mid-primitive, out-of-order responses -- cannot be
// reliably produced on demand against a live world.
import { test } from 'node:test'
import assert from 'node:assert'
import { PassThrough } from 'node:stream'
import readline from 'node:readline'
import { Vec3 } from 'vec3'
import { get_world_state, abort, move_to, mine, craft, find_blocks, NOTABLE_CACHE_TTL_MS } from '../primitives.mjs'
import { attachRpc } from '../index.mjs'

function stubBot(entities, overrides = {}) {
  const self = {
    position: new Vec3(0, 64, 0),
    onGround: true,
    velocity: new Vec3(0, -0.08, 0),
  }
  const bot = {
    entity: self,
    health: 20,
    food: 20,
    oxygenLevel: 20,
    inventory: { items: () => [] },
    entities: { 0: self, ...entities },
    // Default: standing on solid ground (block directly under the feet).
    blockAt: (p) => (p.y === 63 ? { boundingBox: 'block', name: 'stone' } : { boundingBox: 'empty', name: 'air' }),
    ...overrides,
  }
  return bot
}

test('get_world_state returns the documented shape for a healthy bot', () => {
  const cow = { type: 'mob', name: 'cow', position: new Vec3(3, 64, 0) }
  const state = get_world_state(stubBot({ 1: cow }))

  assert.deepStrictEqual(state.position, { x: 0, y: 64, z: 0 })
  assert.strictEqual(state.health, 20)
  assert.strictEqual(state.food, 20)
  assert.deepStrictEqual(state.inventory, [])
  assert.deepStrictEqual(state.nearby_entities, [
    { type: 'mob', name: 'cow', distance: 3 },
  ])
})

test('one entity missing `position` does not crash get_world_state', () => {
  // Entities can exist in bot.entities without a position (spawn packet
  // processed before the follow-up position packet; entities observed
  // mid-removal). Before the filter guard, e.position.distanceTo() threw here
  // and took down the entire call -- the only perception source Director and
  // Reflex have.
  const broken = { type: 'mob', name: 'zombie' } // no `position` at all
  const cow = { type: 'mob', name: 'cow', position: new Vec3(3, 64, 0) }

  const state = get_world_state(stubBot({ 1: broken, 2: cow }))

  // The call succeeds and the healthy entity is still reported; only the
  // unusable one is skipped.
  assert.deepStrictEqual(state.nearby_entities, [
    { type: 'mob', name: 'cow', distance: 3 },
  ])
})

test('an entity with a null position is skipped rather than throwing', () => {
  const broken = { type: 'object', name: 'item', position: null }
  const state = get_world_state(stubBot({ 1: broken }))
  assert.deepStrictEqual(state.nearby_entities, [])
})

test('entities beyond 16 blocks are still excluded', () => {
  const farCow = { type: 'mob', name: 'cow', position: new Vec3(100, 64, 0) }
  const state = get_world_state(stubBot({ 1: farCow }))
  assert.deepStrictEqual(state.nearby_entities, [])
})

// --- Reflex-facing world state fields (spec section 4 trigger inputs) ---

test('get_world_state reports air, is_on_ground and velocity_y as raw facts', () => {
  const bot = stubBot({})
  bot.oxygenLevel = 7
  bot.entity.onGround = false
  bot.entity.velocity = new Vec3(0, -0.42, 0)

  const state = get_world_state(bot)
  assert.strictEqual(state.air, 7)
  assert.strictEqual(state.is_on_ground, false)
  assert.strictEqual(state.velocity_y, -0.42)
})

test('get_world_state defaults air to 20 when the server has not reported it yet', () => {
  // mineflayer leaves bot.oxygenLevel undefined until the first breath /
  // entity-metadata packet arrives; undefined would be silently dropped from
  // the JSON envelope, so report the vanilla "full air" value instead.
  const bot = stubBot({})
  delete bot.oxygenLevel
  const state = get_world_state(bot)
  assert.strictEqual(state.air, 20)
})

test('distance_to_ground_below is ~0 when standing on solid ground', () => {
  const state = get_world_state(stubBot({}))
  // Feet at y=64.0, solid block top at y=64 -> zero empty space below.
  assert.strictEqual(state.distance_to_ground_below, 0)
})

test('distance_to_ground_below measures empty space down to the first solid block', () => {
  const bot = stubBot({}, {
    // Solid ground at y=59 (top at 60); feet at 64.0 -> 4 blocks of air below.
    blockAt: (p) => (p.y === 59 ? { boundingBox: 'block', name: 'stone' } : { boundingBox: 'empty', name: 'air' }),
  })
  const state = get_world_state(bot)
  assert.strictEqual(state.distance_to_ground_below, 4)
})

test('distance_to_ground_below is null when nothing solid is within the 8-block cap', () => {
  const bot = stubBot({}, { blockAt: () => ({ boundingBox: 'empty', name: 'air' }) })
  const state = get_world_state(bot)
  assert.strictEqual(state.distance_to_ground_below, null)
})

test('distance_to_ground_below treats unloaded chunks (blockAt -> null) as not solid', () => {
  const bot = stubBot({}, { blockAt: () => null })
  const state = get_world_state(bot)
  assert.strictEqual(state.distance_to_ground_below, null)
})

test('nearby_hostiles lists only hostile mobs, nearest first, with positions', () => {
  const zombie = { type: 'hostile', name: 'zombie', kind: 'Hostile mobs', position: new Vec3(6, 64, 0) }
  const creeper = { type: 'hostile', name: 'creeper', kind: 'Hostile mobs', position: new Vec3(0, 64, 2) }
  const cow = { type: 'animal', name: 'cow', kind: 'Passive mobs', position: new Vec3(1, 64, 0) }
  const farSkeleton = { type: 'hostile', name: 'skeleton', kind: 'Hostile mobs', position: new Vec3(40, 64, 0) }
  const broken = { type: 'hostile', name: 'spider', kind: 'Hostile mobs' } // no position yet

  const state = get_world_state(stubBot({ 1: zombie, 2: cow, 3: farSkeleton, 4: creeper, 5: broken }))

  assert.deepStrictEqual(state.nearby_hostiles, [
    { name: 'creeper', position: { x: 0, y: 64, z: 2 }, distance: 2 },
    { name: 'zombie', position: { x: 6, y: 64, z: 0 }, distance: 6 },
  ])
})

test('nearby_hostiles is an empty array when nothing hostile is around', () => {
  const cow = { type: 'animal', name: 'cow', kind: 'Passive mobs', position: new Vec3(1, 64, 0) }
  const state = get_world_state(stubBot({ 1: cow }))
  assert.deepStrictEqual(state.nearby_hostiles, [])
})

// --- abort primitive ---

function stubActionBot({ goal = null, digBlock = null } = {}) {
  const calls = { setGoal: [], stopDigging: 0 }
  const bot = {
    entity: { position: new Vec3(0, 64, 0) },
    pathfinder: {
      goal,
      setGoal: (g) => { calls.setGoal.push(g); bot.pathfinder.goal = g },
    },
    targetDigBlock: digBlock,
    stopDigging: () => { calls.stopDigging += 1; bot.targetDigBlock = null },
  }
  return { bot, calls }
}

test('abort is safe when nothing is in progress', async () => {
  const { bot, calls } = stubActionBot()
  const res = await abort(bot, {})
  assert.deepStrictEqual(res, { aborted: true, was_active: false })
  // It still clears the (already null) goal -- harmless and simpler than branching.
  assert.deepStrictEqual(calls.setGoal, [null])
})

test('abort clears an active pathfinder goal and reports was_active', async () => {
  const { bot, calls } = stubActionBot({ goal: { some: 'goal' } })
  const res = await abort(bot, {})
  assert.deepStrictEqual(res, { aborted: true, was_active: true })
  assert.deepStrictEqual(calls.setGoal, [null])
  assert.strictEqual(bot.pathfinder.goal, null)
})

test('abort stops an in-progress dig and reports was_active', async () => {
  const { bot, calls } = stubActionBot({ digBlock: { name: 'stone' } })
  const res = await abort(bot, {})
  assert.deepStrictEqual(res, { aborted: true, was_active: true })
  assert.strictEqual(calls.stopDigging, 1)
})

// --- honest resolution of aborted primitives ---

test('move_to resolves arrived:false aborted:true when the goal is cleared mid-flight', async () => {
  // This is exactly what a reflex `abort` does: setGoal(null) makes the
  // pinned pathfinder's goto() reject with err.name === 'GoalChanged'.
  // move_to must resolve honestly instead of surfacing that as an error or
  // hanging until its own timeout.
  const err = new Error('The goal was changed before it could be completed!')
  err.name = 'GoalChanged'
  const bot = {
    entity: { position: new Vec3(0, 64, 0) },
    pathfinder: { goto: () => Promise.reject(err) },
  }
  const res = await move_to(bot, { x: 30, y: 64, z: 0 })
  assert.strictEqual(res.arrived, false)
  assert.strictEqual(res.aborted, true)
  assert.deepStrictEqual(res.position, { x: 0, y: 64, z: 0 })
})

test('move_to also treats PathStopped as an abort, and other errors still throw', async () => {
  const stopErr = new Error('Path was stopped before it could be completed!')
  stopErr.name = 'PathStopped'
  const bot = {
    entity: { position: new Vec3(0, 64, 0) },
    pathfinder: { goto: () => Promise.reject(stopErr) },
  }
  const res = await move_to(bot, { x: 30, y: 64, z: 0 })
  assert.strictEqual(res.arrived, false)
  assert.strictEqual(res.aborted, true)

  const other = new Error('Took to long to decide path to goal!')
  other.name = 'Timeout'
  bot.pathfinder.goto = () => Promise.reject(other)
  await assert.rejects(() => move_to(bot, { x: 30, y: 64, z: 0 }), other)
})

test('move_to reports aborted:false on a normal completed walk', async () => {
  const bot = {
    entity: { position: new Vec3(30, 64, 0) },
    pathfinder: { goto: () => Promise.resolve() },
  }
  const res = await move_to(bot, { x: 30, y: 64, z: 0 })
  assert.strictEqual(res.arrived, true)
  assert.strictEqual(res.aborted, false)
})

test('mine resolves mined:false aborted:true when the dig is aborted mid-swing', async () => {
  // bot.stopDigging() cancels an in-flight bot.dig() with exactly
  // Error('Digging aborted') (mineflayer digging plugin). mine() must
  // resolve honestly rather than surfacing that as an RPC error.
  const bot = {
    blockAt: () => ({ name: 'stone' }),
    dig: () => Promise.reject(new Error('Digging aborted')),
  }
  const res = await mine(bot, { x: 1, y: 63, z: 1 })
  assert.deepStrictEqual(res, { mined: false, block: 'stone', aborted: true })
})

test('mine still surfaces genuine dig failures as errors', async () => {
  const bot = {
    blockAt: () => ({ name: 'stone' }),
    dig: () => Promise.reject(new Error('Block is out of range')),
  }
  await assert.rejects(() => mine(bot, { x: 1, y: 63, z: 1 }), /out of range/)
})

// --- concurrent RPC dispatch (attachRpc) ---

function rpcHarness({ methods, isReady = () => true, bot = {} }) {
  const input = new PassThrough()
  const output = new PassThrough()
  attachRpc({ bot, isReady, input, output, methods })

  const responses = []
  const waiters = []
  const rl = readline.createInterface({ input: output })
  rl.on('line', (line) => {
    const msg = JSON.parse(line)
    const w = waiters.shift()
    if (w) w(msg)
    else responses.push(msg)
  })
  const nextResponse = () =>
    new Promise((resolve, reject) => {
      if (responses.length) return resolve(responses.shift())
      waiters.push(resolve)
      setTimeout(() => reject(new Error('timed out waiting for a response line')), 2000)
    })
  const send = (msg) => input.write(JSON.stringify(msg) + '\n')
  return { send, sendRaw: (s) => input.write(s), nextResponse }
}

test('a slow request does not block a fast one: responses return out of order', async () => {
  let releaseSlow
  const methods = {
    slow: () => new Promise((resolve) => { releaseSlow = () => resolve({ done: 'slow' }) }),
    fast: async () => ({ done: 'fast' }),
  }
  const h = rpcHarness({ methods })

  h.send({ id: 1, method: 'slow', params: {} })
  h.send({ id: 2, method: 'fast', params: {} })

  // The fast request must complete while the slow one is still in flight.
  const first = await h.nextResponse()
  assert.deepStrictEqual(first, { id: 2, result: { done: 'fast' } })

  releaseSlow()
  const second = await h.nextResponse()
  assert.deepStrictEqual(second, { id: 1, result: { done: 'slow' } })
})

test('a malformed line does not crash dispatch; the next valid request still works', async () => {
  const methods = { ping: async () => ({ pong: true }) }
  const h = rpcHarness({ methods })

  h.sendRaw('this is not valid json\n')
  h.send({ id: 7, method: 'ping', params: {} })

  const res = await h.nextResponse()
  assert.deepStrictEqual(res, { id: 7, result: { pong: true } })
})

test('unknown methods and a not-yet-spawned bot are reported as error envelopes', async () => {
  let ready = false
  const methods = { ping: async () => ({ pong: true }) }
  const h = rpcHarness({ methods, isReady: () => ready })

  h.send({ id: 1, method: 'ping', params: {} })
  assert.deepStrictEqual(await h.nextResponse(), { id: 1, error: 'bot_not_spawned' })

  ready = true
  h.send({ id: 2, method: 'nope', params: {} })
  assert.deepStrictEqual(await h.nextResponse(), { id: 2, error: 'unknown_method' })

  h.send({ id: 3, method: 'ping', params: {} })
  assert.deepStrictEqual(await h.nextResponse(), { id: 3, result: { pong: true } })
})

test('a rejecting primitive produces an error envelope without killing other in-flight requests', async () => {
  let releaseSlow
  const methods = {
    slow: () => new Promise((resolve) => { releaseSlow = () => resolve({ ok: true }) }),
    boom: async () => { throw new Error('kaboom') },
  }
  const h = rpcHarness({ methods })

  h.send({ id: 1, method: 'slow', params: {} })
  h.send({ id: 2, method: 'boom', params: {} })

  assert.deepStrictEqual(await h.nextResponse(), { id: 2, error: 'kaboom' })
  releaseSlow()
  assert.deepStrictEqual(await h.nextResponse(), { id: 1, result: { ok: true } })
})

// --- craft: honest inventory-delta reporting + crafting-table support ---
// (review issue 7: the old craft passed `null` for the table -- restricting
// it to 2x2 recipes -- and echoed the REQUESTED count back with `crafted:
// true` without ever checking the inventory: the same "silent lie" class
// already fixed in move_to and mine.)

function craftBot({ recipes2x2 = [], recipesTable = [], tableBlock = null,
                    items = [], craftImpl = null } = {}) {
  const inv = items.map((i) => ({ ...i })) // mutable inventory
  const recipesForCalls = []
  const craftCalls = []
  const bot = {
    registry: { itemsByName: { stick: { id: 800 }, oak_planks: { id: 801 } } },
    inventory: { items: () => inv.map((i) => ({ ...i })) },
    recipesFor: (id, meta, min, table) => {
      recipesForCalls.push({ id, table })
      return table ? recipesTable : recipes2x2
    },
    findBlock: () => tableBlock,
    craft: async (recipe, count, table) => {
      craftCalls.push({ recipe, count, table })
      if (craftImpl) return craftImpl(recipe, count, table, inv)
    },
  }
  return { bot, inv, recipesForCalls, craftCalls }
}

test('craft reports the ACTUAL inventory delta, never the requested count', async () => {
  // The model asks for 1 stick; the recipe execution actually yields 4.
  const { bot } = craftBot({
    recipes2x2: [{ id: 'stick_recipe' }],
    craftImpl: (recipe, count, table, inv) => { inv.push({ name: 'stick', count: 4 }) },
  })
  const res = await craft(bot, { item: 'stick', count: 1 })
  assert.strictEqual(res.crafted, true)
  assert.strictEqual(res.count, 4)
})

test('craft returns crafted:false when bot.craft resolves but the inventory did not change', async () => {
  // bot.craft() resolving proves nothing (same class as move_to/mine): a
  // server-rejected craft used to be reported as {crafted:true, count:N}.
  const { bot } = craftBot({
    recipes2x2: [{ id: 'stick_recipe' }],
    craftImpl: () => {}, // resolves cleanly, crafts nothing
  })
  const res = await craft(bot, { item: 'stick', count: 2 })
  assert.strictEqual(res.crafted, false)
  assert.strictEqual(res.count, 0)
  assert.ok(res.reason, 'an honest failure must say why')
})

test('craft falls back to a nearby crafting table when no 2x2 recipe exists', async () => {
  const table = { name: 'crafting_table', position: new Vec3(1, 64, 1) }
  const { bot, craftCalls, recipesForCalls } = craftBot({
    recipes2x2: [],                       // nothing craftable in-hand...
    recipesTable: [{ id: 'table_recipe' }], // ...but the table recipe exists
    tableBlock: table,
    craftImpl: (recipe, count, tbl, inv) => { inv.push({ name: 'stick', count: 4 }) },
  })
  const res = await craft(bot, { item: 'stick', count: 1 })
  assert.strictEqual(res.crafted, true)
  assert.strictEqual(res.count, 4)
  // The table recipe was queried AND the table was passed to bot.craft.
  assert.ok(recipesForCalls.some((c) => c.table === table))
  assert.strictEqual(craftCalls[0].table, table)
})

test('craft reports crafted:false with a reason when no recipe is satisfiable anywhere', async () => {
  const { bot, craftCalls } = craftBot({ recipes2x2: [], recipesTable: [], tableBlock: null })
  const res = await craft(bot, { item: 'stick', count: 1 })
  assert.strictEqual(res.crafted, false)
  assert.strictEqual(res.count, 0)
  assert.ok(res.reason)
  assert.strictEqual(craftCalls.length, 0)
})

test('craft reports crafted:false for an unknown item', async () => {
  const { bot } = craftBot({})
  const res = await craft(bot, { item: 'definitely_not_an_item', count: 1 })
  assert.deepStrictEqual(res, { crafted: false, count: 0, reason: 'unknown_item' })
})

test('craft reports a partial result honestly when bot.craft rejects midway', async () => {
  const { bot } = craftBot({
    recipes2x2: [{ id: 'stick_recipe' }],
    craftImpl: (recipe, count, table, inv) => {
      inv.push({ name: 'stick', count: 4 }) // one execution landed...
      throw new Error('missing ingredient') // ...then it ran dry
    },
  })
  const res = await craft(bot, { item: 'stick', count: 3 })
  assert.strictEqual(res.crafted, true) // something WAS crafted
  assert.strictEqual(res.count, 4)      // exactly what landed, no more
  assert.match(res.reason, /missing ingredient/)
})

test('craft counts pre-existing stacks correctly (delta, not total)', async () => {
  const { bot } = craftBot({
    recipes2x2: [{ id: 'stick_recipe' }],
    items: [{ name: 'stick', count: 10 }],
    craftImpl: (recipe, count, table, inv) => { inv.push({ name: 'stick', count: 4 }) },
  })
  const res = await craft(bot, { item: 'stick', count: 1 })
  assert.strictEqual(res.crafted, true)
  assert.strictEqual(res.count, 4) // NOT 14
})

// --- find_blocks: targeted block search (perception gap fix) ---
// A live run proved the agent was blind to blocks: get_world_state carried no
// block info, so the model guessed coordinates to mine. find_blocks is the
// targeted search: names in, nearest-first positions out, unknown names
// reported rather than thrown.

function blockSearchBot({ positions = [], blockAtImpl = null, feet = new Vec3(0.5, 64, 0.5) } = {}) {
  // Registry with a handful of 1.21.4-ish blocks; ids are arbitrary but stable.
  const blocksByName = {
    oak_log: { id: 100, name: 'oak_log' },
    birch_log: { id: 101, name: 'birch_log' },
    crafting_table: { id: 102, name: 'crafting_table' },
    water: { id: 103, name: 'water' },
    iron_ore: { id: 104, name: 'iron_ore' },
    stone: { id: 1, name: 'stone' },
    dirt: { id: 2, name: 'dirt' },
  }
  const idToName = new Map(Object.values(blocksByName).map((b) => [b.id, b.name]))
  const findBlocksCalls = []
  const bot = {
    entity: { position: feet },
    registry: { blocksByName },
    findBlocks: (opts) => {
      findBlocksCalls.push(opts)
      return positions.map(([x, y, z]) => new Vec3(x, y, z))
    },
    // Default: every found position really is the block the caller placed
    // there via `positions` [{x,y,z,name}]. Tests override for race cases.
    blockAt: blockAtImpl || ((p) => {
      const hit = positions.find(([x, y, z]) => x === p.x && y === p.y && z === p.z)
      if (!hit) return null
      const name = hit[3] || 'oak_log'
      return { name, type: blocksByName[name].id }
    }),
  }
  return { bot, findBlocksCalls }
}

test('find_blocks accepts a single name string and sorts nearest-first with distance from the feet', async () => {
  // Stub returns positions deliberately NOT sorted by distance from the
  // bot's actual feet, to prove find_blocks re-sorts rather than trusting
  // mineflayer's floored-point ordering.
  const { bot } = blockSearchBot({ positions: [[10, 64, 0, 'oak_log'], [2, 64, 0, 'oak_log']] })
  const res = await find_blocks(bot, { names: 'oak_log' })

  assert.deepStrictEqual(res.unknown_names, [])
  assert.strictEqual(res.blocks.length, 2)
  assert.deepStrictEqual(res.blocks[0].position, { x: 2, y: 64, z: 0 })
  assert.deepStrictEqual(res.blocks[1].position, { x: 10, y: 64, z: 0 })
  assert.strictEqual(res.blocks[0].name, 'oak_log')
  // Feet at (0.5, 64, 0.5): distance to (2,64,0) is sqrt(1.5^2 + 0.5^2).
  assert.strictEqual(res.blocks[0].distance, Math.round(Math.hypot(1.5, 0.5) * 100) / 100)
  assert.ok(res.blocks[0].distance < res.blocks[1].distance)
})

test('find_blocks resolves names to registry ids and passes a matching function with the defaults', async () => {
  const { bot, findBlocksCalls } = blockSearchBot({})
  await find_blocks(bot, { names: ['oak_log', 'birch_log'] })

  assert.strictEqual(findBlocksCalls.length, 1)
  const opts = findBlocksCalls[0]
  assert.strictEqual(opts.maxDistance, 32) // default radius
  assert.strictEqual(opts.count, 16) // default count
  assert.strictEqual(typeof opts.matching, 'function')
  // The matcher works on block TYPE ids resolved from the registry.
  assert.strictEqual(opts.matching({ type: 100 }), true) // oak_log
  assert.strictEqual(opts.matching({ type: 101 }), true) // birch_log
  assert.strictEqual(opts.matching({ type: 1 }), false) // stone
  assert.strictEqual(opts.matching(null), false) // unloaded -> not a match, not a throw
})

test('find_blocks reports unrecognized names in unknown_names instead of throwing', async () => {
  const { bot, findBlocksCalls } = blockSearchBot({ positions: [[3, 64, 0, 'oak_log']] })
  const res = await find_blocks(bot, { names: ['oak_log', 'definitely_not_a_block'] })

  assert.deepStrictEqual(res.unknown_names, ['definitely_not_a_block'])
  // The known name is still searched for.
  assert.strictEqual(findBlocksCalls.length, 1)
  assert.strictEqual(res.blocks.length, 1)
  assert.strictEqual(res.blocks[0].name, 'oak_log')
})

test('find_blocks with only unknown names returns empty blocks and skips the search entirely', async () => {
  const { bot, findBlocksCalls } = blockSearchBot({})
  const res = await find_blocks(bot, { names: ['not_a_block', 'also_fake'] })

  assert.deepStrictEqual(res, { blocks: [], unknown_names: ['not_a_block', 'also_fake'] })
  assert.strictEqual(findBlocksCalls.length, 0)
})

test('find_blocks clamps radius to 64 and count to a sane range', async () => {
  // The scan runs concurrently with a 10 Hz safety loop; an unbounded radius
  // would starve it. Clamp, do not error.
  const { bot, findBlocksCalls } = blockSearchBot({})
  await find_blocks(bot, { names: 'oak_log', radius: 500, count: 100000 })
  assert.strictEqual(findBlocksCalls[0].maxDistance, 64)
  assert.strictEqual(findBlocksCalls[0].count, 256)

  await find_blocks(bot, { names: 'oak_log', radius: -3, count: 0 })
  assert.strictEqual(findBlocksCalls[1].maxDistance, 1)
  assert.strictEqual(findBlocksCalls[1].count, 1)

  // Non-numeric garbage falls back to the defaults rather than erroring.
  await find_blocks(bot, { names: 'oak_log', radius: 'huge', count: null })
  assert.strictEqual(findBlocksCalls[2].maxDistance, 32)
  assert.strictEqual(findBlocksCalls[2].count, 16)
})

test('find_blocks with no matches returns empty arrays, never an error', async () => {
  const { bot } = blockSearchBot({ positions: [] })
  const res = await find_blocks(bot, { names: ['oak_log', 'birch_log'], radius: 8 })
  assert.deepStrictEqual(res, { blocks: [], unknown_names: [] })
})

test('find_blocks skips a found position whose block can no longer be read (unloaded mid-scan)', async () => {
  const { bot } = blockSearchBot({
    positions: [[3, 64, 0], [5, 64, 0]],
    blockAtImpl: (p) => (p.x === 3 ? { name: 'oak_log', type: 100 } : null),
  })
  const res = await find_blocks(bot, { names: 'oak_log' })
  assert.strictEqual(res.blocks.length, 1)
  assert.deepStrictEqual(res.blocks[0].position, { x: 3, y: 64, z: 0 })
})

// --- notable_blocks in get_world_state: ambient block awareness ---
// get_world_state is the agent's only ambient perception and is polled at
// 10 Hz by the safety loop, so this must be cheap and must never throw.

function notableStubBot({ positions = [], names = {}, registryExtra = {} } = {}) {
  const blocksByName = {
    oak_log: { id: 100, name: 'oak_log' },
    birch_log: { id: 101, name: 'birch_log' },
    crafting_table: { id: 102, name: 'crafting_table' },
    water: { id: 103, name: 'water' },
    iron_ore: { id: 104, name: 'iron_ore' },
    stone: { id: 1, name: 'stone' },
    dirt: { id: 2, name: 'dirt' },
    ...registryExtra,
  }
  const findBlocksCalls = []
  const bot = stubBot({}, {
    registry: { blocksByName },
    findBlocks: (opts) => {
      findBlocksCalls.push(opts)
      return positions.map(([x, y, z]) => new Vec3(x, y, z))
    },
    blockAt: (p) => {
      // Ground under the feet for distance_to_ground_below, plus the
      // caller-provided notable blocks.
      const key = `${p.x},${p.y},${p.z}`
      if (names[key]) return { name: names[key], type: (blocksByName[names[key]] || {}).id }
      if (p.y === 63) return { boundingBox: 'block', name: 'stone' }
      return { boundingBox: 'empty', name: 'air' }
    },
  })
  return { bot, findBlocksCalls }
}

test('get_world_state reports notable_blocks as name -> count within the ambient radius', () => {
  const { bot, findBlocksCalls } = notableStubBot({
    positions: [[3, 64, 0], [4, 64, 0], [5, 64, 0]],
    names: { '3,64,0': 'oak_log', '4,64,0': 'oak_log', '5,64,0': 'crafting_table' },
  })
  const state = get_world_state(bot)

  assert.deepStrictEqual(state.notable_blocks, { oak_log: 2, crafting_table: 1 })
  // Cheap scan: modest radius, capped match count.
  assert.strictEqual(findBlocksCalls.length, 1)
  assert.ok(findBlocksCalls[0].maxDistance <= 16)
  assert.ok(findBlocksCalls[0].count <= 128)
})

test('the notable matcher includes logs, ores, water and utility blocks but excludes stone and dirt', () => {
  const { bot, findBlocksCalls } = notableStubBot({})
  get_world_state(bot)

  const matching = findBlocksCalls[0].matching
  assert.strictEqual(typeof matching, 'function')
  assert.strictEqual(matching({ type: 100 }), true) // oak_log
  assert.strictEqual(matching({ type: 104 }), true) // iron_ore
  assert.strictEqual(matching({ type: 103 }), true) // water
  assert.strictEqual(matching({ type: 102 }), true) // crafting_table
  assert.strictEqual(matching({ type: 1 }), false) // stone: noise
  assert.strictEqual(matching({ type: 2 }), false) // dirt: noise
  assert.strictEqual(matching(null), false) // unloaded -> no throw
})

test('notable_blocks degrades to {} when the block scan throws, and the rest of the state survives', () => {
  const bot = stubBot({}, {
    registry: { blocksByName: { oak_log: { id: 100, name: 'oak_log' } } },
    findBlocks: () => { throw new Error('chunk not loaded') },
  })
  const state = get_world_state(bot)
  assert.deepStrictEqual(state.notable_blocks, {})
  assert.deepStrictEqual(state.position, { x: 0, y: 64, z: 0 })
  assert.strictEqual(state.health, 20)
})

test('notable_blocks is {} when the bot has no findBlocks/registry (never a throw)', () => {
  const state = get_world_state(stubBot({}))
  assert.deepStrictEqual(state.notable_blocks, {})
})

test('notable_blocks is cached briefly so the 10 Hz safety loop does not rescan every call', () => {
  const { bot, findBlocksCalls } = notableStubBot({
    positions: [[3, 64, 0]],
    names: { '3,64,0': 'oak_log' },
  })

  const first = get_world_state(bot)
  const second = get_world_state(bot)
  assert.deepStrictEqual(first.notable_blocks, { oak_log: 1 })
  assert.deepStrictEqual(second.notable_blocks, { oak_log: 1 })
  // Two back-to-back calls, ONE scan: the second is served from the cache.
  assert.strictEqual(findBlocksCalls.length, 1)

  // Staleness is bounded: once the TTL passes, the world is rescanned.
  const realNow = Date.now
  try {
    const t0 = realNow()
    Date.now = () => t0 + NOTABLE_CACHE_TTL_MS + 1
    get_world_state(bot)
    assert.strictEqual(findBlocksCalls.length, 2)
  } finally {
    Date.now = realNow
  }
})

test('the notable_blocks cache is per-bot, not global', () => {
  const a = notableStubBot({ positions: [[3, 64, 0]], names: { '3,64,0': 'oak_log' } })
  const b = notableStubBot({ positions: [[3, 64, 0]], names: { '3,64,0': 'water' } })

  assert.deepStrictEqual(get_world_state(a.bot).notable_blocks, { oak_log: 1 })
  assert.deepStrictEqual(get_world_state(b.bot).notable_blocks, { water: 1 })
  assert.strictEqual(a.findBlocksCalls.length, 1)
  assert.strictEqual(b.findBlocksCalls.length, 1)
})
