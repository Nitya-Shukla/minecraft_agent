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

test('get_world_state returns position and health', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  const res = await callLeaf(proc, 1, 'get_world_state', {})
  assert.ok(res.result.position)
  assert.ok(typeof res.result.health === 'number')
  assert.ok(typeof res.result.food === 'number')
  assert.ok(Array.isArray(res.result.inventory))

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

test('mine digs the block underfoot', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const res = await callLeaf(proc, 2, 'mine', { x: p.x, y: p.y - 1, z: p.z })
  assert.strictEqual(typeof res.result.mined, 'boolean')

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

test('craft returns crafted:false when no recipe is satisfiable', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'craft', { item: 'diamond_pickaxe', count: 1 })
  assert.strictEqual(res.result.crafted, false)
  assert.strictEqual(res.result.count, 0)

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
