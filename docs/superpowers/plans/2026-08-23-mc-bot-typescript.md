# mc-bot TypeScript Consolidation — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One Node/TypeScript process holding mineflayer, an MCP tool surface and an in-process reflex layer, driven by Hermes as the only LLM.

**Architecture:** Hermes spawns the process over MCP stdio. `bot/` owns mineflayer and exposes honest primitives. `reflex/` subscribes to bot events and preempts in-process. `mcp/` declares tools whose handler argument types are inferred from their Zod schemas. `chat/` pushes in-game chat to a Python Hermes plugin over a minimal unix socket. No bridge, no second LLM, no database.

**Tech Stack:** TypeScript (strict, `tsc` build), Node 22+, mineflayer 4.x, mineflayer-pathfinder (pinned git commit), `@modelcontextprotocol/sdk`, Zod, `node:test` + `tsx`, minecraft-data 1.21.4.

**Spec:** `docs/superpowers/specs/2026-08-23-mc-bot-typescript-design.md`

## Global Constraints

- **Minecraft 1.21.4**, Paper server, `online-mode=false`, localhost only.
- **mineflayer-pathfinder pinned to a git commit** (`git+https://github.com/PrismarineJS/mineflayer-pathfinder.git#d1f4d7fdbebc452f390a9bc8b64e9d8ebfdb9f95`) — the npm release is years stale and broken against 1.21.4. Pin in `package.json`, not only in the lockfile.
- **No file over ~200 lines.** Growth past that means the split is wrong.
- **No LLM call may originate in this repository.** Hermes is the only LLM.
- **Fake the data, not the library.** Tests use real `Movements`, real `AStar`, real `minecraft-data`; only `blockAt()` and bot state are faked. A stub that reimplements library behaviour is a plan violation.
- **Honest results over errors.** A primitive that legitimately fails returns a result saying so (`{arrived:false}`, `{mined:false}`), never a thrown error.
- **Live tests are opt-in** behind `MC_LIVE=1` and must never run in the default suite — they connect a bot and would kick a running one.
- TypeScript `strict: true`. No `any` except at documented mineflayer boundaries, with a comment naming why.

---

### Task 1: Project scaffold

**Files:**
- Create: `package.json`, `tsconfig.json`, `.gitignore`, `src/version.ts`, `test/version.test.ts`

**Interfaces:**
- Consumes: nothing
- Produces: `npm test` runs `node --test` over `test/**/*.test.ts` via tsx; `npm run build` emits `dist/`; `npm run typecheck` runs `tsc --noEmit`.

- [ ] **Step 1: Write the failing test**

```ts
// test/version.test.ts
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { VERSION } from '../src/version.ts'

test('package exposes a version string', () => {
  assert.match(VERSION, /^\d+\.\d+\.\d+$/)
})
```

- [ ] **Step 2: Run it and watch it fail**

Run: `npm test`
Expected: FAIL — cannot resolve `../src/version.ts`.

- [ ] **Step 3: Create the scaffold**

`package.json`:
```json
{
  "name": "mc-bot",
  "version": "0.1.0",
  "type": "module",
  "engines": { "node": ">=22" },
  "scripts": {
    "test": "node --import tsx --test test/**/*.test.ts",
    "test:live": "MC_LIVE=1 node --import tsx --test test/live/**/*.test.ts",
    "typecheck": "tsc --noEmit",
    "build": "tsc",
    "start": "node --import tsx src/main.ts"
  },
  "dependencies": {
    "@modelcontextprotocol/sdk": "^1.0.0",
    "mineflayer": "^4.20.0",
    "mineflayer-pathfinder": "git+https://github.com/PrismarineJS/mineflayer-pathfinder.git#d1f4d7fdbebc452f390a9bc8b64e9d8ebfdb9f95",
    "minecraft-data": "^3.0.0",
    "vec3": "^0.1.10",
    "zod": "^3.23.0"
  },
  "devDependencies": {
    "@types/node": "^22.0.0",
    "tsx": "^4.19.0",
    "typescript": "^5.6.0"
  }
}
```

