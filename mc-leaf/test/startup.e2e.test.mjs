// mc-leaf/test/startup.e2e.test.mjs
//
// End-to-end startup tests against the REAL entrypoint (`node index.mjs
// --socket ...`), with a dummy TCP server standing in for Minecraft. No fake
// reimplements any daemon behaviour: the child runs the production wiring
// and the assertions observe it from the outside.
//
// Never touches a live Minecraft server or the production socket: the dummy
// listens on an ephemeral 127.0.0.1 port and every socket path lives in a
// fresh tmpdir.
import { test } from 'node:test'
import assert from 'node:assert'
import { spawn } from 'node:child_process'
import net from 'node:net'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const leafDir = path.dirname(path.dirname(fileURLToPath(import.meta.url)))
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'mcleaf-e2e-'))

// A dummy "Minecraft server" that counts inbound connections.
function dummyMinecraft() {
  return new Promise((resolve) => {
    const conns = []
    const server = net.createServer((sock) => {
      server.connections += 1
      conns.push(sock)
      sock.on('error', () => {})
    })
    server.connections = 0
    server.listen(0, '127.0.0.1', () =>
      resolve({
        port: server.address().port,
        server,
        stop: () => {
          for (const s of conns) s.destroy()
          return new Promise((r) => server.close(r))
        },
      })
    )
  })
}

function spawnLeaf(socketPath, mcPort, username) {
  const child = spawn(process.execPath, ['index.mjs', '--socket', socketPath], {
    cwd: leafDir,
    env: {
      ...process.env,
      MC_HOST: '127.0.0.1',
      MC_PORT: String(mcPort),
      MC_USERNAME: username,
      MC_LEAF_SOCKET: '',
    },
    stdio: ['ignore', 'ignore', 'pipe'],
  })
  child.stderrText = ''
  child.stderr.on('data', (d) => { child.stderrText += d })
  return child
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

test('MC_HOST/MC_PORT in the daemon environment reach the real Minecraft connection', async () => {
  // The child must dial OUR ephemeral port, not the hardcoded 25565: this is
  // the env -> createBot wire, end to end through the production entrypoint.
  const mc = await dummyMinecraft()
  const socketPath = path.join(tmpDir, 'env.sock')
  const child = spawnLeaf(socketPath, mc.port, 'env_probe')
  try {
    const deadline = Date.now() + 15000
    while (mc.server.connections === 0 && Date.now() < deadline) await sleep(25)
    assert.ok(mc.server.connections > 0,
      `the daemon never dialed MC_HOST:MC_PORT (stderr: ${JSON.stringify(child.stderrText)})`)
  } finally {
    child.kill('SIGKILL')
    await mc.stop()
  }
})

test('a spawn-race loser exits without EVER dialing Minecraft (no duplicate login to kick the winner)', async () => {
  // The socket path is already owned by a live listener (the race winner).
  // A correct loser binds first, loses, and exits non-zero having never
  // opened a Minecraft connection. The old bot-then-bind order would dial
  // the dummy before discovering the socket is taken -- and in production
  // that duplicate-username login kicks the winner's freshly-joined bot.
  const socketPath = path.join(tmpDir, 'race.sock')
  const winner = net.createServer((sock) => sock.on('error', () => {}))
  await new Promise((r) => winner.listen(socketPath, r))

  const mc = await dummyMinecraft()
  const child = spawnLeaf(socketPath, mc.port, 'race_probe')
  try {
    const exitCode = await new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error(
        `loser did not exit (stderr: ${JSON.stringify(child.stderrText)})`)), 15000)
      child.once('exit', (code) => { clearTimeout(t); resolve(code) })
    })
    assert.strictEqual(exitCode, 1, `loser must refuse loudly (stderr: ${JSON.stringify(child.stderrText)})`)
    assert.match(child.stderrText, /in use|already/i)
    await sleep(300) // grace: an in-flight TCP connect to localhost would have landed by now
    assert.strictEqual(mc.server.connections, 0,
      'the loser opened a Minecraft connection before losing the socket race')
  } finally {
    child.kill('SIGKILL')
    await mc.stop()
    await new Promise((r) => winner.close(r))
  }
})
