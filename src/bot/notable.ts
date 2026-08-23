import type { Bot } from 'mineflayer'

/**
 * `notableBlocks` is read on every turn a caller assembles a prompt from
 * `WorldState`. A scan happens to be cheap enough to run per-call, but not
 * cheap enough to run twice within the same tick when several tools read
 * the world back to back -- so results are cached per bot for this long.
 */
export const NOTABLE_CACHE_TTL_MS = 500

const NOTABLE_RADIUS = 16

/**
 * Stone and dirt are deliberately excluded: on any reasonable map they
 * outnumber everything else in a 16-block radius by orders of magnitude,
 * and a count that never changes and never matters is just noise in a
 * field read on every turn.
 */
function isNotable(name: string): boolean {
  return name.endsWith('_log') || name.endsWith('_ore') ||
    name === 'water' || name === 'lava' ||
    name === 'crafting_table' || name === 'furnace' || name === 'chest'
}

function curatedIds(bot: Bot): number[] {
  const ids: number[] = []
  for (const block of Object.values(bot.registry.blocksByName)) {
    if (isNotable(block.name)) ids.push(block.id)
  }
  return ids
}

interface CacheEntry { expiresAt: number; result: Record<string, number> }

const cache = new WeakMap<Bot, CacheEntry>()

function scan(bot: Bot): Record<string, number> {
  const ids = curatedIds(bot)
  if (ids.length === 0) return {}
  const counts: Record<string, number> = {}
  const positions = bot.findBlocks({ matching: ids, maxDistance: NOTABLE_RADIUS, count: 4096 })
  for (const pos of positions) {
    const block = bot.blockAt(pos)
    if (!block) continue
    counts[block.name] = (counts[block.name] ?? 0) + 1
  }
  return counts
}

/**
 * Cached and failure-swallowing on purpose: this runs on every perception
 * snapshot, so a broken scan (a bad chunk, a library edge case) must not
 * become a broken snapshot, and must not retry hot every call while it
 * stays broken -- the failure itself is cached for the same TTL as a
 * success.
 *
 * `now` defaults to `Date.now` and exists as a seam so tests can control
 * TTL expiry directly instead of sleeping real time.
 */
export function notableBlocks(bot: Bot, now: () => number = Date.now): Record<string, number> {
  const currentTime = now()
  const cached = cache.get(bot)
  if (cached && cached.expiresAt > currentTime) return cached.result

  let result: Record<string, number>
  try {
    result = scan(bot)
  } catch {
    result = {}
  }
  cache.set(bot, { expiresAt: currentTime + NOTABLE_CACHE_TTL_MS, result })
  return result
}