`tsconfig.json`:
```json
{
  "compilerOptions": {
    "target": "ES2023",
    "module": "NodeNext",
    "moduleResolution": "NodeNext",
    "strict": true,
    "noUncheckedIndexedAccess": true,
    "allowImportingTsExtensions": true,
    "rewriteRelativeImportExtensions": true,
    "outDir": "dist",
    "skipLibCheck": true
  },
  "include": ["src/**/*.ts", "test/**/*.ts"]
}
```

`src/version.ts`:
```ts
export const VERSION = '0.1.0'
```

`.gitignore`:
```
node_modules/
dist/
server/paper/
*.log
```

- [ ] **Step 4: Install and run**

Run: `npm install && npm test && npm run typecheck`
Expected: 1 test passes, typecheck clean.

- [ ] **Step 5: Commit**

```bash
git add package.json package-lock.json tsconfig.json .gitignore src/version.ts test/version.test.ts
git commit -m "Scaffold the TypeScript project"
```

---

### Task 2: Canonical names

**Files:**
- Create: `src/bot/names.ts`, `test/bot/names.test.ts`

**Interfaces:**
- Produces: `canonicalName(name: string): string`

Models emit `oak_log`, `minecraft:oak_log` and `oak log` interchangeably — all three were observed live from different models. The registry is keyed on the bare name only, so without this, half a model fleet silently finds nothing.

- [ ] **Step 1: Write the failing test**

```ts
// test/bot/names.test.ts
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { canonicalName } from '../../src/bot/names.ts'

test('strips the default namespace and normalises spacing and case', () => {
  assert.equal(canonicalName('minecraft:oak_log'), 'oak_log')
  assert.equal(canonicalName('oak_log'), 'oak_log')
  assert.equal(canonicalName('oak log'), 'oak_log')
  assert.equal(canonicalName('  MINECRAFT:Oak_Log '), 'oak_log')
})
```

- [ ] **Step 2: Run it and watch it fail**

Run: `npm test -- test/bot/names.test.ts`
Expected: FAIL — module not found.

- [ ] **Step 3: Implement**

```ts
// src/bot/names.ts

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
```

- [ ] **Step 4: Run and pass**

Run: `npm test -- test/bot/names.test.ts`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/bot/names.ts test/bot/names.test.ts
git commit -m "Accept namespaced and spaced block ids"
```

---

### Task 3: Types

**Files:**
- Create: `src/bot/types.ts`
- Test: none (types only; Task 4 onward exercise them)

**Interfaces:**
- Produces:

```ts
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
export interface CraftResult {
  crafted: boolean
  count: number
  reason?: CraftFailureReason | string
  craftingTable?: { position: Vec3Like; distance: number } | null
  missing?: Array<{ name: string; need: number; have: number }>
}
export interface FindBlocksResult { blocks: BlockRef[]; unknownNames: string[] }
```

- [ ] **Step 1: Write the file exactly as above**

- [ ] **Step 2: Typecheck**

Run: `npm run typecheck`
Expected: clean.

- [ ] **Step 3: Commit**

```bash
git add src/bot/types.ts && git commit -m "Define the world-state and result types"
```

---

### Task 4: Connection and movements

**Files:**
- Create: `src/bot/connect.ts`, `test/bot/connect.test.ts`

**Interfaces:**
- Consumes: nothing
- Produces:
  - `resolveBotOptions(env?: NodeJS.ProcessEnv): { host: string; port: number; username: string }`
  - `groundMovements(bot: Bot, MovementsCtor?: typeof Movements): Movements`
  - `LEAF_FLOOR_PENALTY = 25`, `PATH_THINK_TIMEOUT_MS = 20000`
  - `createConnectedBot(opts?): Bot` — loads pathfinder, installs movements and think timeout on spawn

Two hard-won facts, both verified live:

1. **Leaves are standable.** Standability is `b.physical = boundingBox === 'block'`; every `*_leaves` qualifies. So in dense forest the cheapest route is over the canopy and the bot lives on the roof — mining air, losing drops, timing out on paths. `blocksToAvoid` does **not** fix this: it only feeds `b.safe` (may the bot move *through*), which leaves already fail. The mechanism is `exclusionAreasStep`.
2. **The penalty must be finite.** With an infinite/100 cost, a bot already on the canopy is stranded: `maxDropDown` rejects the drop off an oak, so every neighbour of its start is illegal. 25 makes a canopy step ~51 against ~1 on ground while staying under the engine's cost>100 hard reject.

- [ ] **Step 1: Write the failing tests**

```ts
// test/bot/connect.test.ts
import { test } from 'node:test'
import assert from 'node:assert/strict'
import minecraftData from 'minecraft-data'
import pathfinderPkg from 'mineflayer-pathfinder'
import { resolveBotOptions, groundMovements, LEAF_FLOOR_PENALTY, PATH_THINK_TIMEOUT_MS } from '../../src/bot/connect.ts'

