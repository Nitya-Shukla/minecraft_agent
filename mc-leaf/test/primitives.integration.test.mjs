// mc-leaf/test/primitives.integration.test.mjs
//
// These tests connect a REAL bot to the live Minecraft server (kicking any
// player already logged in under the same username) and mutate the world
// over RCON. Like the Python suite's `-m integration` marker, they must
// never run just because someone typed `node --test test/*.test.mjs`:
// opt in explicitly with MC_LEAF_INTEGRATION=1.
import { test as nodeTest } from 'node:test'
import assert from 'node:assert'
import { spawn } from 'node:child_process'

const SKIP = process.env.MC_LEAF_INTEGRATION === '1'
  ? false
  : 'connects a live bot to the Minecraft server; opt in with MC_LEAF_INTEGRATION=1'
const test = (name, fn) => nodeTest(name, { skip: SKIP }, fn)

function callLeaf(proc, id, method, params) {
  return new Promise((resolve) => {
    const onData = (buf) => {
      for (const line of buf.toString().split('\n')) {
        if (!line.trim()) continue
        const msg = JSON.parse(line)
        if (msg.id === id) {
          proc.stdout.off('data', onData)
          resolve(msg)
        }
      }
    }
    proc.stdout.on('data', onData)
    proc.stdin.write(JSON.stringify({ id, method, params }) + '\n')
  })
}

test('get_world_state returns position, health and the reflex-facing fields', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  const res = await callLeaf(proc, 1, 'get_world_state', {})
  assert.ok(res.result.position)
  assert.ok(typeof res.result.health === 'number')
  assert.ok(typeof res.result.food === 'number')
  assert.ok(Array.isArray(res.result.inventory))

  // Reflex trigger inputs (spec section 4). Raw facts only.
  assert.ok(typeof res.result.air === 'number')
  assert.ok(res.result.air >= 0 && res.result.air <= 20)
  assert.ok(typeof res.result.is_on_ground === 'boolean')
  assert.ok(typeof res.result.velocity_y === 'number')
  assert.ok(Array.isArray(res.result.nearby_hostiles))
  // A freshly spawned bot is standing on something: distance to ground must
  // be a small number, not the nothing-within-8-blocks sentinel (null).
  assert.ok(typeof res.result.distance_to_ground_below === 'number')
  assert.ok(
    res.result.distance_to_ground_below < 1,
    `expected a grounded bot, got distance_to_ground_below=${res.result.distance_to_ground_below}`
  )

  proc.kill()
})

test('abort is safe to call when nothing is in progress', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'abort', {})
  assert.deepStrictEqual(res.result, { aborted: true, was_active: false })

  // The bot is still fully functional afterwards.
  const state = await callLeaf(proc, 2, 'get_world_state', {})
  assert.ok(state.result.position)

  proc.kill()
})

test('abort preempts an in-flight move_to, which resolves promptly and honestly', async () => {
  // THE reflex-preemption scenario (spec section 4: "Reflex can seize control
  // mid-primitive at any tick"). This exercises two things end to end over
  // real stdio: (1) requests are handled concurrently, so the abort is
  // processed while move_to is still in flight rather than queueing behind
  // it; (2) the aborted move_to resolves quickly with arrived:false /
  // aborted:true instead of erroring or hanging until its own timeout.
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const before = await callLeaf(proc, 1, 'get_world_state', {})
  const startPos = before.result.position
  // Far enough that walking there takes many seconds.
  const target = { x: startPos.x + 60, y: startPos.y, z: startPos.z + 60 }

  const moveStarted = Date.now()
  const movePromise = callLeaf(proc, 2, 'move_to', target)

  // Let the walk get going, then abort mid-flight.
  await new Promise((r) => setTimeout(r, 2000))
  const abortRes = await callLeaf(proc, 3, 'abort', {})
  assert.strictEqual(abortRes.result.aborted, true)
  assert.strictEqual(
    abortRes.result.was_active,
    true,
    'expected abort to find an active pathfinder goal mid-move_to'
  )

  const moveRes = await movePromise
  const elapsed = Date.now() - moveStarted
  assert.ok(!moveRes.error, `aborted move_to must resolve, not error: ${moveRes.error}`)
  assert.strictEqual(moveRes.result.arrived, false)
  assert.strictEqual(moveRes.result.aborted, true)
  // "Promptly": it resolved because of the abort at ~2s, nowhere near the
  // time a 60,60 walk (or a client-side timeout) would take.
  assert.ok(elapsed < 6000, `aborted move_to took ${elapsed}ms to resolve`)

  // After the abort the bot accepts new movement (Reflex issuing its own).
  const back = await callLeaf(proc, 4, 'move_to', {
    x: startPos.x,
    y: startPos.y,
    z: startPos.z,
  })
  assert.ok(!back.error)

  proc.kill()
})

