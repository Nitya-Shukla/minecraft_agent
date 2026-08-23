import type { Bot } from 'mineflayer'
import { canonicalName } from './names.ts'

export interface TossResult { tossed: boolean; count: number; reason?: string }

/**
 * Drops `params.item` out of the bot's inventory into the world as a real
 * item entity -- the only way to "give" an item to a nearby player in
 * vanilla Minecraft; there is no hand-to-hand transfer. A player (or this
 * bot, later) collects it exactly the way any other drop is picked up.
 * Observed live: asked to hand over an item, the bot could equip and hold
 * it but had no way to actually let go of it -- this closes that gap.
 *
 * Refuses before ever touching the network for the one thing knowable in
 * advance: the item genuinely isn't held. `bot.toss`'s own `count` is
 * silently clamped to whatever mineflayer's transfer logic can actually
 * move, so this measures the real before/after inventory delta rather than
 * trusting the requested count -- the same honesty `craft`/`mine` already
 * apply to their own counts, for the same reason: a request for more than
 * is held must not silently look identical to a full success.
 */
export async function toss(bot: Bot, params: { item: string; count?: number }): Promise<TossResult> {
  const itemDef = bot.registry.itemsByName[canonicalName(params.item)]
  if (!itemDef) return { tossed: false, count: 0, reason: 'unknown_item' }

  const before = bot.inventory.count(itemDef.id, null)
  if (before === 0) return { tossed: false, count: 0, reason: 'item_not_held' }

  const requested = params.count
  const desired =
    requested != null && Number.isFinite(requested) && requested > 0
      ? Math.min(Math.floor(requested), before)
      : before

  try {
    await bot.toss(itemDef.id, null, desired)
  } catch {
    // mineflayer's real toss()->transfer() throws if the item vanishes from
    // the expected slot mid-click (another process moving it, a desync) --
    // an honest "didn't happen" result, not a crash, mirrors every other
    // primitive's async-uncertainty handling in this codebase.
    return { tossed: false, count: 0, reason: 'toss_failed' }
  }

  const after = bot.inventory.count(itemDef.id, null)
  const actuallyTossed = before - after
  if (actuallyTossed <= 0) return { tossed: false, count: 0, reason: 'toss_failed' }
  return { tossed: true, count: actuallyTossed }
}
