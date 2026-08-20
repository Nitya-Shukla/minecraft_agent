// mc-leaf/test/bot.unit.test.mjs
//
// The MC_HOST / MC_PORT / MC_USERNAME contract: the Hermes plugin sets these
// three env vars when it spawns the daemon (adapter.py), and the docs tell
// users to configure them. These tests exercise the REAL wiring -- that the
// env actually reaches the options handed to mineflayer's createBot -- via a
// recording spy injected in createBot's place. The spy records; it does not
// reimplement any behaviour, so it cannot hide a missing wire the way a
// fake daemon can.
import { test } from 'node:test'
import assert from 'node:assert'
import { EventEmitter } from 'node:events'
import { makeBot, resolveBotOptions } from '../bot.mjs'

function spyCreateBot() {
  const fn = (opts) => {
    fn.calls.push(opts)
    const bot = new EventEmitter()
    bot.loadPlugin = () => {}
    bot.pathfinder = { setMovements: () => {} }
    return bot
  }
  fn.calls = []
  return fn
}

// Run fn with process.env.MC_* temporarily replaced, restoring afterwards.
function withEnv(vars, fn) {
  const keys = ['MC_HOST', 'MC_PORT', 'MC_USERNAME']
  const saved = {}
  for (const k of keys) {
    saved[k] = process.env[k]
    delete process.env[k]
  }
  Object.assign(process.env, vars)
  try {
    return fn()
  } finally {
    for (const k of keys) {
      if (saved[k] === undefined) delete process.env[k]
      else process.env[k] = saved[k]
    }
  }
}

test('resolveBotOptions defaults to 127.0.0.1:25565 as mc_agent when nothing is set', () => {
  assert.deepStrictEqual(resolveBotOptions({}), {
    host: '127.0.0.1',
    port: 25565,
    username: 'mc_agent',
  })
})

test('resolveBotOptions reads MC_HOST, MC_PORT and MC_USERNAME', () => {
  assert.deepStrictEqual(
    resolveBotOptions({ MC_HOST: 'mc.example.net', MC_PORT: '25570', MC_USERNAME: 'other_bot' }),
    { host: 'mc.example.net', port: 25570, username: 'other_bot' }
  )
})

test('a non-numeric MC_PORT falls back to 25565, never NaN', () => {
  for (const bad of ['banana', '256a65', '', '  ', '25.5']) {
    const { port } = resolveBotOptions({ MC_PORT: bad })
    assert.strictEqual(port, 25565, `MC_PORT=${JSON.stringify(bad)} must fall back`)
  }
})

test('makeBot() with no explicit options passes the env-derived host/port/username to createBot', () => {
  // index.mjs calls makeBot() bare in both stdio and daemon mode; this is
  // the exact path a user's MC_* env travels to reach the Minecraft login.
  const createBotFn = spyCreateBot()
  withEnv({ MC_HOST: '10.1.2.3', MC_PORT: '30000', MC_USERNAME: 'steve_ci' }, () => {
    makeBot({ createBotFn })
  })
  assert.strictEqual(createBotFn.calls.length, 1)
  const opts = createBotFn.calls[0]
  assert.strictEqual(opts.host, '10.1.2.3')
  assert.strictEqual(opts.port, 30000)
  assert.strictEqual(opts.username, 'steve_ci')
})

test('makeBot() with no env falls back to the historical defaults', () => {
  const createBotFn = spyCreateBot()
  withEnv({}, () => {
    makeBot({ createBotFn })
  })
  const opts = createBotFn.calls[0]
  assert.strictEqual(opts.host, '127.0.0.1')
  assert.strictEqual(opts.port, 25565)
  assert.strictEqual(opts.username, 'mc_agent')
})

test('explicit makeBot options win over the env', () => {
  const createBotFn = spyCreateBot()
  withEnv({ MC_HOST: 'ignored.example', MC_PORT: '1', MC_USERNAME: 'ignored' }, () => {
    makeBot({ host: 'given.example', port: 4242, username: 'given_bot', createBotFn })
  })
  const opts = createBotFn.calls[0]
  assert.strictEqual(opts.host, 'given.example')
  assert.strictEqual(opts.port, 4242)
  assert.strictEqual(opts.username, 'given_bot')
})
