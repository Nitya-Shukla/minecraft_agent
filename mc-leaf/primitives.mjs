// mc-leaf/primitives.mjs
import pathfinderPkg from 'mineflayer-pathfinder'
import { Vec3 } from 'vec3'
const { goals } = pathfinderPkg

// How far below the bot's feet to look for solid ground before giving up.
const GROUND_SCAN_MAX = 8
// Radius (blocks) within which entities/hostiles are reported.
const NEARBY_RADIUS = 16

// Distance (in blocks of empty space) from the bot's feet down to the top of
// the first solid block, or null if nothing solid is within GROUND_SCAN_MAX
// blocks (which includes standing over an unloaded chunk, where blockAt()
// returns null). ~0 when standing on the ground. Raw fact only -- Python
// decides what "falling with nothing below" means (spec section 4).
function distanceToGroundBelow(bot, pos) {
  const fx = Math.floor(pos.x)
  const fz = Math.floor(pos.z)
  const feetY = Math.floor(pos.y)
  for (let i = 1; i <= GROUND_SCAN_MAX; i++) {
    const block = bot.blockAt(new Vec3(fx, feetY - i, fz))
    if (block && block.boundingBox === 'block') {
      return pos.y - (feetY - i + 1)
    }
  }
  return null
}

export function get_world_state(bot) {
  const pos = bot.entity.position
  return {
    position: { x: pos.x, y: pos.y, z: pos.z },
    health: bot.health,
    food: bot.food,
    // Air/oxygen, 0-20. mineflayer leaves bot.oxygenLevel undefined until the
    // server first reports it (breath packet / entity metadata); undefined
    // would be dropped from the JSON envelope, so report vanilla full air.
    air: typeof bot.oxygenLevel === 'number' ? bot.oxygenLevel : 20,
    // Raw physics facts for the Reflex fall trigger; the leaf computes no
    // "is falling" decision (spec section 2: no decisions in the leaf).
    is_on_ground: bot.entity.onGround === true,
    velocity_y: bot.entity.velocity ? bot.entity.velocity.y : 0,
    distance_to_ground_below: distanceToGroundBelow(bot, pos),
    inventory: bot.inventory.items().map((i) => ({ name: i.name, count: i.count })),
    // Ambient block awareness: counts of curated notable blocks (logs, ores,
    // liquids, utility blocks -- see NOTABLE_BLOCK_NAMES below) within
    // NOTABLE_RADIUS. Cached per bot for up to NOTABLE_CACHE_TTL_MS so the
    // 10 Hz safety-loop polling stays cheap; {} on any scan failure. For a
    // targeted search with positions, use the find_blocks primitive.
    notable_blocks: notableBlocks(bot),
    // An entity can transiently exist in bot.entities without a `position`
    // (spawn packets are processed before the position packet that follows
    // them, and entities being removed can be observed mid-teardown). Calling
    // e.position.distanceTo() on one throws, and because this is the ONLY
    // perception source for both Director and Reflex, that single bad entity
    // would take down the whole get_world_state call. Filter first, then map.
    nearby_entities: Object.values(bot.entities)
      .filter((e) => e !== bot.entity && e.position && e.position.distanceTo(pos) < NEARBY_RADIUS)
      .map((e) => ({ type: e.type, name: e.name, distance: e.position.distanceTo(pos) })),
    // Hostile mobs only, nearest first, with full positions so Reflex can
    // flee AWAY from a threat rather than in a random direction. `kind` is
    // minecraft-data's category ('Hostile mobs' for 1.21.4 hostiles), set by
    // mineflayer's entities plugin. The same missing-`position` guard as
    // nearby_entities applies (see comment above).
    //
    // No line-of-sight field: the pinned mineflayer (4.x) exposes
    // bot.canSeeBlock() for BLOCKS only -- there is no reliable built-in
    // entity line-of-sight check, and hand-rolling one from world.raycast()
    // means inventing eye-height/hitbox assumptions. Rather than ship a fake
    // boolean the Reflex layer would wrongly trust, the field is omitted;
    // Python should treat LoS as unknown/true for close hostiles.
    nearby_hostiles: Object.values(bot.entities)
      .filter(
        (e) =>
          e !== bot.entity &&
          e.kind === 'Hostile mobs' &&
          e.position &&
          e.position.distanceTo(pos) < NEARBY_RADIUS
      )
      .map((e) => ({
        name: e.name,
        position: { x: e.position.x, y: e.position.y, z: e.position.z },
        distance: e.position.distanceTo(pos),
      }))
      .sort((a, b) => a.distance - b.distance),
  }
}

