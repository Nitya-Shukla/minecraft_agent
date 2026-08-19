// mc-leaf/test/primitives.integration.test.mjs
import { test } from 'node:test'
import assert from 'node:assert'
import { spawn } from 'node:child_process'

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