test('malformed input line does not crash the process, subsequent valid call still works', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  let exited = false
  proc.once('exit', () => { exited = true })

  // Send a malformed (non-JSON) line. A crashing implementation would blow up
  // here via an unhandled promise rejection and exit the process.
  proc.stdin.write('this is not valid json\n')

  // Give the process a moment to (not) crash before proceeding.
  await new Promise((r) => setTimeout(r, 500))
  assert.strictEqual(exited, false, 'process should not have exited after malformed input')
  assert.strictEqual(proc.exitCode, null, 'process should still be running after malformed input')

  // Confirm the process still responds correctly to a subsequent valid request.
  const res = await callLeaf(proc, 2, 'get_world_state', {})
  assert.ok(res.result.position)
  assert.ok(typeof res.result.health === 'number')

  assert.strictEqual(exited, false, 'process should still be alive after handling the valid call')

  proc.kill()
})

test('move_to walks the bot to a nearby coordinate', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  const before = await callLeaf(proc, 1, 'get_world_state', {})
  const startPos = before.result.position
  const target = {
    x: startPos.x + 3,
    y: startPos.y,
    z: startPos.z + 3,
  }
  const res = await callLeaf(proc, 2, 'move_to', target)
  assert.strictEqual(res.result.arrived, true)

  // Guard against the known mineflayer-pathfinder quirk where goto() can
  // resolve as "success" without the bot actually moving (e.g. an empty
  // path on the first computation). Assert the bot's position actually
  // changed by a meaningful distance, not just that `arrived` is truthy.
  const dx = res.result.position.x - startPos.x
  const dz = res.result.position.z - startPos.z
  const distanceMoved = Math.sqrt(dx * dx + dz * dz)
  assert.ok(
    distanceMoved >= 1,
    `expected bot to move at least 1 block, but moved ${distanceMoved.toFixed(3)} blocks ` +
      `(start=${JSON.stringify(startPos)}, end=${JSON.stringify(res.result.position)})`
  )

  proc.kill()
})

test('move_to reports arrived:false for an unreachable target (straight up, nothing to stand on)', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  const before = await callLeaf(proc, 1, 'get_world_state', {})
  const startPos = before.result.position
  // This is exactly the vertical-fallback target Reflex.tick() asks move_to
  // for when no threat_position is known (see mc_agent/reflex.py's
  // _flee_target and the "surface" action): straight up 3 blocks in open
  // air, with nothing to climb, no ladder/water column, and (on a freshly
  // spawned bot) no blocks in inventory to scaffold with. There is no
  // mineflayer-pathfinder move that reaches this goal, so goto() resolves
  // with an empty path and the bot never moves. Before the fix, move_to
  // reported {arrived: true} here regardless -- a silent lie. It must now
  // honestly report arrived:false.
  const target = { x: startPos.x, y: startPos.y + 3, z: startPos.z }
  const res = await callLeaf(proc, 2, 'move_to', target)
  assert.strictEqual(res.result.arrived, false)

  // Confirm the bot genuinely didn't move (within a small margin), i.e. this
  // isn't accidentally passing because of some unrelated real movement.
  const dx = res.result.position.x - startPos.x
  const dy = res.result.position.y - startPos.y
  const dz = res.result.position.z - startPos.z
  const distanceMoved = Math.sqrt(dx * dx + dy * dy + dz * dz)
  assert.ok(
    distanceMoved < 2,
    `expected bot to stay near its start position, but moved ${distanceMoved.toFixed(3)} blocks ` +
      `(start=${JSON.stringify(startPos)}, end=${JSON.stringify(res.result.position)})`
  )

  proc.kill()
})