// Cancel whatever the bot is currently doing. This is the Reflex preemption
// hook (spec section 4: "Reflex can seize control mid-primitive at any
// tick"): clearing the pathfinder goal makes an in-flight move_to's goto()
// reject with GoalChanged (which move_to converts into an honest
// {arrived: false, aborted: true}), and stopDigging() cancels an in-flight
// bot.dig() (which mine() converts into {mined: false, aborted: true}).
// Safe to call when nothing is in progress: setGoal(null) on an idle
// pathfinder is a no-op and mineflayer's stopDigging() returns early when
// there is no dig target.
export async function abort(bot, _params) {
  const was_active = !!(bot.pathfinder && bot.pathfinder.goal) || !!bot.targetDigBlock
  if (bot.pathfinder) bot.pathfinder.setGoal(null)
  if (typeof bot.stopDigging === 'function') bot.stopDigging()
  return { aborted: true, was_active }
}

export async function move_to(bot, { x, y, z }) {
  const goal = new goals.GoalNear(x, y, z, 1)
  let aborted = false
  try {
    await bot.pathfinder.goto(goal)
  } catch (err) {
    // An external abort (the `abort` primitive calling setGoal(null), or a
    // pathfinder.stop()) makes goto() reject with GoalChanged/PathStopped.
    // That is Reflex seizing control, not a pathfinding failure -- resolve
    // promptly and honestly instead of surfacing an error or hanging until
    // the Python side's own call timeout. Genuine pathfinder errors
    // (NoPath/Timeout) still propagate as errors.
    if (err.name === 'GoalChanged' || err.name === 'PathStopped') {
      aborted = true
    } else {
      throw err
    }
  }
  const pos = bot.entity.position
  // mineflayer-pathfinder's goto() RESOLVES (does not reject) when no path
  // exists: astar.js's best-node tracking never improves past the start
  // node, and goto.js's noPathListener checks results.path.length === 0
  // before checking results.status === 'noPath', short-circuiting to a
  // clean resolution with an empty path. Unconditionally reporting
  // arrived:true after goto() resolves is therefore a lie whenever no path
  // was found -- the bot never moved. Verify actual proximity to the goal
  // (GoalNear's own radius is 1; allow a little slack) before claiming
  // arrival.
  const distanceToGoal = pos.distanceTo(new Vec3(x, y, z))
  const arrived = !aborted && distanceToGoal <= 2
  return { arrived, position: { x: pos.x, y: pos.y, z: pos.z }, aborted }
}
export async function mine(bot, { x, y, z }) {
  const block = bot.blockAt(new Vec3(x, y, z))
  if (!block || block.name === 'air') {
    return { mined: false, block: block ? block.name : 'air' }
  }
  const originalName = block.name
  try {
    await bot.dig(block)
  } catch (err) {
    // bot.stopDigging() (the `abort` primitive, i.e. Reflex preemption)
    // cancels an in-flight dig with exactly this error. Resolve honestly
    // rather than reporting it as an RPC error; any other dig failure is
    // still a real error and propagates.
    if (err.message === 'Digging aborted') {
      return { mined: false, block: originalName, aborted: true }
    }
    throw err
  }
  // Same class of dishonesty move_to had (see the comment there): bot.dig()'s
  // promise resolving does not mean the SERVER accepted the break. mineflayer
  // updates its own client-side world model optimistically, so an out-of-range,
  // region-protected, or wrong-tool-tier dig can still resolve cleanly while the
  // block is untouched server-side. Re-read the block and only claim success if
  // it actually changed (to air, or to whatever replaced it).
  const after = bot.blockAt(new Vec3(x, y, z))
  const mined = !after || after.name === 'air' || after.name !== originalName
  return { mined, block: originalName, aborted: false }
}
export async function place(bot, { x, y, z, item }) {
  const wantedItem = canonicalRegistryName(item)
  const held = bot.inventory.items().find((i) => i.name === wantedItem)
  if (!held) return { placed: false }

  await bot.equip(held, 'hand')
  const refBlock = bot.blockAt(new Vec3(x, y - 1, z))
  if (!refBlock) return { placed: false }

  try {
    await bot.placeBlock(refBlock, new Vec3(0, 1, 0))
    return { placed: true }
  } catch {
    return { placed: false }
  }
}
// Interaction range within which a crafting table is usable without moving.
const CRAFTING_TABLE_RANGE = 4

