import { serveStdio } from './mcp/server.ts'
import { buildRuntime } from './runtime.ts'

export { buildRuntime } from './runtime.ts'

/**
 * The real entry point. Deliberately thin: everything that needs to be
 * exercised without a real stdio pair (connect retries, wiring order,
 * reconnection, the "nothing hits stdout" guarantee) lives in
 * `buildRuntime` (`./runtime.ts`) and is tested there directly. This
 * function only adds the one thing `buildRuntime` intentionally stops
 * short of: attaching the real `StdioServerTransport`, which needs an
 * actual stdio pair and is not itself the point of any test here (design
 * spec §3/§7 -- stdout is the MCP JSON-RPC channel, owned exclusively by
 * that transport once connected).
 */
export async function main(): Promise<void> {
  const runtime = await buildRuntime()
  await serveStdio(runtime.server)
}

// ESM equivalent of `require.main === module`: only run when this file is
// the actual process entry point (`npm start` / `node src/main.ts`), not
// when `test/main.test.ts` imports `buildRuntime` from it.
if (import.meta.url === `file://${process.argv[1]}`) {
  main().catch((err) => {
    console.error(`mc-bot: fatal error in main(): ${err instanceof Error ? (err.stack ?? err.message) : String(err)}`)
    process.exit(1)
  })
}
