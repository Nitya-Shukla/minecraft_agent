import { test } from 'node:test'
import assert from 'node:assert/strict'
import { z } from 'zod'
import minecraftData from 'minecraft-data'
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { InMemoryTransport } from '@modelcontextprotocol/sdk/inMemory.js'
import { buildServer, serveStdio } from '../../src/mcp/server.ts'
import { ALL_TOOLS } from '../../src/mcp/tools/index.ts'
import type { ToolDef, ToolContext } from '../../src/mcp/tools/index.ts'

const registry = minecraftData('1.21.4')

/**
 * Same minimal, per-test-overridable fake bot shape as
 * test/mcp/tools.test.ts -- real registry data, hand-built stand-ins for
 * whatever field a given handler under test actually reads.
 */
function mergeByDescriptor<T extends object>(defaults: T, overrides: object | undefined): T {
  return Object.defineProperties({ ...defaults }, Object.getOwnPropertyDescriptors(overrides ?? {})) as T
}

function fakeCtx(overrides: any = {}): ToolContext {
  const bot = mergeByDescriptor(
    {
      registry,
      entity: { position: { x: 0, y: 64, z: 0 }, onGround: true, velocity: { y: 0 } },
      health: 20,
      food: 20,
      oxygenLevel: 20,
      inventory: { items: () => [] },
      entities: {},
      blockAt: () => null,
      findBlocks: () => [],
      pathfinder: {
        goal: null,
        isMoving: () => false,
        goto: async () => {},
        setGoal: () => {},
      },
      stopDigging: () => {},
    },
    overrides.bot
  )
  const reflex = mergeByDescriptor({ recentEvents: () => [] }, overrides.reflex)
  return { bot, reflex } as unknown as ToolContext
}

/**
 * Connects a real SDK `Client` to `server` over an in-memory transport
 * pair and runs the initialize handshake. This drives `buildServer`
 * through the *actual* MCP request/response machinery (schema wrapping,
 * JSON-RPC id correlation, result validation) rather than reaching into
 * the `Server`'s private request-handler map -- `setRequestHandler`
 * doesn't expose a way to invoke a registered handler directly, and
 * going through a real client is also what proves a thrown/rejected
 * handler surfaces as a normal resolved `isError` response rather than a
 * rejected `callTool()` promise.
 */
async function connectedClient(server: Awaited<ReturnType<typeof buildServer>>) {
  const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair()
  const client = new Client({ name: 'test-client', version: '1.0.0' })
  await Promise.all([client.connect(clientTransport), server.connect(serverTransport)])
  return client
}

function fakeTool(name: string, handler: ToolDef<any>['handler']): ToolDef<any> {
  return { name, description: `fake tool ${name}`, schema: z.object({}), handler }
}

// --- tools/list ---------------------------------------------------------

test('tools/list returns exactly the ten real tools from ALL_TOOLS', async () => {
  const server = buildServer(fakeCtx())
  const client = await connectedClient(server)

  const { tools } = await client.listTools()

  assert.equal(tools.length, 10)
  assert.deepEqual(
    new Set(tools.map((t) => t.name)),
    new Set(ALL_TOOLS.map((t) => t.name))
  )
  for (const listed of tools) {
    const real = ALL_TOOLS.find((t) => t.name === listed.name)
    assert.ok(real, `${listed.name} is not in ALL_TOOLS`)
    assert.equal(listed.description, real!.description)
    assert.ok(listed.inputSchema, `${listed.name} has no inputSchema`)
    assert.equal(listed.inputSchema.type, 'object')
  }
})

// --- unknown tool ---------------------------------------------------------

test('calling an unknown tool name resolves with isError, not a rejection', async () => {
  const server = buildServer(fakeCtx())
  const client = await connectedClient(server)

  const result = await client.callTool({ name: 'not_a_real_tool', arguments: {} })

  assert.equal(result.isError, true)
  const content = result.content as Array<{ type: string; text: string }>
  assert.equal(content[0]?.type, 'text')
  assert.match(content[0]!.text, /not_a_real_tool/)
})

// --- bad arguments ---------------------------------------------------------

test('calling move_to without z fails schema validation with a readable message', async () => {
  const server = buildServer(fakeCtx())
  const client = await connectedClient(server)

  const result = await client.callTool({ name: 'move_to', arguments: { x: 1, y: 2 } })

  assert.equal(result.isError, true)
  const content = result.content as Array<{ type: string; text: string }>
  assert.match(content[0]!.text, /move_to/)
  assert.match(content[0]!.text, /z/)
})

// --- internal throw never reaches the caller as an exception -------------

test('a handler that throws synchronously survives as isError, never propagates', async () => {
  const throwingTool = fakeTool('throws_sync', () => {
    throw new Error('synchronous boom')
  })
  const server = buildServer(fakeCtx(), [throwingTool])
  const client = await connectedClient(server)

  const result = await client.callTool({ name: 'throws_sync', arguments: {} })

  assert.equal(result.isError, true)
  const content = result.content as Array<{ type: string; text: string }>
  assert.match(content[0]!.text, /synchronous boom/)
})

test('a handler that rejects survives as isError, never propagates', async () => {
  const rejectingTool = fakeTool('rejects', async () => {
    throw new Error('async boom')
  })
  const server = buildServer(fakeCtx(), [rejectingTool])
  const client = await connectedClient(server)

  const result = await client.callTool({ name: 'rejects', arguments: {} })

  assert.equal(result.isError, true)
  const content = result.content as Array<{ type: string; text: string }>
  assert.match(content[0]!.text, /async boom/)
})

