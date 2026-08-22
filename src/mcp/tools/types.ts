import type { z } from 'zod'
import type { Bot } from 'mineflayer'
import type { ReflexRunner } from '../../reflex/runner.ts'

/**
 * Everything a tool handler needs to act on the live bot. `reflex` is
 * included only for `get_status` to read `recentEvents()` (design spec
 * §3's module table: `mcp/` depends on `reflex/` "status only") -- no
 * other tool touches it.
 */
export interface ToolContext {
  bot: Bot
  reflex: ReflexRunner
}

/**
 * One object per tool: schema, handler and (via `z.infer<S>`) the
 * handler's argument type all come from the same `S`, so a schema/handler
 * mismatch is a compile error rather than something that only surfaces at
 * runtime against a live model (design spec §3).
 */
export interface ToolDef<S extends z.ZodTypeAny> {
  name: string
  description: string
  schema: S
  handler(ctx: ToolContext, args: z.infer<S>): Promise<unknown>
}