test('mine digs the block underfoot and reports mined:true only if it actually broke', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const target = { x: Math.floor(p.x), y: Math.floor(p.y) - 1, z: Math.floor(p.z) }

  // `typeof mined === 'boolean'` (the old assertion) passed whether mine()
  // returned true or false, so it could catch neither a real dig failure nor a
  // regression of the post-dig verification. Assert the actual value, keyed on
  // whether a diggable block was actually present -- which mine() reports back
  // via `block`. NOTE: this suite runs against a persisted world (a documented
  // deferred gap), and this test digs the block underfoot exactly as the
  // original did, so both branches are reachable depending on world history.
  const res = await callLeaf(proc, 2, 'mine', target)
  if (res.result.block === 'air') {
    // Nothing to dig at that coordinate: mine() must say so rather than
    // reporting a success it did not achieve.
    assert.strictEqual(res.result.mined, false)
  } else {
    // A real, diggable block was there, so the dig must have genuinely broken
    // it -- and mine() must confirm that against the post-dig world rather
    // than trusting bot.dig()'s promise resolving.
    assert.strictEqual(
      res.result.mined,
      true,
      `expected the block underfoot to be mined, got ${JSON.stringify(res.result)}`
    )

    // Independent confirmation that the block really is gone rather than mine()
    // just claiming so: mining the same coordinate again must now hit the
    // "nothing to dig" path and honestly report mined:false / air.
    const again = await callLeaf(proc, 3, 'mine', target)
    assert.strictEqual(again.result.mined, false)
    assert.strictEqual(again.result.block, 'air')
  }

  proc.kill()
})

test('place returns placed:false when the item is not held', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const res = await callLeaf(proc, 2, 'place', { x: p.x + 1, y: p.y, z: p.z, item: 'dirt' })
  assert.strictEqual(res.result.placed, false)

  proc.kill()
})

test('craft returns crafted:false with a reason when no recipe is satisfiable', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'craft', { item: 'diamond_pickaxe', count: 1 })
  assert.strictEqual(res.result.crafted, false)
  assert.strictEqual(res.result.count, 0)
  // Honest craft (review issue 7): a failure must say why, so the Director's
  // observation carries something the planner can react to.
  assert.ok(typeof res.result.reason === 'string' && res.result.reason.length > 0)

  proc.kill()
})

test('craft never echoes the requested count back for an unknown item', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'craft', { item: 'not_a_real_item', count: 64 })
  assert.deepStrictEqual(res.result, { crafted: false, count: 0, reason: 'unknown_item' })

  proc.kill()
})

test('eat returns ate:false when no food is held', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'eat', {})
  assert.strictEqual(res.result.ate, false)
  assert.strictEqual(res.result.item, null)

  proc.kill()
})

// --- block perception: find_blocks + notable_blocks ---
//
// These need a LIVE world: real chunk sections, real palette data, real
// distances. Deterministic world state is arranged over RCON (same server
// contract as mc-agent's Python integration suite: enable-rcon=true, port
// 25575, password "test").

import net from 'node:net'

const RCON_HOST = '127.0.0.1'
const RCON_PORT = 25575
const RCON_PASSWORD = 'test'

// Minimal RCON client (Source RCON framing: int32 LE length, id, type,
// NUL-terminated ASCII body, trailing NUL). Enough for setblock/cleanup.
function rconFrame(id, type, body) {
  const bodyBuf = Buffer.from(body, 'utf8')
  const buf = Buffer.alloc(14 + bodyBuf.length)
  buf.writeInt32LE(10 + bodyBuf.length, 0)
  buf.writeInt32LE(id, 4)
  buf.writeInt32LE(type, 8)
  bodyBuf.copy(buf, 12)
  return buf
}

