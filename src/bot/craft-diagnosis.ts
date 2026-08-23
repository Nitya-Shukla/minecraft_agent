import type { Bot } from 'mineflayer'
import type { Recipe } from 'prismarine-recipe'
import type { CraftFailureReason, CraftResult, Vec3Like } from './types.ts'

interface DiagnoseParams {
  bot: Bot
  recipes: Recipe[]
  desired: number
  inReach: boolean
  craftingTable: { position: Vec3Like; distance: number } | null
}

interface ClassifiedRecipe {
  ingredientsOk: boolean
  tableOk: boolean
  missing: Array<{ name: string; need: number; have: number }>
}

/**
 * Ingredient shortfall and table need are checked independently for a
 * single recipe, mirroring the real per-execution math `bot.craft` itself
 * uses (`craftCount` executions, each consuming `recipe.delta`) rather than
 * the desired output count directly -- one execution of the plank recipe
 * yields four planks, so "need 8 planks" means `craftCount = 2`, not 8.
 */
function classify(bot: Bot, recipe: Recipe, desired: number, inReach: boolean): ClassifiedRecipe {
  const craftCount = Math.ceil(desired / recipe.result.count)
  const missing: Array<{ name: string; need: number; have: number }> = []
  for (const ingredient of recipe.delta) {
    if (ingredient.count >= 0) continue // only consumed ingredients (negative delta) are a requirement
    const need = -ingredient.count * craftCount
    const have = bot.inventory.count(ingredient.id, ingredient.metadata)
    if (have < need) {
      missing.push({ name: bot.registry.items[ingredient.id]?.name ?? String(ingredient.id), need, have })
    }
  }
  return { ingredientsOk: missing.length === 0, tableOk: !recipe.requiresTable || inReach, missing }
}

/** Total units short across a recipe's missing ingredients -- used to pick
 *  the recipe actually worth reporting when an item has several (e.g. a
 *  stick can be made from any of a dozen plank species): the one the
 *  caller is closest to satisfying, not just the first one found. */
function shortfall(missing: ClassifiedRecipe['missing']): number {
  return missing.reduce((sum, m) => sum + (m.need - m.have), 0)
}

function closestToSatisfiable(candidates: ClassifiedRecipe[]): ClassifiedRecipe {
  // Guarded by callers: never invoked with an empty list.
  return candidates.reduce((best, c) => (shortfall(c.missing) < shortfall(best.missing) ? c : best))
}

/**
 * Diagnoses why nothing in `recipes` was usable, the way the brief
 * demands: ingredient shortfall and table absence are genuinely different
 * problems and must never collapse into the previous system's single
 * `no_satisfiable_recipe_or_no_crafting_table_in_reach` string. `recipes`
 * is the full candidate set for the item regardless of current inventory or
 * table state (see `bot.recipesAll(id, null, true)` in `crafting.ts`), so
 * every entry is classified independently here.
 *
 * When recipes disagree -- one recipe would work if only a table were
 * closer, another would work if only ingredients were topped up -- a
 * single-problem recipe is reported over a doubly-broken one, since it
 * names the one thing actually standing between the caller and success.
 * Only when every recipe has both problems does the combined reason apply.
 * Within a category, the recipe with the smallest total shortfall is
 * reported, so a caller holding one oak plank short of a stick sees "need 2
 * oak_planks, have 1" rather than an arbitrary other wood species it has
 * none of at all.
 */
export function diagnoseCraftFailure(params: DiagnoseParams): CraftResult {
  const { bot, recipes, desired, inReach, craftingTable } = params
  const classified = recipes.map((recipe) => classify(bot, recipe, desired, inReach))

  const tableOnly = classified.filter((c) => c.ingredientsOk && !c.tableOk)
  if (tableOnly.length > 0) {
    return { crafted: false, count: 0, reason: 'no_crafting_table_in_reach', craftingTable }
  }

  const ingredientsOnly = classified.filter((c) => !c.ingredientsOk && c.tableOk)
  if (ingredientsOnly.length > 0) {
    return {
      crafted: false,
      count: 0,
      reason: 'missing_ingredients',
      craftingTable,
      missing: closestToSatisfiable(ingredientsOnly).missing,
    }
  }

  // Every remaining recipe (usable.length === 0 ruled out anything fully
  // satisfiable, and the two filters above ruled out single-problem
  // recipes) is short on both fronts.
  const reason: CraftFailureReason = 'missing_ingredients_and_no_crafting_table_in_reach'
  return { crafted: false, count: 0, reason, craftingTable, missing: closestToSatisfiable(classified).missing }
}
