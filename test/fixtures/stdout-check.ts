/**
 * Standalone fixture for test/main.test.ts's "nothing writes to stdout"
 * check. Deliberately NOT a `*.test.ts` file (it is run as a plain child
 * process, not picked up by `node --test`'s own glob) -- `node --test`'s
 * own TAP/spec reporter itself writes to stdout as tests complete, so
 * monkey-patching `process.stdout.write` *inside* a running test would
 * also capture the harness's own reporting, not just the code under test.
 * Running the exact same failed-then-succeeded `buildRuntime` scenario in
 * a bare child process with no test-runner reporter attached is the only
 * way to observe only what this codebase's own code writes to stdout.
 */
import { EventEmitter } from 'node:events'
import type { Bot } from 'mineflayer'
import { buildRuntime } from '../../src/main.ts'
import type { ChatServerHandle } from '../../src/chat/server.ts'

class FakeBot extends EventEmitter {
  pathfinder: { goal: unknown; setGoal: (g: unknown) => void } = { goal: null, setGoal: () => {} }
  stopDigging(): void {}
}

let attempts = 0
function connect(): Bot {
  const bot = new FakeBot()
  const shouldFail = attempts < 2 // fail twice, then succeed on the third attempt
  attempts += 1
  setImmediate(() => {
    if (shouldFail) bot.emit('error', new Error('connection refused'))
    else bot.emit('spawn')
  })
  return bot as unknown as Bot
}

let chatCalls = 0
async function startChat(): Promise<ChatServerHandle> {
  chatCalls += 1
  return { close: async () => {} }
}

async function main(): Promise<void> {
  await buildRuntime({
    connect,
    startChat,
    socketPath: 'unused-in-this-fixture',
    backoff: { initialMs: 1, maxMs: 2, factor: 2 },
  })

  const deadline = Date.now() + 2000
  while (chatCalls === 0) {
    if (Date.now() > deadline) throw new Error('timed out waiting for the simulated connection to succeed')
    await new Promise<void>((resolve) => setImmediate(resolve))
  }
  process.exit(0)
}

main().catch((err) => {
  console.error(err)
  process.exit(1)
})
