import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { ListToolsRequestSchema, CallToolRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { zodToJsonSchema } from 'zod-to-json-schema'
import { ALL_TOOLS } from './tools/index.ts'
import type { ToolDef, ToolContext } from './tools/index.ts'

/**
 * The shape `tools/call` must answer with -- deliberately hand-rolled
 * rather than imported from the SDK's own (much larger, union-of-content-
 * kinds) `CallToolResult` type, since every response this server ever
 * produces is exactly one text block, optionally flagged as an error.
 */
interface ToolCallResult {
  [key: string]: unknown
  content: Array<{ type: 'text'; text: string }>
  isError?: boolean
}

function ok(result: unknown): ToolCallResult {
  // `ToolDef.handler` is typed `Promise<unknown>`, which permits a future
  // handler to resolve to `undefined`. `JSON.stringify(undefined)` returns
  // the runtime value `undefined` (not the string `"undefined"`), so an
  // unguarded `JSON.stringify` here would produce `text: undefined`,
  // violating this type's own `text: string` shape. The MCP SDK's
  // `Server.setRequestHandler` re-validates every `tools/call` result
  // against `CallToolResultSchema` *outside* this module's try/catch
  // (`wrappedHandler` in `@modelcontextprotocol/sdk/server/index.js`), so
  // that malformed shape would throw a genuinely rejected `McpError` on
  // the client side -- exactly the "exception reaches Hermes" failure
  // this module exists to prevent. `JSON.stringify(null)` is unaffected
  // (it correctly produces the string `"null"`), so only `undefined`
  // needs the fallback; we serialize it as the string `"null"` too, so a
  // handler with genuinely no result still yields valid, parseable JSON
  // text. Do not "simplify" this back to a bare `JSON.stringify(result)`.
  const text = result === undefined ? 'null' : JSON.stringify(result)
  return { content: [{ type: 'text', text }] }
}

function errorResult(message: string): ToolCallResult {
  return { isError: true, content: [{ type: 'text', text: message }] }
}

function describeZodError(error: { issues: Array<{ path: PropertyKey[]; message: string }> }): string {
  return error.issues
    .map((issue) => `${issue.path.length > 0 ? issue.path.join('.') : '(root)'}: ${issue.message}`)
    .join('; ')
}

/**
 * Builds the MCP server that fronts `ALL_TOOLS` over stdio.
 *
 * `tools` is an injectable second parameter, defaulted to the real
 * `ALL_TOOLS` -- the interface T15 consumes is `buildServer(ctx)`, which
 * this signature still satisfies exactly (the parameter is optional), but
 * `test/mcp/server.test.ts` passes a small fake tool list so it can drive
 * a handler that throws, and a pair of controllable-timing fake tools for
 * the concurrency test, without needing a real tool to misbehave on cue.
 */
export function buildServer(ctx: ToolContext, tools: ToolDef<any>[] = ALL_TOOLS): Server {
  const server = new Server(
    { name: 'mc-bot', version: '0.1.0' },
    { capabilities: { tools: {} } }
  )

  server.setRequestHandler(ListToolsRequestSchema, async () => ({
    tools: tools.map((tool) => ({
      name: tool.name,
      description: tool.description,
      inputSchema: zodToJsonSchema(tool.schema) as Record<string, unknown>,
    })),
  }))

  // Every path through this handler returns a value; none of them throws.
  // That is the whole point (design spec §5: "never an exception reaching
  // Hermes") -- unknown tool, bad arguments, and a handler that throws or
  // rejects all become `{isError: true, ...}` instead.
  server.setRequestHandler(CallToolRequestSchema, async (request): Promise<ToolCallResult> => {
    try {
      const { name, arguments: rawArgs } = request.params
      const tool = tools.find((t) => t.name === name)
      if (!tool) {
        return errorResult(`Unknown tool: ${name}`)
      }

      const parsed = tool.schema.safeParse(rawArgs ?? {})
      if (!parsed.success) {
        return errorResult(`Invalid arguments for ${name}: ${describeZodError(parsed.error)}`)
      }

      const result = await tool.handler(ctx, parsed.data)
      return ok(result)
    } catch (err) {
      return errorResult(err instanceof Error ? err.message : String(err))
    }
  })

  return server
}

/**
 * Connects `server` to stdio and starts serving. Nothing in this function
 * (or its test) may write to stdout -- design spec §3/§7: stdout is the
 * MCP JSON-RPC channel, and `StdioServerTransport` owns it exclusively.
 */
export async function serveStdio(server: Server): Promise<void> {
  const transport = new StdioServerTransport()
  await server.connect(transport)
}