const { Movements } = pathfinderPkg
const registry = minecraftData('1.21.4')

test('resolves connection options from the environment with sane defaults', () => {
  assert.deepEqual(resolveBotOptions({}), { host: '127.0.0.1', port: 25565, username: 'mc_agent' })
  assert.deepEqual(
    resolveBotOptions({ MC_HOST: 'example', MC_PORT: '1234', MC_USERNAME: 'bob' }),
    { host: 'example', port: 1234, username: 'bob' }
  )
})

test('a non-numeric port falls back to the default rather than NaN', () => {
  assert.equal(resolveBotOptions({ MC_PORT: 'banana' }).port, 25565)
})

test('standing on leaves is penalised but never impossible', () => {
  // Real Movements over the real registry; only blockAt is faked.
  const leafId = registry.blocksByName.oak_leaves!.id
  const bot: any = {
    registry,
    blockAt: () => ({ type: leafId, name: 'oak_leaves', boundingBox: 'block' }),
    entity: { position: { x: 0, y: 64, z: 0 } },
  }
  const moves = groundMovements(bot, Movements)
  assert.ok(Array.isArray(moves.exclusionAreasStep))
  const cost = moves.exclusionAreasStep
    .map((fn: any) => fn({ position: { offset: () => ({ x: 0, y: 63, z: 0 }) } }))
    .reduce((a: number, b: number) => a + b, 0)
  assert.equal(cost, LEAF_FLOOR_PENALTY)
  assert.ok(LEAF_FLOOR_PENALTY > 0 && LEAF_FLOOR_PENALTY < 100,
    'must be finite: an infinite penalty strands a bot already on the canopy')
})

test('the think budget beats the library default and fits under the tool timeout', () => {
  assert.ok(PATH_THINK_TIMEOUT_MS > 5000, 'the 5s default was the real cause of path timeouts')
  assert.ok(PATH_THINK_TIMEOUT_MS < 60000)
})
```

- [ ] **Step 2: Run and watch fail**

Run: `npm test -- test/bot/connect.test.ts`
Expected: FAIL — module not found.

- [ ] **Step 3: Implement `src/bot/connect.ts`**

```ts
import { createBot, type Bot } from 'mineflayer'
import pathfinderPkg from 'mineflayer-pathfinder'
const { pathfinder, Movements } = pathfinderPkg

export const LEAF_FLOOR_PENALTY = 25
export const PATH_THINK_TIMEOUT_MS = 20000

