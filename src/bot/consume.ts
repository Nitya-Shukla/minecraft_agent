import type { Bot } from 'mineflayer'
import type { Block } from 'prismarine-block'
import { Vec3 } from 'vec3'
import { canonicalName } from './names.ts'
import type { Vec3Like } from './types.ts'

export interface EatResult { ate: boolean; item?: string; reason?: string }
export interface PlaceResult { placed: boolean; reason?: string }

/**
 * Matches `mining.ts`'s `REACH` and `crafting.ts`'s `TABLE_REACH`: the
 * distance within which a block interaction is even attempted, refused
 * rather than swinging blind at something out of reach. Neither `mine` nor
 * `craft` walks the bot into position first (`craft` just checks distance
 * to whatever table is already nearby); `place` follows the same pattern --
 * it is the caller's job to be standing somewhere useful.
 */
const PLACE_REACH = 4

/**
 * Neighbor offsets to check, in a fixed preference order, when looking for
 * a solid block to place the new one against. Down first: the most common
 * use -- including the reflex layer's "place a block underfoot" mitigation
 * (design spec's `reflex/mitigations.ts`) -- is scaffolding beneath the
 * bot, not building outward. Sides next, then up last.
 *
 * Each entry is the *direction from the neighbor to the target*, not the
 * direction from the target to the neighbor: the loop below computes
 * `neighborPos = target - offset`, so the "down" entry (wanting the
 * neighbor at `target.y - 1`) must be `{ y: 1 }`, and "up" (`target.y + 1`)
 * must be `{ y: -1 }`. `face` (passed to `bot.placeBlock` as-is) is exactly
 * this same offset, since `neighborPos + offset === target` by construction
 * regardless of sign -- only the priority order depends on getting these
 * values right.
 */
const REFERENCE_OFFSETS: Vec3Like[] = [
  { x: 0, y: 1, z: 0 },
  { x: 0, y: 0, z: 1 },
  { x: 0, y: 0, z: -1 },
  { x: 1, y: 0, z: 0 },
  { x: -1, y: 0, z: 0 },
  { x: 0, y: -1, z: 0 },
]

function distance(a: Vec3Like, b: Vec3Like): number {
  return Math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)
}

/**
 * `bot.blockAt` returning `null` (unloaded chunk) is treated the same as a
 * genuinely empty block -- the same convention `mining.ts` uses for air.
 * `minecraft-data`'s `boundingBox` is real, block-shape-derived registry
 * data (only ever `'block'` or `'empty'` as of `1.21.4`, confirmed against
 * the registry directly), not a hand-picked list of "solid" names.
 */
function isEmpty(block: Block | null): boolean {
  return !block || block.boundingBox === 'empty'
}

function isSolid(block: Block | null): block is Block {
  return block !== null && block.boundingBox === 'block'
}

/**
 * Eats whatever food the bot is carrying. There is no `bot.eat()` in the
 * pinned mineflayer -- eating goes through `bot.consume()`, which acts on
 * whatever is in `bot.heldItem`, so the food must be equipped first. Which
 * item counts as food comes from the registry (`bot.registry.foodsByName`,
 * real `minecraft-data`), not a hand-picked list, so this stays correct
 * across registry versions without knowing any item names itself.
 *
 * `bot.consume()` throws `Error('Food is full')` when `bot.food === 20`
 * and the held item isn't one of mineflayer's own small
 * `ALWAYS_CONSUMABLES` (golden apples, potions, milk) -- that decision is
 * left entirely to the real function rather than reimplemented here, so a
 * golden apple is still eaten at full hunger and nothing else is.
 */
export async function eat(bot: Bot): Promise<EatResult> {
  const food = bot.inventory.items().find((item) => bot.registry.foodsByName[item.name] != null)
  if (!food) return { ate: false, reason: 'no_food' }

  await bot.equip(food.type, 'hand')
  try {
    await bot.consume()
  } catch (err) {
    if (err instanceof Error && err.message === 'Food is full') {
      return { ate: false, item: food.name, reason: 'food_full' }
    }
    throw err
  }
  return { ate: true, item: food.name }
}

/**
 * Places `params.item` so it ends up occupying `params` -- the same
 * "position of the thing this call is about" convention `mine(bot, p)`
 * uses for the block being mined, rather than mineflayer's own
 * reference-block-plus-face-vector shape. A solid neighbor and the face to
 * place against are derived from it internally (`REFERENCE_OFFSETS`);
 * asking the caller for a reference block and face vector directly would
 * just move this same "find something to place against" search onto them.
 *
 * Refuses before ever touching the network for the same reasons
 * `mine`/`craft` do -- everything here is knowable in advance:
 * - `item_not_held`: `params.item` (through `canonicalName`) isn't in the
 *   inventory at all.
 * - `out_of_reach`: farther than `PLACE_REACH` from the bot's feet.
 * - `occupied`: the target position already has a non-empty block in it.
 * - `unsupported`: none of the six neighbors are solid enough to place
 *   against.
 *
 * If `bot.placeBlock` still doesn't confirm the change -- mineflayer's own
 * "No block has been placed" case, or (as actually observed against the
 * pinned version's event-based confirmation path; see task-9-report.md)
 * timing out waiting for the server's block update -- that is reported as
 * `place_not_confirmed` rather than thrown, mirroring `dig_not_confirmed`
 * in `mining.ts`: an action that resolved without the world actually
 * changing is not a success.
 */
export async function place(bot: Bot, p: Vec3Like & { item: string }): Promise<PlaceResult> {
  const itemDef = bot.registry.itemsByName[canonicalName(p.item)]
  const held = itemDef ? bot.inventory.items().find((item) => item.type === itemDef.id) : undefined
  if (!itemDef || !held) return { placed: false, reason: 'item_not_held' }

  const feet = bot.entity.position
  if (distance({ x: feet.x, y: feet.y, z: feet.z }, p) > PLACE_REACH) {
    return { placed: false, reason: 'out_of_reach' }
  }

  const target = new Vec3(p.x, p.y, p.z)
  if (!isEmpty(bot.blockAt(target))) {
    return { placed: false, reason: 'occupied' }
  }

  let reference: { block: Block; face: Vec3Like } | null = null
  for (const offset of REFERENCE_OFFSETS) {
    const neighborPos = new Vec3(target.x - offset.x, target.y - offset.y, target.z - offset.z)
    const neighbor = bot.blockAt(neighborPos)
    if (isSolid(neighbor)) {
      reference = { block: neighbor, face: offset }
      break
    }
  }
  if (!reference) return { placed: false, reason: 'unsupported' }

  await bot.equip(itemDef.id, 'hand')
  try {
    await bot.placeBlock(reference.block, new Vec3(reference.face.x, reference.face.y, reference.face.z))
  } catch {
    return { placed: false, reason: 'place_not_confirmed' }
  }
  return { placed: true }
}