// Explain WHY nothing was craftable, precisely. recipesFor merges two very
// different failures (ingredients short vs table recipe with no table in
// reach) into one empty array; recipesAll ignores the inventory, so diffing
// the two separates them. The result always carries what was actually found:
//   crafting_table: {position, distance} for the table within range, or null
//   missing: [{name, need, have}] for the closest-to-satisfiable recipe
//            variant (fewest missing ingredients, then smallest shortfall);
//            [] when the ingredients were fine and only the table was missing
function diagnoseCraftFailure(bot, itemDef, tableBlock) {
  const feet = bot.entity && bot.entity.position
  const base = {
    crafted: false,
    count: 0,
    crafting_table: tableBlock
      ? {
          position: { x: tableBlock.position.x, y: tableBlock.position.y, z: tableBlock.position.z },
          distance: feet ? Math.round(feet.distanceTo(tableBlock.position) * 100) / 100 : null,
        }
      : null,
  }

  // Every recipe for the item, table or not, ignoring the inventory.
  const all = typeof bot.recipesAll === 'function' ? bot.recipesAll(itemDef.id, null, true) : []
  if (!all.length) return { ...base, reason: 'no_recipe_for_item' }

  const missingFor = (recipe) =>
    recipe.delta
      .filter((d) => d.count < 0)
      .map((d) => ({
        name: (bot.registry.items[d.id] && bot.registry.items[d.id].name) || String(d.id),
        need: -d.count,
        have: bot.inventory.count(d.id, d.metadata),
      }))
      .filter((m) => m.have < m.need)
  const shortfall = (missing) => missing.reduce((s, m) => s + (m.need - m.have), 0)

  // Report against the variant the player is closest to satisfying (e.g. the
  // oak_planks pickaxe when holding oak planks, not the crimson one).
  let bestMissing = null
  for (const recipe of all) {
    const missing = missingFor(recipe)
    if (
      !bestMissing ||
      missing.length < bestMissing.length ||
      (missing.length === bestMissing.length && shortfall(missing) < shortfall(bestMissing))
    ) {
      bestMissing = missing
    }
  }

  if (bestMissing.length === 0) {
    // Ingredients are fine, so the only thing recipesFor could have rejected
    // is requiresTable with no table in reach.
    return { ...base, missing: [], reason: 'no_crafting_table_in_reach' }
  }
  const tableAlsoMissing = !tableBlock && all.every((r) => r.requiresTable)
  return {
    ...base,
    missing: bestMissing,
    reason: tableAlsoMissing
      ? 'missing_ingredients_and_no_crafting_table_in_reach'
      : 'missing_ingredients',
  }
}