function rconCommands(commands) {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({ host: RCON_HOST, port: RCON_PORT })
    socket.setTimeout(5000, () => { socket.destroy(); reject(new Error('rcon timeout')) })
    socket.on('error', reject)

    let buffer = Buffer.alloc(0)
    let nextId = 1
    let pendingIndex = -1 // -1: waiting for auth response
    const responses = []

    const sendNext = () => {
      pendingIndex += 1
      if (pendingIndex >= commands.length) {
        socket.end()
        resolve(responses)
        return
      }
      socket.write(rconFrame(++nextId, 2, commands[pendingIndex]))
    }

    socket.on('connect', () => socket.write(rconFrame(nextId, 3, RCON_PASSWORD)))
    socket.on('data', (chunk) => {
      buffer = Buffer.concat([buffer, chunk])
      while (buffer.length >= 4) {
        const size = buffer.readInt32LE(0)
        if (buffer.length < 4 + size) break
        const id = buffer.readInt32LE(4)
        const body = buffer.toString('utf8', 12, 4 + size - 2)
        buffer = buffer.subarray(4 + size)
        if (pendingIndex === -1) {
          if (id === -1) { socket.destroy(); reject(new Error('rcon auth failed')); return }
          sendNext()
        } else {
          responses.push(body)
          sendNext()
        }
      }
    })
  })
}

test('find_blocks locates real placed logs, nearest-first, with true feet distances', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const fx = Math.floor(p.x)
  const fy = Math.floor(p.y)
  const fz = Math.floor(p.z)

  // Two oak logs at known offsets: one near, one farther. Placed at feet
  // level next to the bot, so both are inside loaded chunks and unobstructed.
  const near = { x: fx + 3, y: fy + 1, z: fz }
  const far = { x: fx + 9, y: fy + 1, z: fz + 4 }
  await rconCommands([
    `setblock ${near.x} ${near.y} ${near.z} minecraft:oak_log`,
    `setblock ${far.x} ${far.y} ${far.z} minecraft:oak_log`,
  ])
  // Let the block-change packets reach the client's world model.
  await new Promise((r) => setTimeout(r, 1500))

  try {
    const res = await callLeaf(proc, 2, 'find_blocks', {
      names: ['oak_log', 'birch_log'],
      radius: 32,
      count: 32,
    })
    assert.ok(!res.error, `find_blocks errored: ${res.error}`)
    assert.deepStrictEqual(res.result.unknown_names, [])

    const blocks = res.result.blocks
    // The world may contain NATURAL logs too, so assert membership and
    // ordering rather than an exact set.
    const found = (t) =>
      blocks.find((b) => b.position.x === t.x && b.position.y === t.y && b.position.z === t.z)
    const nearHit = found(near)
    const farHit = found(far)
    assert.ok(nearHit, `placed near log not found in ${JSON.stringify(blocks)}`)
    assert.ok(farHit, `placed far log not found in ${JSON.stringify(blocks)}`)
    assert.strictEqual(nearHit.name, 'oak_log')

    // Distances are measured from the bot's actual feet to the block's
    // integer corner (the coordinate you would pass back to mine/move_to).
    const expectNear = Math.hypot(near.x - p.x, near.y - p.y, near.z - p.z)
    const expectFar = Math.hypot(far.x - p.x, far.y - p.y, far.z - p.z)
    assert.ok(Math.abs(nearHit.distance - expectNear) < 0.1,
      `near distance ${nearHit.distance} !~ ${expectNear}`)
    assert.ok(Math.abs(farHit.distance - expectFar) < 0.1,
      `far distance ${farHit.distance} !~ ${expectFar}`)

    // Nearest-first over the WHOLE result, natural logs included.
    for (let i = 1; i < blocks.length; i++) {
      assert.ok(blocks[i - 1].distance <= blocks[i].distance,
        `result not sorted nearest-first at index ${i}: ${JSON.stringify(blocks)}`)
    }
    assert.ok(nearHit.distance < farHit.distance)
  } finally {
    await rconCommands([
      `setblock ${near.x} ${near.y} ${near.z} minecraft:air`,
      `setblock ${far.x} ${far.y} ${far.z} minecraft:air`,
    ])
    proc.kill()
  }
})

