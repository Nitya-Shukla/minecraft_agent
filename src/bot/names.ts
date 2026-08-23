/**
 * `minecraft:oak_log`, `oak_log` and `oak log` are all correct ways to name a
 * block -- the namespaced form is canonical in commands and data packs -- but
 * the registry is keyed on the bare name. Which form a model emits is a coin
 * flip: in one comparison, two models answered `oak_log` while two answered
 * `minecraft:oak_log`, and a small local model answered `oak log`.
 */
export function canonicalName(name: string): string {
  return name.trim().toLowerCase().replace(/^minecraft:/, '').replace(/\s+/g, '_')
}