export async function craft(bot, { item, count }) {
  const wanted = Math.max(1, Math.floor(count || 1))
  const mcData = bot.registry
  // Accept `minecraft:stick` as readily as `stick` -- see canonicalRegistryName.
  item = canonicalRegistryName(item)
  const itemDef = mcData.itemsByName[item]
  if (!itemDef) return { crafted: false, count: 0, reason: 'unknown_item' }

  const countOf = () =>
    bot.inventory
      .items()
      .filter((i) => i.name === item)
      .reduce((sum, i) => sum + i.count, 0)
  const before = countOf()

  // Look for a crafting table INDEPENDENTLY of recipe satisfiability, so a
  // failure can say WHICH precondition actually broke (a live run failed
  // every wooden_pickaxe craft behind one merged reason string, and the
  // caller wrongly concluded the placed table was "not recognized").
  let tableBlock = null
  if (typeof bot.findBlock === 'function') {
    tableBlock = bot.findBlock({
      matching: (b) => b && b.name === 'crafting_table',
      maxDistance: CRAFTING_TABLE_RANGE,
    }) || null
  }

  // recipesFor's 4th arg is the crafting-table block (mineflayer only tests
  // its truthiness for requiresTable filtering; bot.craft needs the actual
  // Block to activate). Passing null restricts the search to 2x2 in-hand
  // recipes; the old code ALWAYS passed null, which silently made every
  // table recipe (tools, most of the tech tree) "uncraftable". Try in-hand
  // first, then retry against the table within interaction range.
  let table = null
  let recipes = bot.recipesFor(itemDef.id, null, 1, null)
  if ((!recipes || !recipes.length) && tableBlock) {
    recipes = bot.recipesFor(itemDef.id, null, 1, tableBlock)
    table = tableBlock
  }
  if (!recipes || !recipes.length) {
    return diagnoseCraftFailure(bot, itemDef, tableBlock)
  }

  let error = null
  try {
    // NOTE: bot.craft's `count` is recipe EXECUTIONS, not output items (one
    // execution of the plank recipe yields 4 planks). The honest delta below
    // is the truth regardless of that mismatch.
    await bot.craft(recipes[0], wanted, table)
  } catch (err) {
    error = err.message
  }

  // Same class of dishonesty move_to and mine had (see the comments there):
  // bot.craft() resolving proves nothing about what the SERVER accepted into
  // the inventory, and echoing the REQUESTED count back was a plain lie.
  // Report the measured inventory delta -- exactly what actually appeared,
  // whether that is everything, a partial batch before an error, or nothing.
  const delta = countOf() - before
  const result = { crafted: delta > 0, count: delta }
  if (error) result.reason = error
  else if (delta <= 0) result.reason = 'inventory_unchanged_after_craft'
  return result
}

const FOOD_NAMES = new Set([
  'bread', 'cooked_beef', 'cooked_porkchop', 'cooked_chicken', 'cooked_mutton',
  'cooked_rabbit', 'cooked_cod', 'cooked_salmon', 'apple', 'carrot', 'baked_potato',
])

export async function eat(bot, _params) {
  const food = bot.inventory.items().find((i) => FOOD_NAMES.has(i.name))
  if (!food) return { ate: false, item: null }

  try {
    await bot.equip(food, 'hand')
    await bot.consume()
    return { ate: true, item: food.name }
  } catch {
    return { ate: false, item: null }
  }
}

// --- block perception ---
// A live run proved the agent was blind to blocks: get_world_state carried no
// block information at all, so the model guessed a coordinate to mine and the
// leaf honestly reported {"mined": false, "block": "air"} while the bot stood
// next to trees it could not perceive. Spec section 1: the agent reads the
// world as structured data -- "blocks, entities, inventory". These two pieces
// close the gap: find_blocks (targeted search) and notable_blocks in
// get_world_state (ambient awareness).

// find_blocks limits. The scan runs on the same event loop as everything
// else, concurrently with a 10 Hz safety loop that must not be starved --
// clamp rather than trust the caller.
const FIND_DEFAULT_RADIUS = 32
const FIND_MAX_RADIUS = 64
const FIND_DEFAULT_COUNT = 16
const FIND_MAX_COUNT = 256

// Clamp a caller-supplied number, falling back to `def` for anything that is
// not a finite number (never an error -- the caller learns from the result).
function clampNumber(value, def, min, max) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return def
  return Math.min(max, Math.max(min, value))
}

