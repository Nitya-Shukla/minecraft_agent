import { createBot, type Bot } from 'mineflayer'
import pathfinderPkg, { type Movements as MovementsType } from 'mineflayer-pathfinder'

const { pathfinder, Movements } = pathfinderPkg

/**
 * Standing on leaves is penalised but never made impossible. Both numbers
 * are load-bearing:
 *
 * 1. Leaves are standable. mineflayer-pathfinder's notion of "standable" is
 *    `b.physical = boundingBox === 'block'`, and every `*_leaves` block
 *    qualifies. Left uncorrected, the cheapest route through dense forest
 *    runs across the canopy, and the bot ends up living on the roof: mining
 *    air at its own y, breaking logs whose drops fall out of pickup range,
 *    and timing out pathing back down. `blocksToAvoid` does not fix this --
 *    it only feeds `b.safe`, which governs moving *through* a block, and
 *    leaves already pass that check (a bot can stand on them). The actual
 *    mechanism that can add cost to *standing* on a block is
 *    `exclusionAreasStep`.
 * 2. The penalty must be finite. An infinite (or `>100`, which the engine
 *    hard-rejects) cost would strand a bot that is already standing on the
 *    canopy: `maxDropDown` rejects the drop off a standard oak's leaves, so
 *    every neighbour of the bot's start node would become illegal and no
 *    path -- including the path down -- could ever be found. 25 makes a
 *    step across the canopy cost roughly 51 versus roughly 1 on the ground,
 *    while staying safely under the engine's cost > 100 hard reject.
 */
export const LEAF_FLOOR_PENALTY = 25

/**
 * mineflayer-pathfinder's own default (`Movements.liquidCost = 1`) charges
 * a water tile almost nothing extra -- roughly the same as a plain step on
 * dry ground. Observed live: a bot told to find/collect logs happily routed
 * straight through a pond that was barely shorter than walking around it,
 * because the A* search saw no real reason not to. This is a *preference*,
 * not a prohibition, mirroring `LEAF_FLOOR_PENALTY`: if water genuinely is
 * the destination (the caller asked to cross a lake, or there is no dry
 * route at all), the search still finds and takes that route -- a real step
 * cost, however large, is never a hard block the way an infinite cost or a
 * >100 per-move reject would be. 20 makes a single wet tile cost roughly as
 * much as the leaf penalty, so the search only pays it when there genuinely
 * is no comparably-short dry alternative.
 */
export const WATER_STEP_PENALTY = 20

/**
 * mineflayer-pathfinder gives its internal A* search 5000ms per `goto` call
 * before giving up with "Took to long to decide path to goal!". Live, this
 * was not a sign the path didn't exist -- three consecutive moves failed
 * this way, two at exactly 5.0s -- it was the library's think budget running
 * out while the caller (our MCP tool layer) was willing to wait up to 60s.
 * This raises the think budget well past the library default while staying
 * comfortably under that outer timeout.
 */
export const PATH_THINK_TIMEOUT_MS = 20000

export function resolveBotOptions(
  env: NodeJS.ProcessEnv = process.env
): { host: string; port: number; username: string } {
  const host = env.MC_HOST || '127.0.0.1'
  const username = env.MC_USERNAME || 'mc_agent'
  let port = 25565
  const raw = env.MC_PORT?.trim()
  if (raw) {
    if (/^\d+$/.test(raw)) port = Number.parseInt(raw, 10)
    else console.error(`mc-bot: invalid MC_PORT ${JSON.stringify(raw)}, using ${port}`)
  }
  return { host, port, username }
}

export function groundMovements(bot: Bot, MovementsCtor: typeof MovementsType = Movements): MovementsType {
  const moves = new MovementsCtor(bot)
  // `liquidCost` is set at runtime in the library's own constructor
  // (lib/movements.js: `this.liquidCost = 1`) but, like `exclusionAreasStep`
  // above, is absent from the published `.d.ts` (which only declares the
  // unrelated `liquids: Set<number>` of liquid block ids) -- a real,
  // respected property the types simply never caught up to.
  ;(moves as unknown as { liquidCost: number }).liquidCost = WATER_STEP_PENALTY
  const leafIds = new Set(
    Object.values(bot.registry.blocksByName)
      .filter((block) => block.name.endsWith('_leaves'))
      .map((block) => block.id)
  )
  // `exclusionAreasStep` is typed as a fixed 1-tuple `[(block) => number]` in
  // mineflayer-pathfinder's published types, but the library treats it as a
  // plain array at runtime (see lib/movements.js, which iterates and sums
  // every entry's return value). Pushing a second entry is the library's
  // documented extension point for adding cost to standing on a block.
  // TypeScript's array mutator methods (push, etc.) don't enforce tuple
  // arity, so this compiles against the tuple type without a cast.
  if (leafIds.size > 0) {
    moves.exclusionAreasStep.push((block) => {
      // mineflayer-pathfinder's own neighbor-search cache can hand this
      // callback a block reference with no `.position` (observed live at a
      // chunk-load edge) -- `.offset` on that throws and, since this runs
      // inside pathfinder's synchronous neighbor computation with nothing
      // above it to catch, an uncaught throw here kills the whole process,
      // not just the in-flight move. No penalty is the safe fallback: this
      // is an optional cost heuristic, so skipping it for one malformed
      // reference costs nothing but a possibly-suboptimal path choice.
      if (!block?.position) return 0
      const below = bot.blockAt(block.position.offset(0, -1, 0), false)
      return below && leafIds.has(below.type) ? LEAF_FLOOR_PENALTY : 0
    })
  }
  return moves
}

export function createConnectedBot(overrides: Partial<ReturnType<typeof resolveBotOptions>> = {}): Bot {
  const bot = createBot({ ...resolveBotOptions(), ...overrides })
  bot.loadPlugin(pathfinder)
  bot.once('spawn', () => {
    bot.pathfinder.setMovements(groundMovements(bot))
    bot.pathfinder.thinkTimeout = PATH_THINK_TIMEOUT_MS
  })
  return bot
}
