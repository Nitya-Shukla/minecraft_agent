export interface Vec3Like { x: number; y: number; z: number }
export interface ItemStack { name: string; count: number }
export interface EntityRef { name: string; position: Vec3Like; distance: number }
export interface BlockRef { name: string; position: Vec3Like; distance: number }

export interface WorldState {
  position: Vec3Like
  health: number
  food: number
  air: number
  isOnGround: boolean
  velocityY: number
  distanceToGroundBelow: number | null
  standingOn: string | null
  inventory: ItemStack[]
  notableBlocks: Record<string, number>
  nearbyEntities: EntityRef[]
  nearbyHostiles: EntityRef[]
}

export interface MoveResult { arrived: boolean; position: Vec3Like; aborted: boolean }
export interface MineResult {
  mined: boolean
  block: string
  aborted: boolean
  pickedUp?: ItemStack[]
  reason?: string
}
export type CraftFailureReason =
  | 'unknown_item' | 'no_recipe_for_item' | 'missing_ingredients'
  | 'no_crafting_table_in_reach' | 'missing_ingredients_and_no_crafting_table_in_reach'
  | 'craft_failed'
export interface CraftResult {
  crafted: boolean
  count: number
  reason?: CraftFailureReason | string
  craftingTable?: { position: Vec3Like; distance: number } | null
  missing?: Array<{ name: string; need: number; have: number }>
}
export interface FindBlocksResult { blocks: BlockRef[]; unknownNames: string[] }
