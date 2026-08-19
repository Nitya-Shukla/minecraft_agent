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
  const held = bot.inventory.items().find((i) => i.name === item)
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

export async function craft(bot, { item, count }) {
  const wanted = Math.max(1, Math.floor(count || 1))
  const mcData = bot.registry
  const itemDef = mcData.itemsByName[item]
  if (!itemDef) return { crafted: false, count: 0, reason: 'unknown_item' }

  const countOf = () =>
    bot.inventory
      .items()
      .filter((i) => i.name === item)
      .reduce((sum, i) => sum + i.count, 0)
  const before = countOf()

  // recipesFor's 4th arg is the crafting-table block. Passing null restricts
  // the search to 2x2 in-hand recipes; the old code ALWAYS passed null, which
  // silently made every table recipe (tools, most of the tech tree)
  // "uncraftable". Try in-hand first, then retry against a crafting table
  // within interaction range.
  let table = null
  let recipes = bot.recipesFor(itemDef.id, null, 1, null)
  if ((!recipes || !recipes.length) && typeof bot.findBlock === 'function') {
    const nearbyTable = bot.findBlock({
      matching: (b) => b && b.name === 'crafting_table',
      maxDistance: CRAFTING_TABLE_RANGE,
    })
    if (nearbyTable) {
      recipes = bot.recipesFor(itemDef.id, null, 1, nearbyTable)
      table = nearbyTable
    }
  }
  if (!recipes || !recipes.length) {
    // Either the ingredients are missing, or the recipe needs a crafting
    // table and none is within reach -- recipesFor cannot tell us which.
    return { crafted: false, count: 0, reason: 'no_satisfiable_recipe_or_no_crafting_table_in_reach' }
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