// Resolve block names against the bot's registry. Returns the resolved
// name->id map plus the names the registry does not know, in input order.
// Unknown names must never throw: the model invents plausible-but-wrong
// names, and it can only correct itself if the result says which were wrong.
function resolveBlockNames(bot, names) {
  const ids = new Set()
  const unknown = []
  const blocksByName = (bot.registry && bot.registry.blocksByName) || {}
  for (const name of names) {
    const def = blocksByName[canonicalRegistryName(name)]
    if (def) ids.add(def.id)
    else if (!unknown.includes(name)) unknown.push(name)
  }
  return { ids, unknown }
}

// `minecraft:oak_log` and `oak_log` are both correct ways to name a block --
// the namespaced form is the canonical one in commands and data packs -- but
// the registry is keyed on the bare name only. Which form a model emits is
// pure coin-flip: in one comparison run, groq/gpt-oss-120b and glm-5.2 said
// `oak_log` while mistral-medium and nemotron said `minecraft:oak_log`. Left
// unhandled, half of a fallback ladder silently resolves nothing and the bot
// reports "no blocks found" while standing in a forest. Strip the default
// namespace (and normalise case/space) rather than making the caller guess.
export function canonicalRegistryName(name) {
  if (typeof name !== 'string') return name
  return name.trim().toLowerCase().replace(/^minecraft:/, '').replace(/\s+/g, '_')
}

// Targeted block search. params:
//   names:  string | string[]  -- block names to look for
//   radius: number, default 32, clamped to [1, 64]
//   count:  number, default 16, clamped to [1, 256]
// result: { blocks: [{name, position:{x,y,z}, distance}], unknown_names: [] }
// sorted nearest-first; distance (2 decimals) is from the bot's actual feet
// position to the block's integer corner -- the same coordinate the caller
// would pass straight back to move_to/mine. No matches is an empty array,
// never an error.
export function find_blocks(bot, params = {}) {
  const raw = params.names
  const names = typeof raw === 'string' ? [raw] : Array.isArray(raw) ? raw : []
  const radius = clampNumber(params.radius, FIND_DEFAULT_RADIUS, 1, FIND_MAX_RADIUS)
  const count = clampNumber(params.count, FIND_DEFAULT_COUNT, 1, FIND_MAX_COUNT)

  const { ids, unknown } = resolveBlockNames(bot, names)
  if (ids.size === 0) return { blocks: [], unknown_names: unknown }

  const feet = bot.entity.position
  const positions = bot.findBlocks({
    // Match on resolved type ids. mineflayer's palette pre-check feeds this
    // matcher Block.fromStateId() objects, so `type` is always present; a
    // null block (unloaded) is simply not a match.
    matching: (b) => b !== null && b !== undefined && ids.has(b.type),
    maxDistance: radius,
    count,
  })

  const blocks = []
  for (const p of positions) {
    // Re-read the block for its NAME (findBlocks returns bare positions). A
    // position that can no longer be read, or whose block changed since the
    // scan (chunk unload, another actor), is skipped rather than reported
    // stale or thrown on.
    const block = bot.blockAt(p)
    if (!block || !ids.has(block.type)) continue
    blocks.push({
      name: block.name,
      position: { x: p.x, y: p.y, z: p.z },
      distance: Math.round(feet.distanceTo(p) * 100) / 100,
    })
  }
  // mineflayer sorts by distance from the FLOORED bot position; re-sort by
  // the true feet distance we actually report so ordering and numbers agree.
  blocks.sort((a, b) => a.distance - b.distance)
  return { blocks, unknown_names: unknown }
}