test('find_blocks reports unknown names live without erroring, alongside real matches', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'find_blocks', {
    names: ['oak_log', 'zzz_not_a_real_block'],
    radius: 16,
  })
  assert.ok(!res.error, `find_blocks errored: ${res.error}`)
  assert.deepStrictEqual(res.result.unknown_names, ['zzz_not_a_real_block'])
  assert.ok(Array.isArray(res.result.blocks))

  proc.kill()
})

test('get_world_state notable_blocks counts a real placed crafting table within 16 blocks', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const table = { x: Math.floor(p.x) + 3, y: Math.floor(p.y) + 1, z: Math.floor(p.z) + 2 }
  await rconCommands([`setblock ${table.x} ${table.y} ${table.z} minecraft:crafting_table`])
  // Wait past both the block-update packet AND the notable_blocks cache TTL
  // (500ms) so the next get_world_state performs a fresh scan.
  await new Promise((r) => setTimeout(r, 1500))

  try {
    const res = await callLeaf(proc, 2, 'get_world_state', {})
    const notable = res.result.notable_blocks
    assert.ok(notable && typeof notable === 'object', 'notable_blocks missing from get_world_state')
    assert.ok(
      notable.crafting_table >= 1,
      `expected crafting_table >= 1 in notable_blocks, got ${JSON.stringify(notable)}`
    )
    // Curated list only: ground filler must never appear.
    assert.strictEqual(notable.stone, undefined)
    assert.strictEqual(notable.dirt, undefined)
    assert.strictEqual(notable.grass_block, undefined)
  } finally {
    await rconCommands([`setblock ${table.x} ${table.y} ${table.z} minecraft:air`])
    proc.kill()
  }
})

test('notable_blocks keeps get_world_state fast enough for the 10 Hz safety loop', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  // Warm-up call (first scan also warms mineflayer's own caches).
  await callLeaf(proc, 1, 'get_world_state', {})

  // Simulate the safety loop: 30 polls at 10 Hz. With the 500ms cache TTL,
  // roughly 1 in 5 of these pays for a fresh scan; every call, hit or miss,
  // must come back well inside the 100ms poll budget.
  const durations = []
  for (let i = 0; i < 30; i++) {
    const t0 = Date.now()
    const res = await callLeaf(proc, 100 + i, 'get_world_state', {})
    durations.push(Date.now() - t0)
    assert.ok(!res.error)
    await new Promise((r) => setTimeout(r, 100))
  }
  durations.sort((a, b) => a - b)
  const median = durations[Math.floor(durations.length / 2)]
  const max = durations[durations.length - 1]
  console.log(`get_world_state with notable_blocks: median ${median}ms, max ${max}ms over 30 calls`)
  assert.ok(median < 50, `median get_world_state took ${median}ms, too slow for a 10 Hz loop`)
  assert.ok(max < 100, `worst get_world_state took ${max}ms, would starve a 10 Hz loop`)

  proc.kill()
})

test('craft makes a wooden pickaxe from a REAL placed crafting table (the live failure case)', async () => {
  // Regression for a live failure: planks and sticks in inventory, a
  // crafting table placed adjacent to the bot, and every craft attempt
  // failed behind the old merged "no_satisfiable_recipe_or_no_crafting_
  // table_in_reach" reason. This drives the full path against the real
  // server: real recipesFor filtering, real findBlock, real window clicks.
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const fx = Math.floor(p.x)
  const fy = Math.floor(p.y)
  const fz = Math.floor(p.z)
  // Adjacent at head height, like the live run that failed.
  const tablePos = { x: fx + 1, y: fy + 1, z: fz }

  await rconCommands([
    'clear mc_agent',
    `setblock ${tablePos.x} ${tablePos.y} ${tablePos.z} minecraft:crafting_table`,
    'give mc_agent minecraft:oak_planks 3',
    'give mc_agent minecraft:stick 2',
  ])
  // Let the block-change and inventory packets reach the client.
  await new Promise((r) => setTimeout(r, 1500))

  try {
    const res = await callLeaf(proc, 2, 'craft', { item: 'wooden_pickaxe', count: 1 })
    assert.ok(!res.error, `craft errored: ${res.error}`)
    assert.strictEqual(res.result.crafted, true,
      `craft failed against a real adjacent table: ${JSON.stringify(res.result)}`)
    assert.strictEqual(res.result.count, 1)

    // The pickaxe is really in the inventory and the ingredients are gone.
    const after = await callLeaf(proc, 3, 'get_world_state', {})
    const inv = after.result.inventory
    assert.ok(inv.some((i) => i.name === 'wooden_pickaxe'),
      `no wooden_pickaxe in inventory: ${JSON.stringify(inv)}`)
    assert.ok(!inv.some((i) => i.name === 'oak_planks' || i.name === 'stick'),
      `ingredients not consumed: ${JSON.stringify(inv)}`)
  } finally {
    await rconCommands([
      `setblock ${tablePos.x} ${tablePos.y} ${tablePos.z} minecraft:air`,
      'clear mc_agent',
    ])
    proc.kill()
  }
})

