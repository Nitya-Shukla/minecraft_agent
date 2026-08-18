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