// Curated block names surfaced ambiently in get_world_state.notable_blocks.
// Deliberately short: things worth acting on (fuel/wood, ores, hazards,
// utility blocks), NOT ground filler -- stone/dirt/grass counts are noise
// that would bloat every 10 Hz state report and every LLM prompt.
const NOTABLE_BLOCK_NAMES = [
  // logs, all 1.21.4 overworld woods + nether stems
  'oak_log', 'spruce_log', 'birch_log', 'jungle_log', 'acacia_log',
  'dark_oak_log', 'mangrove_log', 'cherry_log', 'pale_oak_log',
  'crimson_stem', 'warped_stem',
  // ores (stone + deepslate variants, nether ores)
  'coal_ore', 'deepslate_coal_ore', 'iron_ore', 'deepslate_iron_ore',
  'copper_ore', 'deepslate_copper_ore', 'gold_ore', 'deepslate_gold_ore',
  'redstone_ore', 'deepslate_redstone_ore', 'lapis_ore', 'deepslate_lapis_ore',
  'diamond_ore', 'deepslate_diamond_ore', 'emerald_ore', 'deepslate_emerald_ore',
  'nether_gold_ore', 'nether_quartz_ore', 'ancient_debris',
  // liquids (resource AND hazard)
  'water', 'lava',
  // utility
  'crafting_table', 'furnace', 'chest',
]

// Ambient scan limits. Radius matches NEARBY_RADIUS (entities) so the two
// perception channels describe the same neighborhood; the match cap bounds
// match-collection work when standing in an ocean (water matches everywhere)
// -- counts therefore saturate at NOTABLE_MAX_MATCHES total. Measured on a
// live Paper 1.21.4 world: a fresh radius-16 scan costs ~25-50ms regardless
// of how much it finds (chunk-SECTION iteration dominates; radius 16 spans
// the same sections as radius 12, and only radius <= 8 gets cheap at ~10ms),
// which is why the result is cached below instead of shrinking the radius.
const NOTABLE_RADIUS = 16
const NOTABLE_MAX_MATCHES = 64

// get_world_state is polled at ~10 Hz by the safety loop, and a full section
// scan per call would starve it. Cache the scan per bot for a bounded, short
// TTL: notable_blocks may be up to NOTABLE_CACHE_TTL_MS stale, which is fine
// for ambient awareness (blocks do not move; the Reflex triggers read the
// UNCACHED fields). Exported so tests pin the staleness bound.
export const NOTABLE_CACHE_TTL_MS = 500
const notableCache = new WeakMap() // bot -> { at, counts }

function scanNotableBlocks(bot) {
  // Missing registry/findBlocks (not spawned yet, minimal test bot) or any
  // scan failure (unloaded chunks, world teardown) degrades to {} -- this
  // rides inside get_world_state, the ONLY perception source, which already
  // tolerates one bad entity without dying; blocks get the same tolerance.
  try {
    if (typeof bot.findBlocks !== 'function') return {}
    const { ids } = resolveBlockNames(bot, NOTABLE_BLOCK_NAMES)
    if (ids.size === 0) return {}
    const positions = bot.findBlocks({
      matching: (b) => b !== null && b !== undefined && ids.has(b.type),
      maxDistance: NOTABLE_RADIUS,
      count: NOTABLE_MAX_MATCHES,
    })
    const counts = {}
    for (const p of positions) {
      const block = bot.blockAt(p)
      if (!block || !ids.has(block.type)) continue
      counts[block.name] = (counts[block.name] || 0) + 1
    }
    return counts
  } catch {
    return {}
  }
}

function notableBlocks(bot) {
  const cached = notableCache.get(bot)
  const now = Date.now()
  if (cached && now - cached.at < NOTABLE_CACHE_TTL_MS) return cached.counts
  const counts = scanNotableBlocks(bot)
  // Failures ({} results) are cached too: retrying a failing scan at 10 Hz
  // helps nobody.
  notableCache.set(bot, { at: now, counts })
  return counts
}

// --- say: in-game chat as a primitive (moved from the deleted chat_relay.mjs
// so the ONE bot both acts and talks; any RPC client can make it speak) ---

// Vanilla/Paper rejects chat packets over 256 chars; stay under with margin
// so a stray suffix can never push a line over the wire limit.
export const CHAT_MAX_LENGTH = 250
// Paper's spam detector kicks clients that chat too fast (vanilla allows a
// burst of ~20 then kicks). One line per second is unambiguously safe, keeps
// multi-line replies readable, and long replies are the rare case anyway (the
// LLM is prompted to answer short and single-line; splitting is a safety net).
export const CHAT_SEND_INTERVAL_MS = 1000

