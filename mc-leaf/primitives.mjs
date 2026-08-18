// mc-leaf/primitives.mjs
import pathfinderPkg from 'mineflayer-pathfinder'
import { Vec3 } from 'vec3'
const { goals } = pathfinderPkg

export function get_world_state(bot) {
  const pos = bot.entity.position
  return {
    position: { x: pos.x, y: pos.y, z: pos.z },
    health: bot.health,
    food: bot.food,
    inventory: bot.inventory.items().map((i) => ({ name: i.name, count: i.count })),
    // An entity can transiently exist in bot.entities without a `position`
    // (spawn packets are processed before the position packet that follows
    // them, and entities being removed can be observed mid-teardown). Calling
    // e.position.distanceTo() on one throws, and because this is the ONLY
    // perception source for both Director and Reflex, that single bad entity
    // would take down the whole get_world_state call. Filter first, then map.
    nearby_entities: Object.values(bot.entities)
      .filter((e) => e !== bot.entity && e.position && e.position.distanceTo(pos) < 16)
      .map((e) => ({ type: e.type, name: e.name, distance: e.position.distanceTo(pos) })),
  }
}

export async function move_to(bot, { x, y, z }) {
  const goal = new goals.GoalNear(x, y, z, 1)
  await bot.pathfinder.goto(goal)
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
  const arrived = distanceToGoal <= 2
  return { arrived, position: { x: pos.x, y: pos.y, z: pos.z } }
}
export async function mine(bot, { x, y, z }) {
  const block = bot.blockAt(new Vec3(x, y, z))
  if (!block || block.name === 'air') {
    return { mined: false, block: block ? block.name : 'air' }
  }
  const originalName = block.name
  await bot.dig(block)
  // Same class of dishonesty move_to had (see the comment there): bot.dig()'s
  // promise resolving does not mean the SERVER accepted the break. mineflayer
  // updates its own client-side world model optimistically, so an out-of-range,
  // region-protected, or wrong-tool-tier dig can still resolve cleanly while the
  // block is untouched server-side. Re-read the block and only claim success if
  // it actually changed (to air, or to whatever replaced it).
  const after = bot.blockAt(new Vec3(x, y, z))
  const mined = !after || after.name === 'air' || after.name !== originalName
  return { mined, block: originalName }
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
export async function craft(bot, { item, count }) {
  const mcData = bot.registry
  const itemDef = mcData.itemsByName[item]
  if (!itemDef) return { crafted: false, count: 0 }

  const recipes = bot.recipesFor(itemDef.id, null, 1, null)
  if (!recipes.length) return { crafted: false, count: 0 }

  try {
    await bot.craft(recipes[0], count, null)
    return { crafted: true, count }
  } catch {
    return { crafted: false, count: 0 }
  }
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