export function resolveBotOptions(env: NodeJS.ProcessEnv = process.env) {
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

export function groundMovements(bot: Bot, MovementsCtor: typeof Movements = Movements): Movements {
  const moves = new MovementsCtor(bot)
  const leafIds = new Set(
    Object.values(bot.registry.blocksByName)
      .filter((b: any) => typeof b?.name === 'string' && b.name.endsWith('_leaves'))
      .map((b: any) => b.id)
  )
  if (leafIds.size > 0 && Array.isArray((moves as any).exclusionAreasStep)) {
    ;(moves as any).exclusionAreasStep.push((block: any) => {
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
```

- [ ] **Step 4: Run and pass**

Run: `npm test -- test/bot/connect.test.ts && npm run typecheck`

- [ ] **Step 5: Commit**

```bash
git add src/bot/connect.ts test/bot/connect.test.ts
git commit -m "Connect the bot and keep it off the tree canopy"
```

---

### Task 5: Perception

**Files:**
- Create: `src/bot/perception.ts`, `test/bot/perception.test.ts`

**Interfaces:**
- Consumes: `canonicalName`, types from Task 3
- Produces:
  - `worldState(bot: Bot): WorldState`
  - `findBlocks(bot: Bot, params: { names: string | string[]; radius?: number; count?: number }): FindBlocksResult`
  - `NOTABLE_CACHE_TTL_MS = 500`

Requirements:
- `radius` defaults 32, clamped [1, 64]; `count` defaults 16, clamped [1, 256]. Results nearest-first. Unknown names go to `unknownNames`, never thrown.
- `notableBlocks` counts a curated list (all `*_log`, all ores, water, lava, crafting_table, furnace, chest) within 16, cached per bot for `NOTABLE_CACHE_TTL_MS`, `{}` on any failure. Stone and dirt are excluded deliberately — they swamp the count and the report is read on every turn.
- `standingOn` is the block name under the feet, `null` in air. This is what lets a caller tell land from canopy from midair.
- An entity can exist without a `position` mid-spawn; filter before mapping or one bad entity takes down the whole snapshot.

- [ ] **Step 1: Write failing tests** covering: nearest-first ordering with real distances; unknown names reported not thrown; `standingOn` for grass / leaves / air; `notableBlocks` returns `{}` when the scan throws; an entity with no `position` does not break the snapshot.

```ts
// test/bot/perception.test.ts — excerpt; write all five cases
import { test } from 'node:test'
import assert from 'node:assert/strict'
import minecraftData from 'minecraft-data'
import { findBlocks, worldState } from '../../src/bot/perception.ts'

const registry = minecraftData('1.21.4')

function fakeBot(overrides: any = {}) {
  return {
    registry,
    entity: { position: { x: 0.5, y: 64, z: 0.5 }, onGround: true, velocity: { y: 0 } },
    health: 20, food: 20, oxygenLevel: 20,
    inventory: { items: () => [] },
    entities: {},
    blockAt: () => null,
    findBlocks: () => [],
    ...overrides,
  } as any
}

test('unknown block names are reported, not thrown', () => {
  const result = findBlocks(fakeBot(), { names: ['oak_log', 'not_a_block'] })
  assert.deepEqual(result.unknownNames, ['not_a_block'])
})

test('a positionless entity does not break the snapshot', () => {
  const bot = fakeBot({ entities: { 1: { name: 'zombie', kind: 'Hostile mobs' } } })
  assert.doesNotThrow(() => worldState(bot))
})
```

- [ ] **Step 2: Run and watch fail.** Run: `npm test -- test/bot/perception.test.ts`
- [ ] **Step 3: Implement `src/bot/perception.ts`** to satisfy them, keeping the file under 200 lines.
- [ ] **Step 4: Run and pass.** Run: `npm test -- test/bot/perception.test.ts && npm run typecheck`
- [ ] **Step 5: Commit**

```bash
git add src/bot/perception.ts test/bot/perception.test.ts
git commit -m "Read the world: state, block search, ambient block counts"
```

---

### Task 6: Movement

**Files:**
- Create: `src/bot/movement.ts`, `test/bot/movement.test.ts`

**Interfaces:**
- Produces:
  - `moveTo(bot: Bot, p: Vec3Like): Promise<MoveResult>`
  - `abort(bot: Bot): Promise<{ aborted: true; wasActive: boolean }>`

**`goto()` resolves — it does not reject — when no path exists.** Pathfinder's best-node tracking never improves past the start node and `noPathListener` short-circuits on an empty path. So reporting `arrived: true` after `goto()` resolves is a lie whenever the bot never moved. Verify actual proximity (within 2 blocks) before claiming arrival.

An external `abort` makes `goto()` reject with `GoalChanged`/`PathStopped`. That is the reflex layer seizing control, not a failure: resolve `{arrived:false, aborted:true}` promptly rather than surfacing an error. `NoPath`/`Timeout` still propagate.

- [ ] **Step 1: Write the failing tests** — arrival verified by proximity not by resolution; `GoalChanged` becomes `aborted:true`; a genuine pathfinder error still throws; `abort` on an idle bot returns `wasActive:false` and does not throw.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Move honestly: verify arrival, treat abort as preemption"`

---

### Task 7: Mining

**Files:**
- Create: `src/bot/mining.ts`, `test/bot/mining.test.ts`

**Interfaces:**
- Consumes: `moveTo` semantics (Task 6)
- Produces: `mine(bot: Bot, p: Vec3Like): Promise<MineResult>`

Sequence, following what `mineflayer-collectblock` does:
1. Approach with `GoalLookAtBlock(pos, bot.world, { reach: 4 })` — a bad stance repositions itself; a good one resolves instantly.
2. If still out of reach afterwards, refuse: `{mined:false, reason:'out_of_reach'}`. Do not swing at whatever is in front.
3. Dig. `bot.stopDigging()` (i.e. reflex abort) rejects with `Error('Digging aborted')` — return `{mined:false, aborted:true}`, do not throw.
4. Re-read the block: `bot.dig()` resolving does not prove the server accepted the break.
5. **Walk onto the drop** with `GoalFollow(entity, 0)`, timeout-guarded, and report the measured inventory gain as `pickedUp`.

Step 5 is not optional polish. Mining a log and *having* a log are the same operation to any caller: mining from above drops the item out of pickup range, and three separate models were blamed for "losing" wood that the bot had genuinely mined.

- [ ] **Step 1: Write the failing tests** — mining air returns `{mined:false, block:'air'}`; out-of-reach refuses without digging; `Digging aborted` becomes `aborted:true`; a successful dig reports `pickedUp` from the measured inventory delta.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Mine a block and actually keep it"`

---

### Task 8: Crafting

**Files:**
- Create: `src/bot/crafting.ts`, `test/bot/crafting.test.ts`

**Interfaces:**
- Produces: `craft(bot: Bot, params: { item: string; count?: number }): Promise<CraftResult>`

Rules:
- `recipesFor(id, null, 1, null)` finds 2x2 recipes; passing a crafting-table block finds 3x3 ones. **Planks, sticks and the crafting table itself need no table** — verified live from an inventory of nothing but logs.
- Look for a nearby table **independently** of recipe satisfiability, so the failure can name which problem occurred.
- Return the **measured inventory delta**, never the requested count.
- Failure shape: `{crafted:false, count:0, reason, craftingTable, missing}` where `missing` is `[{name, need, have}]`.

The single merged reason string this replaces (`no_satisfiable_recipe_or_no_crafting_table_in_reach`) sent an agent into an hour-long refusal loop and was then written into its long-term memory as a permanent false belief that crafting was broken. Diagnosability is the feature.

- [ ] **Step 1: Write the failing tests** using mineflayer's **real** `recipesFor` over the real 1.21.4 registry, simulating only the window click. Cover: planks from a log with no table; the table itself with no table; `missing_ingredients` naming the shortfall; `no_crafting_table_in_reach` for a pickaxe with materials but no table; `unknown_item`.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Craft with diagnosable failures"`

---

### Task 9: Consume and place

**Files:**
- Create: `src/bot/consume.ts`, `test/bot/consume.test.ts`

**Interfaces:**
- Produces:
  - `eat(bot: Bot): Promise<{ ate: boolean; item?: string; reason?: string }>`
  - `place(bot: Bot, p: Vec3Like & { item: string }): Promise<{ placed: boolean; reason?: string }>`

`place` returns `{placed:false, reason}` when the spot is occupied, out of reach, or unsupported — never a silent `true`. Item names go through `canonicalName`.

- [ ] **Step 1: Write the failing tests** — eating with no food returns `{ate:false, reason:'no_food'}`; placing an item not held reports it; a successful place reports `true`.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Eat and place, reporting failure honestly"`

---

### Task 10: Reflex triggers

**Files:**
- Create: `src/reflex/triggers.ts`, `test/reflex/triggers.test.ts`

**Interfaces:**
- Consumes: `WorldState`
- Produces:
  - `type TriggerName = 'drowning' | 'falling' | 'lowHpCombat' | 'hostileNearby' | 'hunger'`
  - `TRIGGER_PRIORITY: readonly TriggerName[]` — that exact order, highest first
  - `detect(ws: WorldState, previousHealth: number | null): TriggerName | null`
  - `HOSTILE_TRIGGER_RADIUS = 4`

Thresholds: `air < 5`; falling more than 3 blocks with nothing below; health drop > 4 since the previous observation, or health < 6; a hostile within 4; food < 6.

These are **pure functions** — no bot handle, no IO. That is what makes them one-line tests, and it is the main structural improvement over the previous reflex implementation.

**Documented deviation:** the hostile trigger fires on distance alone. Pinned mineflayer exposes `canSeeBlock()` for blocks only and has no reliable entity line-of-sight check; a hand-rolled raycast would invent eye-height and hitbox assumptions. Erring toward fleeing a creeper behind a wall beats missing one in the open.

- [ ] **Step 1: Write the failing tests** — each trigger fires at its threshold and not below it; priority order resolves conflicts (drowning beats hostile); a partial `WorldState` degrades to `null` rather than throwing.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Detect danger as pure predicates"`

---

### Task 11: Reflex mitigations and runner

**Files:**
- Create: `src/reflex/mitigations.ts`, `src/reflex/runner.ts`, `test/reflex/runner.test.ts`

**Interfaces:**
- Consumes: `detect`, `TRIGGER_PRIORITY`, `abort`, `moveTo`, `eat`
- Produces:
  - `mitigate(bot: Bot, trigger: TriggerName, ws: WorldState): Promise<{ action: string; result?: unknown }>`
  - `class ReflexRunner { constructor(bot: Bot, opts?: { cooldownMs?: number }); start(): void; isRunning(): boolean; recentEvents(): ReflexEvent[] }`
  - `interface ReflexEvent { trigger: TriggerName; action: string; position: Vec3Like; timestamp: number; counted: boolean }`

Behaviour:
- The runner subscribes to mineflayer's `health` and `physicsTick` events rather than polling. There is no transport, so there is no timeout budget and no risk of a reflex call queueing behind a `moveTo`.
- On firing: **abort first**, then mitigate. Aborting makes the in-flight `moveTo` resolve `{aborted:true}`, which the caller must treat as an observation and not a failure.
- A retrigger cooldown (default 5s) gates **only** counting and event recording — mitigation runs on every tick the condition holds. Gating the mitigation itself means a bot that walks back into a creeper gets no response for the rest of the window, which is exactly when it dies.
- **No `stop()` method exists.** The safety layer is not stoppable by design. Provide `_shutdownForTests()` only, and assert in a test that `stop` and `close` are absent.
- Low HP with no sudden drop resolves to eat-then-flee; a sudden drop flees immediately (stopping to eat under attack is wrong).

- [ ] **Step 1: Write the failing tests** — abort precedes mitigation; a persisting danger keeps mitigating while counting once; the cooldown expiring counts again; `stop`/`close` absent; the runner survives a mitigation that throws.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Run the safety layer in-process, preempting directly"`

---

### Task 12: MCP tool definitions

**Files:**
- Create: `src/mcp/tools/index.ts` and one file per tool under `src/mcp/tools/`
- Test: `test/mcp/tools.test.ts`

**Interfaces:**
- Produces:
  - `interface ToolDef<S extends z.ZodTypeAny> { name: string; description: string; schema: S; handler(ctx: ToolContext, args: z.infer<S>): Promise<unknown> }`
  - `interface ToolContext { bot: Bot; reflex: ReflexRunner }`
  - `ALL_TOOLS: ToolDef<any>[]`

Nine tools: `move_to`, `mine`, `place`, `craft`, `eat`, `abort`, `get_world_state`, `find_blocks`, `get_status`.

**The handler's argument type is inferred from the schema** (`z.infer<S>`). This is the whole point: the previous system shipped a tool called with an argument it never declared, and it only surfaced at runtime against a live model. Here it is a compile error.

`abort` deliberately takes **no** approach or filter parameter of any kind — a stop button that anything can refuse is not a stop button.

`get_status` returns hp, food, position and `reflex.recentEvents()`, degrading each field to `'unknown'` if the bot is disconnected rather than throwing.

- [ ] **Step 1: Write the failing tests** — every tool in `ALL_TOOLS` has a unique name, a description, and a schema; a handler receiving a bad argument shape is rejected by the schema before dispatch; `abort`'s schema has no properties.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement each tool as `{ name, description, schema, handler }`, one file each.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Declare the tool surface with schema-inferred handlers"`

---

### Task 13: MCP server

**Files:**
- Create: `src/mcp/server.ts`, `test/mcp/server.test.ts`

**Interfaces:**
- Consumes: `ALL_TOOLS`, `ToolContext`
- Produces: `buildServer(ctx: ToolContext): Server`, `serveStdio(server: Server): Promise<void>`

Requirements:
- Registers every tool from `ALL_TOOLS`; `tools/list` returns all nine with their JSON schemas (converted from Zod).
- `tools/call` validates, dispatches, and returns the handler's result as JSON text content.
- **No exception ever reaches Hermes.** Unknown tool, invalid arguments, a disconnected bot and an internal throw all become an `isError` result carrying a readable reason.
- Dispatch must not block the event loop for the duration of a tool call — `move_to` can legitimately take 60s, during which `get_status` and `abort` must still be answerable.

- [ ] **Step 1: Write the failing tests** — `tools/list` returns nine; a call to an unknown tool is `isError` not a throw; bad arguments are `isError`; a slow tool does not prevent a concurrent one from completing.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Serve the tools over MCP stdio"`

---

### Task 14: Chat socket

**Files:**
- Create: `src/chat/server.ts`, `test/chat/server.test.ts`

**Interfaces:**
- Produces: `startChatServer(bot: Bot, socketPath: string): Promise<{ close(): Promise<void> }>`

Protocol — newline-delimited JSON, deliberately minimal:

Server to client (push):
```json
{"event":"ready","username":"mc_agent"}
{"event":"chat","username":"glitchxx0","message":"hermes get wood","timestamp":1787164341.3}
```
Client to server:
```json
{"type":"say","message":"on it"}
```

Requirements:
- The bot's own messages are never echoed back, or the agent talks to itself.
- `say` splits at 250 characters (the wire limit is 256), queues at one line per second across calls (Paper kicks on rapid chat), and flattens markdown — **leaving underscores alone**, because every Minecraft identifier depends on them and stripping `_` as italics turns `oak_log` into `oaklog`.
- A client disconnecting mid-write never affects the bot or other clients.
- Multiple subscribers are supported; a slow one must not block the others.

- [ ] **Step 1: Write the failing tests** — own-message suppression; long-message splitting; one-per-second pacing across separate calls; markdown flattened but underscores preserved; a client dying mid-stream does not throw.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Push in-game chat over a minimal socket"`

---

### Task 15: Entry point

**Files:**
- Create: `src/main.ts`, `test/main.test.ts`

**Interfaces:**
- Consumes: everything above
- Produces: `main(): Promise<void>`, `buildRuntime(opts?): Promise<{ bot; reflex; chat; server }>`

Wiring order matters:
1. Connect the bot.
2. Start the reflex runner.
3. Start the chat socket.
4. Serve MCP on stdio.

**Nothing may write to stdout except MCP JSON-RPC.** Logs go to stderr; a stray `console.log` corrupts the protocol stream.

**A bot that cannot connect must not kill the process.** It reconnects with exponential backoff while the MCP server keeps serving, and tools return `{error: "bot not connected, reconnecting"}`. Exiting would end Hermes' session — and the previous system's habit of exiting is what made spawn races possible.

- [ ] **Step 1: Write the failing tests** — a failing connection still yields a serving MCP surface; the reflex runner is started; nothing writes to stdout during startup.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Wire the runtime together"`

---

### Task 16: Hermes plugin

**Files:**
- Create: `hermes-plugin/minecraft/plugin.yaml`, `hermes-plugin/minecraft/adapter.py`, `hermes-plugin/minecraft/__init__.py`, `hermes-plugin/minecraft/README.md`, `hermes-plugin/minecraft/tests/`

**Interfaces:**
- Consumes: the chat socket protocol from Task 14
- Produces: a Hermes platform named `minecraft`

Split the previous 849-line adapter along its seams — protocol client, connection supervisor with backoff, platform adapter — none over ~200 lines.

Requirements:
- Connects to the chat socket, subscribes, turns `chat` events into Hermes messages, and sends replies as `say`.
- Reconnects with jittered exponential backoff (1s → 30s). A Minecraft outage must not become a reconnect storm.
- A trigger prefix is **required by default** (`hermes`, `!`), or every word any player types becomes an LLM turn.
- Registers a `platform_hint` telling the model to answer in one short plain-text line without markdown — chat is not a document.
- **Security, stated in the README, not buried:** with `online-mode=false`, in-game usernames are unauthenticated. Anyone who can reach the port can join under an allowlisted name and command the agent, and through it the tools on this machine. The allowlist is spam control, not authentication. Keep the server on localhost.

- [ ] **Step 1: Write the failing tests** against a fake socket server speaking the pinned protocol — prefix gating, reconnect backoff bounded, malformed lines survived, own-echo ignored.
- [ ] **Step 2: Run and watch fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run and pass.**
- [ ] **Step 5: Commit** — `git commit -m "Bridge in-game chat to Hermes"`

---

### Task 17: Live tests, scripts and docs

**Files:**
- Create: `test/live/bot.live.test.ts`, `server/setup_paper_server.sh`, `scripts/mc-stack.sh`, `README.md`, `docs/hermes.md`

**Interfaces:**
- Consumes: everything
- Produces: a repository someone else can run

Live tests, all gated on `MC_LIVE=1` and never in the default suite:
- Build a tree over RCON, teleport the bot onto the canopy, require it to descend and mine from the ground.
- Mine a log and assert the drop is actually banked.
- Craft planks → table → pickaxe from an inventory of nothing but logs.
- Summon a hostile and assert the reflex fires and preempts an in-flight move.

`scripts/mc-stack.sh` starts and stops Paper and Hermes in the right order: Paper must accept connections before the agent starts, and Paper gets SIGTERM with a wait, never SIGKILL, because a hard kill during a chunk save risks the world.

`README.md` covers clone → run → turn off in under 120 lines, and carries the known gaps honestly: no line of sight, no persistent bot, no structural hard block.

- [ ] **Step 1: Write the live tests (do not run them without a server).**
- [ ] **Step 2: Write the scripts and docs.**
- [ ] **Step 3: Run the full default suite and typecheck.** Run: `npm test && npm run typecheck`
- [ ] **Step 4: Commit** — `git commit -m "Add live tests, stack script and docs"`

---

## Self-Review

**Spec coverage:** §3 architecture → Tasks 4–15; §3 module contracts → the file layout of Tasks 4–14; §4 data flow → Tasks 13 (tool call), 11 (preemption), 14 (chat); §5 error handling → Tasks 6–9 (honest results), 13 (structured errors), 15 (reconnect); §6 testing → every task's real-library tests plus Task 17 (live); §7 removals → nothing in this plan resurrects the failure index, OmniRoute, SQLite or a second transport; §8 carried-over knowledge → Task 4 (leaf penalty, think timeout), 6 (proximity check), 7 (drop collection), 8 (craft diagnostics), 2 (namespaced ids); §9 known gaps → Task 10 (LoS deviation), Task 17 (README).

**Type consistency:** `WorldState`, `MoveResult`, `MineResult`, `CraftResult`, `FindBlocksResult` are defined once in Task 3 and referenced by exact name thereafter. `ToolDef`/`ToolContext` are defined in Task 12 and consumed in Task 13. `ReflexEvent` is defined in Task 11 and consumed by `get_status` in Task 12. Trigger names are `camelCase` in code (`lowHpCombat`) and tool names `snake_case` on the wire (`get_world_state`), consistently.

**Placeholders:** none — Tasks 5–17 specify behaviour, file paths, interfaces and test cases explicitly. Tasks 1–4 carry full code because they establish the patterns everything else follows.