// Flatten stray markdown into plain text. Chat renders no markup, so fences,
// bold markers and bullet dashes are pure noise there. Deliberately
// conservative: only unambiguous markdown syntax is touched -- single
// underscores are left alone because Minecraft identifiers (oak_log,
// iron_ore) depend on them.
export function flattenMarkdown(text) {
  return text
    .split('\n')
    .filter((line) => !/^\s*(```|~~~)/.test(line)) // drop fence lines, keep their content
    .map((line) => line
      .replace(/^\s{0,3}#{1,6}\s+/, '')            // heading markers
      .replace(/^\s*[-*+]\s+/, '')                 // bullet markers
      .replace(/\*\*([^*]+)\*\*/g, '$1')           // **bold**
      .replace(/\*([^*]+)\*/g, '$1')               // *italic*
      .replace(/`([^`]+)`/g, '$1'))                // `inline code`
    .join('\n')
}

// Split a message into chat-safe lines: newlines become separate lines
// (the server rejects embedded newlines), blank lines are dropped, and any
// line over maxLen is split on the last space before the limit -- or hard-cut
// when a single word exceeds it.
export function splitChatMessage(message, maxLen = CHAT_MAX_LENGTH) {
  const lines = []
  for (const rawLine of message.replace(/\r\n?/g, '\n').split('\n')) {
    let line = rawLine.trim()
    if (!line) continue
    while (line.length > maxLen) {
      let cut = line.lastIndexOf(' ', maxLen)
      if (cut <= 0) cut = maxLen // one unbreakable word: hard split
      lines.push(line.slice(0, cut).trimEnd())
      line = line.slice(cut).trimStart()
    }
    if (line) lines.push(line)
  }
  return lines
}

// Outgoing chat goes through a per-bot rate-limited FIFO: one line per
// CHAT_SEND_INTERVAL_MS, tracked ACROSS say calls so a burst of short
// replies is throttled exactly like one long one. Per-bot (WeakMap, like
// the notable_blocks cache) so stub bots in tests never share pacing.
const chatQueues = new WeakMap() // bot -> { queue, draining, lastSentAt }

function chatQueueFor(bot) {
  let q = chatQueues.get(bot)
  if (!q) {
    q = { queue: [], draining: false, lastSentAt: 0 }
    chatQueues.set(bot, q)
  }
  return q
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

async function drainChatQueue(bot, q, sendIntervalMs) {
  if (q.draining) return
  q.draining = true
  while (q.queue.length) {
    const wait = q.lastSentAt + sendIntervalMs - Date.now()
    if (wait > 0) await sleep(wait)
    const line = q.queue.shift()
    try {
      bot.chat(line)
    } catch (err) {
      // A single failed line must never wedge the queue or crash dispatch.
      console.error('mc-leaf: failed to send chat line:', err.message)
    }
    q.lastSentAt = Date.now()
  }
  q.draining = false
}

// say({message}) -> {queued: <lines>}. Returns as soon as the lines are
// queued (a long reply must not block the RPC for seconds); the drain sends
// them in the background at the rate limit. `opts` exists for tests only --
// production dispatch calls fn(bot, params) and gets the real constants.
export async function say(bot, { message } = {}, opts = {}) {
  if (typeof message !== 'string') throw new Error('say requires a string `message`')
  const maxLen = opts.maxLen ?? CHAT_MAX_LENGTH
  const sendIntervalMs = opts.sendIntervalMs ?? CHAT_SEND_INTERVAL_MS
  const lines = splitChatMessage(flattenMarkdown(message), maxLen)
  const q = chatQueueFor(bot)
  q.queue.push(...lines)
  // Fire and forget: drainChatQueue catches per-line send failures itself.
  drainChatQueue(bot, q, sendIntervalMs)
  return { queued: lines.length }
}