test('craft failure diagnostics are honest against the real server: table found, ingredients blamed', async () => {
  // The counterpart of the regression above: with the table in reach but an
  // empty inventory, the failure must blame the INGREDIENTS and report the
  // table it found -- never the old merged reason.
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const tablePos = { x: Math.floor(p.x) + 1, y: Math.floor(p.y) + 1, z: Math.floor(p.z) }

  await rconCommands([
    'clear mc_agent',
    `setblock ${tablePos.x} ${tablePos.y} ${tablePos.z} minecraft:crafting_table`,
  ])
  await new Promise((r) => setTimeout(r, 1500))

  try {
    const res = await callLeaf(proc, 2, 'craft', { item: 'wooden_pickaxe', count: 1 })
    assert.ok(!res.error, `craft errored: ${res.error}`)
    assert.strictEqual(res.result.crafted, false)
    assert.strictEqual(res.result.reason, 'missing_ingredients')
    assert.deepStrictEqual(res.result.crafting_table.position, tablePos)
    assert.ok(res.result.missing.length >= 1)
  } finally {
    await rconCommands([
      `setblock ${tablePos.x} ${tablePos.y} ${tablePos.z} minecraft:air`,
      'clear mc_agent',
    ])
    proc.kill()
  }
})

test('MC_USERNAME reaches the live login: the daemon announces ready with that name', async () => {
  // Regression for the phantom-config bug: the daemon used to ignore
  // MC_HOST/MC_PORT/MC_USERNAME entirely (only the plugin's test fake
  // honoured them), so anyone following the docs silently connected as
  // mc_agent on 25565. This logs a REAL bot in under a distinct throwaway
  // username -- never mc_agent, so it cannot kick the shared production bot
  // -- on a private temp socket, and reads the daemon's ready push, whose
  // username comes from the server-confirmed login.
  const os = await import('node:os')
  const fs = await import('node:fs')
  const path = await import('node:path')
  const net = await import('node:net')
  const readline = await import('node:readline')

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'mcleaf-user-'))
  const socketPath = path.join(tmp, 'user.sock')
  const proc = spawn('node', ['index.mjs', '--socket', socketPath], {
    cwd: import.meta.dirname + '/..',
    env: { ...process.env, MC_USERNAME: 'mc_agent_envit' },
  })
  try {
    // Wait for the socket to appear (bound before login), then for ready.
    const deadline = Date.now() + 15000
    while (!fs.existsSync(socketPath) && Date.now() < deadline)
      await new Promise((r) => setTimeout(r, 50))
    assert.ok(fs.existsSync(socketPath), 'daemon never bound its socket')

    const ready = await new Promise((resolve, reject) => {
      const sock = net.connect(socketPath)
      sock.on('error', reject)
      readline.createInterface({ input: sock }).on('line', (line) => {
        const msg = JSON.parse(line)
        if (msg.event === 'ready') { sock.destroy(); resolve(msg) }
      })
      setTimeout(() => { sock.destroy(); reject(new Error('no ready push')) }, 20000)
    })
    assert.strictEqual(ready.username, 'mc_agent_envit')
  } finally {
    proc.kill()
  }
})