// --- concurrency: a slow tool does not block a concurrent fast one --------

test('a slow tool call does not prevent a concurrent fast tool call from completing first', async () => {
  const order: string[] = []
  let releaseSlow: () => void = () => {}
  const slowGate = new Promise<void>((resolve) => {
    releaseSlow = resolve
  })

  // The slow tool `await`s a promise it does not control the timing of --
  // exactly what a real 60s `move_to` looks like from the dispatcher's
  // point of view: control returns to the event loop while it's pending.
  // If this handler instead did synchronous blocking work (a `while`
  // loop, a busy-wait) for the same duration, the single JS thread would
  // never get to service the fast tool's request until the loop
  // finished, `order` would come out `['slow', 'fast']`, and the
  // assertion below would fail. That's the regression this test exists
  // to catch.
  const slowTool = fakeTool('slow', async () => {
    await slowGate
    order.push('slow')
    return { done: true }
  })
  const fastTool = fakeTool('fast', async () => {
    order.push('fast')
    return { done: true }
  })

  const server = buildServer(fakeCtx(), [slowTool, fastTool])
  const client = await connectedClient(server)

  const slowPromise = client.callTool({ name: 'slow', arguments: {} })
  const fastResult = await client.callTool({ name: 'fast', arguments: {} })

  // The fast call resolved already; the slow one is still pending on its
  // gate. Prove it genuinely finished first, not just "eventually".
  assert.deepEqual(order, ['fast'])
  assert.equal(fastResult.isError, undefined)

  releaseSlow()
  const slowResult = await slowPromise
  assert.deepEqual(order, ['fast', 'slow'])
  assert.equal(slowResult.isError, undefined)
})

// --- a successful call to a real tool -------------------------------------

test('a successful call to a real tool (get_status) returns the handler result as JSON text, no isError', async () => {
  const ctx = fakeCtx({
    bot: { health: 17, food: 12, entity: { position: { x: 3, y: 65, z: -2 }, onGround: true, velocity: { y: 0 } } },
    reflex: { recentEvents: () => [{ type: 'lowHpCombat' }] },
  })
  const server = buildServer(ctx)
  const client = await connectedClient(server)

  const result = await client.callTool({ name: 'get_status', arguments: {} })

  assert.notEqual(result.isError, true)
  const content = result.content as Array<{ type: string; text: string }>
  assert.equal(content[0]?.type, 'text')
  const parsed = JSON.parse(content[0]!.text)
  assert.equal(parsed.health, 17)
  assert.equal(parsed.food, 12)
  assert.deepEqual(parsed.position, { x: 3, y: 65, z: -2 })
  assert.deepEqual(parsed.recentEvents, [{ type: 'lowHpCombat' }])
})

test('a successful call to abort returns the handler result as JSON text, no isError', async () => {
  let setGoalCalledWith: unknown = 'not called'
  const ctx = fakeCtx({
    bot: {
      pathfinder: {
        goal: { some: 'goal' },
        isMoving: () => true,
        goto: async () => {},
        setGoal: (g: unknown) => {
          setGoalCalledWith = g
        },
      },
    },
  })
  const server = buildServer(ctx)
  const client = await connectedClient(server)

  const result = await client.callTool({ name: 'abort', arguments: {} })

  assert.notEqual(result.isError, true)
  const content = result.content as Array<{ type: string; text: string }>
  const parsed = JSON.parse(content[0]!.text)
  assert.equal(parsed.aborted, true)
  assert.equal(setGoalCalledWith, null)
})

// --- a handler resolving to `undefined` --------------------------------
//
// `ToolDef.handler` is typed `Promise<unknown>`, which legally permits
// `undefined`. `JSON.stringify(undefined)` returns the runtime value
// `undefined`, not the string `"undefined"` -- so an unguarded `ok()`
// would build `{content: [{type: 'text', text: undefined}]}`, which fails
// the SDK's own `CallToolResultSchema` re-validation (done outside this
// module's try/catch) and surfaces as a rejected `callTool()` promise,
// not an `isError` result. This drives that exact case through the real
// client/server pipeline to prove it now resolves cleanly instead.

test('a handler that resolves to undefined survives as valid JSON text, not a rejection', async () => {
  const undefinedTool = fakeTool('returns_undefined', async () => undefined)
  const server = buildServer(fakeCtx(), [undefinedTool])
  const client = await connectedClient(server)

  const result = await client.callTool({ name: 'returns_undefined', arguments: {} })

  assert.ok(!result.isError, 'expected a successful result, not isError')
  const content = result.content as Array<{ type: string; text: string }>
  assert.equal(content[0]?.type, 'text')
  assert.doesNotThrow(() => JSON.parse(content[0]!.text))
  assert.equal(content[0]!.text, 'null')
})

// --- serveStdio smoke test -------------------------------------------------

test('serveStdio connects the server to a transport and resolves', async () => {
  const server = buildServer(fakeCtx())
  let connectedWith: unknown = undefined
  // A minimal fake transport satisfying what Server.connect() awaits --
  // start() and send() as no-ops, capturing that connect() was reached.
  const originalConnect = server.connect.bind(server)
  server.connect = (async (transport: unknown) => {
    connectedWith = transport
    return Promise.resolve()
  }) as typeof server.connect

  await serveStdio(server)

  assert.ok(connectedWith, 'serveStdio did not call server.connect()')
  server.connect = originalConnect
})
