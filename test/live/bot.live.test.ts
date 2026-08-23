// test/live/bot.live.test.ts
//
// Live tests: a REAL mc-bot process (spawned exactly the way Hermes spawns
// it -- `node --import tsx src/main.ts` over stdio MCP, see package.json's
// `start` script and design spec section 3) talking to a REAL Paper server
// via mineflayer, with the world mutated out from under it over RCON. No
// fakes anywhere in this file: real pathfinding, real recipes, real block
// updates, real reflex loop running inside the spawned process.
//
// Never runs by accident. `npm test`'s glob (`test/**/*.test.ts`) DOES
// pick this file up structurally -- confirmed while writing this file --
// so the guard is this module's own `node:test` `{skip}` option, not file
// discovery. Every test below is registered through the local `test()`
// wrapper, which skips (not fails, not hangs) unless `MC_LIVE=1` is set,
// matching `package.json`'s already-wired `test:live` script:
//   "test:live": "MC_LIVE=1 node --import tsx --test \"test/live/**/*.test.ts\""
//
// Requires a running Paper server with RCON enabled (server/setup_paper_server.sh
// writes exactly this contract) before running `npm run test:live`.
import { test as nodeTest } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { rconCommands, rconCommand } from './rcon-client.ts'
import type { Vec3Like, WorldState, MoveResult, MineResult, CraftResult } from '../../src/bot/types.ts'
import type { StatusResult } from '../../src/mcp/tools/get-status.ts'

const SKIP = process.env.MC_LIVE === '1' ? false : 'connects a real bot to a live Minecraft server; opt in with MC_LIVE=1 (see npm run test:live)'
const test = (name: string, fn: () => Promise<void>) => nodeTest(name, { skip: SKIP }, fn)

const REPO_ROOT = fileURLToPath(new URL('../../', import.meta.url))

// A distinct, throwaway username -- never the default `mc_agent` a real
// Hermes session would use -- so these tests can never kick a bot someone
// else is actually using against the same server.
const BOT_USERNAME = 'mc_bot_live_test'

// How long to wait for the spawned process to actually connect and spawn
// in-world before giving up on a test (chunk generation on a first-ever
// visit to a coordinate can be slow).
const READY_TIMEOUT_MS = 30000

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function distance(a: Vec3Like, b: Vec3Like): number {
  return Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z)
}

// --- driving the real MCP server over real stdio ---------------------------

interface LiveBot {
  client: Client
  close(): Promise<void>
}

/**
 * Spawns a real `mc-bot` process the same way `package.json`'s `start`
 * script does, and connects a real MCP `Client` to it over stdio -- the
 * same transport Hermes itself uses (design spec section 3). Deliberately
 * not an in-process `buildRuntime()` import: the point of a *live* test is
 * to prove the whole spawned-process contract works, not just the
 * functions underneath it.
 */
async function spawnMcBot(): Promise<LiveBot> {
  const tmpDir = mkdtempSync(path.join(os.tmpdir(), 'mc-bot-live-'))
  const env: Record<string, string> = {}
  for (const [key, value] of Object.entries(process.env)) {
    if (value !== undefined) env[key] = value
  }
  env.MC_USERNAME = BOT_USERNAME
  env.MC_HOST = env.MC_HOST ?? '127.0.0.1'
  env.MC_PORT = env.MC_PORT ?? '25565'
  env.MC_CHAT_SOCKET = path.join(tmpDir, 'chat.sock')

  const transport = new StdioClientTransport({
    command: 'node',
    args: ['--import', 'tsx', 'src/main.ts'],
    cwd: REPO_ROOT,
    env,
  })
  const client = new Client({ name: 'mc-bot-live-test-client', version: '0.1.0' }, { capabilities: {} })
  await client.connect(transport)

  return {
    client,
    async close() {
      try {
        await client.close()
      } finally {
        rmSync(tmpDir, { recursive: true, force: true })
      }
    },
  }
}

/** Calls a tool and parses the JSON `mcp/server.ts`'s `ok()` produced. */
async function callTool<T>(client: Client, name: string, args: object = {}): Promise<T> {
  const result = await client.callTool({ name, arguments: args as Record<string, unknown> })
  if (result.isError) {
    const content = result.content as Array<{ type: string; text: string }>
    throw new Error(`${name} returned isError: ${content[0]?.text}`)
  }
  const content = result.content as Array<{ type: string; text: string }>
  return JSON.parse(content[0]!.text) as T
}

/**
 * Polls `get_status` until the bot has genuinely spawned in-world (a real
 * position, not the disconnected placeholder's `'unknown'`) or gives up.
 * `buildRuntime` answers MCP requests immediately regardless of whether
 * the underlying mineflayer connection has finished logging in, so a tool
 * call issued the instant the client connects would race the real login.
 */
async function waitUntilReady(client: Client): Promise<Vec3Like> {
  const deadline = Date.now() + READY_TIMEOUT_MS
  for (;;) {
    const status = await callTool<StatusResult>(client, 'get_status')
    if (status.position !== 'unknown' && typeof status.health === 'number') {
      return status.position
    }
    if (Date.now() > deadline) {
      throw new Error(`bot never became ready within ${READY_TIMEOUT_MS}ms (last status: ${JSON.stringify(status)})`)
    }
    await sleep(500)
  }
}

// --- scenario 1: canopy descent + mine from the ground ----------------------
//
// Reproduces the live failure this design's §8 documents: a bot placed on
// a tree's canopy must route DOWN to the ground (not stay on the leaves,
// mining air), then mine the trunk from a reachable stance and actually
// bank the drop. Ported from the previous implementation's
// primitives.integration.test.mjs canopy test, driven here through the
// real MCP tool surface instead of a raw JSON-RPC leaf call.
test('a bot placed on a tree canopy descends to the ground, mines the trunk, and banks the drop', async () => {
  const live = await spawnMcBot()
  let cleanup: string[] = []
  try {
    const start = await waitUntilReady(live.client)
    const bx = Math.floor(start.x) + 10
    const bz = Math.floor(start.z) + 10
    const py = Math.floor(start.y) + 8 // build in open air, clear of local terrain

    cleanup = [`fill ${bx - 3} ${py} ${bz - 3} ${bx + 3} ${py + 6} ${bz + 3} minecraft:air`]
    await rconCommands([
      `fill ${bx - 3} ${py} ${bz - 3} ${bx + 3} ${py + 6} ${bz + 3} minecraft:air`,
      `fill ${bx - 3} ${py} ${bz - 3} ${bx + 3} ${py} ${bz + 3} minecraft:grass_block`,
      `fill ${bx} ${py + 1} ${bz} ${bx} ${py + 3} ${bz} minecraft:oak_log`,
      `fill ${bx - 1} ${py + 4} ${bz - 1} ${bx + 1} ${py + 4} ${bz + 1} minecraft:oak_leaves[persistent=true]`,
      `tp ${BOT_USERNAME} ${bx + 0.5} ${py + 5} ${bz + 0.5}`,
    ])
    await sleep(1500)

    // 1. move_to a ground target must route DOWN off the canopy, not get
    //    stuck standing on the leaves.
    const groundTarget: Vec3Like = { x: bx + 3, y: py + 1, z: bz + 3 }
    const moveRes = await callTool<MoveResult>(live.client, 'move_to', groundTarget)
    assert.equal(moveRes.arrived, true, `expected to reach the platform, got ${JSON.stringify(moveRes)}`)
    assert.ok(moveRes.position.y <= py + 2.5, `expected ground level, not the canopy: ${JSON.stringify(moveRes.position)}`)

    const groundState = await callTool<WorldState>(live.client, 'get_world_state')
    assert.equal(groundState.standingOn, 'grass_block', `expected to be standing on land, got ${JSON.stringify(groundState.standingOn)}`)

    // 2. Back onto the canopy, then mine the trunk. mine() must reposition
    //    to a reachable stance, break the log, and walk onto the drop.
    await rconCommands([`tp ${BOT_USERNAME} ${bx + 0.5} ${py + 5} ${bz + 0.5}`])
    await sleep(1000)

    const before = await callTool<WorldState>(live.client, 'get_world_state')
    const logsBefore = before.inventory.filter((i) => i.name === 'oak_log').reduce((s, i) => s + i.count, 0)

    const mineRes = await callTool<MineResult>(live.client, 'mine', { x: bx, y: py + 1, z: bz })
    assert.equal(mineRes.mined, true, `expected the trunk to be mined, got ${JSON.stringify(mineRes)}`)
    assert.ok(
      (mineRes.pickedUp ?? []).some((i) => i.name === 'oak_log' && i.count >= 1),
      `expected the oak_log drop to be picked up, got ${JSON.stringify(mineRes)}`
    )

    const after = await callTool<WorldState>(live.client, 'get_world_state')
    const logsAfter = after.inventory.filter((i) => i.name === 'oak_log').reduce((s, i) => s + i.count, 0)
    assert.ok(logsAfter > logsBefore, `mined log must be IN the inventory (before=${logsBefore}, after=${logsAfter})`)
    assert.ok(after.position.y <= py + 2.5, `mining must happen from the ground, not the canopy: ${JSON.stringify(after.position)}`)
  } finally {
    await rconCommands(cleanup).catch(() => {})
    await live.close()
  }
})

// --- scenario 2: mine a log and the drop is actually banked -----------------
//
// A plainer, ground-level counterpart to scenario 1: isolates "mining a
// block and having its drop in the inventory are the same operation"
// (design spec §8) from the canopy-specific pathfinding behaviour above.
test('mining a placed log actually banks the drop in the inventory', async () => {
  const live = await spawnMcBot()
  let logPos: Vec3Like | null = null
  try {
    const start = await waitUntilReady(live.client)
    const fx = Math.floor(start.x)
    const fy = Math.floor(start.y)
    const fz = Math.floor(start.z)
    logPos = { x: fx + 2, y: fy, z: fz }

    await rconCommands([`setblock ${logPos.x} ${logPos.y} ${logPos.z} minecraft:oak_log`])
    await sleep(1500)

    const before = await callTool<WorldState>(live.client, 'get_world_state')
    const logsBefore = before.inventory.filter((i) => i.name === 'oak_log').reduce((s, i) => s + i.count, 0)

    const mineRes = await callTool<MineResult>(live.client, 'mine', logPos)
    assert.equal(mineRes.mined, true, `expected the log to be mined, got ${JSON.stringify(mineRes)}`)
    assert.ok(
      (mineRes.pickedUp ?? []).some((i) => i.name === 'oak_log'),
      `mine() must report the drop as picked up, got ${JSON.stringify(mineRes)}`
    )

    const after = await callTool<WorldState>(live.client, 'get_world_state')
    const logsAfter = after.inventory.filter((i) => i.name === 'oak_log').reduce((s, i) => s + i.count, 0)
    assert.ok(logsAfter > logsBefore, `expected the drop banked in the real inventory: before=${logsBefore}, after=${logsAfter}`)
  } finally {
    if (logPos) await rconCommand(`setblock ${logPos.x} ${logPos.y} ${logPos.z} minecraft:air`).catch(() => {})
    await live.close()
  }
})

// --- scenario 3: craft chain from nothing but logs ---------------------------
//
// planks -> sticks -> table (crafted, then PLACED -- crafting a table only
// puts the item in the inventory, it does not appear in the world) ->
// pickaxe, starting from an inventory holding nothing but oak_log. This is
// the "no_satisfiable_recipe_or_no_crafting_table_in_reach" regression
// class from design spec §5, run end to end for real: real recipesFor,
// real findBlock, real window clicks, real placeBlock.
test('crafts planks, a table, and a wooden pickaxe from an inventory of nothing but logs', async () => {
  const live = await spawnMcBot()
  let platform: { x: number; y: number; z: number } | null = null
  try {
    const start = await waitUntilReady(live.client)
    // A small guaranteed-solid stone platform, so `place` always has a
    // real solid neighbor to place the crafted table against regardless
    // of whatever terrain happens to be under the bot's actual spawn.
    const px = Math.floor(start.x) + 20
    const py = Math.floor(start.y) + 10
    const pz = Math.floor(start.z) + 20
    platform = { x: px, y: py, z: pz }
    await rconCommands([
      `fill ${px - 2} ${py - 1} ${pz - 2} ${px + 2} ${py + 3} ${pz + 2} minecraft:air`,
      `fill ${px - 2} ${py - 1} ${pz - 2} ${px + 2} ${py - 1} ${pz + 2} minecraft:stone`,
      `clear ${BOT_USERNAME}`,
      `give ${BOT_USERNAME} minecraft:oak_log 3`,
      `tp ${BOT_USERNAME} ${px + 0.5} ${py} ${pz + 0.5}`,
    ])
    await sleep(1500)

    const initial = await callTool<WorldState>(live.client, 'get_world_state')
    const initialLogs = initial.inventory.filter((i) => i.name === 'oak_log').reduce((s, i) => s + i.count, 0)
    assert.equal(initialLogs, 3, `expected exactly 3 oak_log to start, got ${JSON.stringify(initial.inventory)}`)
    assert.ok(!initial.inventory.some((i) => i.name.includes('plank') || i.name.includes('pickaxe')))

    // 1. logs -> planks. No table needed.
    const planksRes = await callTool<CraftResult>(live.client, 'craft', { item: 'oak_planks', count: 12 })
    assert.equal(planksRes.crafted, true, `planks craft failed: ${JSON.stringify(planksRes)}`)
    assert.ok(planksRes.count >= 12, `expected at least 12 planks from 3 logs, got ${JSON.stringify(planksRes)}`)

    // 2. planks -> sticks. Still no table needed.
    const sticksRes = await callTool<CraftResult>(live.client, 'craft', { item: 'stick', count: 4 })
    assert.equal(sticksRes.crafted, true, `stick craft failed: ${JSON.stringify(sticksRes)}`)

    // 3. planks -> a crafting TABLE ITEM. Still no table needed to craft
    //    the table itself.
    const tableCraftRes = await callTool<CraftResult>(live.client, 'craft', { item: 'crafting_table', count: 1 })
    assert.equal(tableCraftRes.crafted, true, `crafting_table craft failed: ${JSON.stringify(tableCraftRes)}`)

    // 4. Place the table -- a crafted table is just inventory until this.
    const afterTableCraft = await callTool<WorldState>(live.client, 'get_world_state')
    const feet = afterTableCraft.position
    const tablePos: Vec3Like = { x: Math.floor(feet.x) + 1, y: Math.floor(feet.y), z: Math.floor(feet.z) }
    const placeRes = await callTool<{ placed: boolean; reason?: string }>(live.client, 'place', {
      ...tablePos,
      item: 'crafting_table',
    })
    assert.equal(placeRes.placed, true, `placing the crafted table failed: ${JSON.stringify(placeRes)}`)

    // 5. Now the table is genuinely in the world and in reach: the
    //    pickaxe recipe (which requires one) must succeed.
    const pickaxeRes = await callTool<CraftResult>(live.client, 'craft', { item: 'wooden_pickaxe', count: 1 })
    assert.equal(pickaxeRes.crafted, true, `wooden_pickaxe craft failed against the just-placed table: ${JSON.stringify(pickaxeRes)}`)
    assert.equal(pickaxeRes.count, 1)

    const finalState = await callTool<WorldState>(live.client, 'get_world_state')
    assert.ok(
      finalState.inventory.some((i) => i.name === 'wooden_pickaxe'),
      `no wooden_pickaxe in the final inventory: ${JSON.stringify(finalState.inventory)}`
    )
  } finally {
    await rconCommand(`clear ${BOT_USERNAME}`).catch(() => {})
    if (platform) {
      await rconCommand(
        `fill ${platform.x - 2} ${platform.y - 1} ${platform.z - 2} ${platform.x + 2} ${platform.y + 3} ${platform.z + 2} minecraft:air`
      ).catch(() => {})
    }
    await live.close()
  }
})

// --- scenario 4: a hostile preempts an in-flight move ------------------------
//
// The full in-process preemption path (design spec §4) against a REAL
// creeper and a REAL multi-second pathfind, no fakes and no LLM: the
// reflex loop inside the spawned process must detect the hostile from real
// perception, abort the in-flight move_to (which must then resolve
// promptly with aborted:true rather than completing or timing out), and
// flee. NoAI keeps the creeper stationary and non-explosive so its
// position is known and the test is not racing a live detonation (see the
// previous implementation's test_reflex_chaos.py module docstring for the
// full empirical reasoning behind NoAI + a controlled arena).
test('a real hostile trips the reflex and preempts an in-flight move_to', async () => {
  const live = await spawnMcBot()
  try {
    await rconCommand('gamerule doMobSpawning false')
    const start = await waitUntilReady(live.client)
    const px = Math.floor(start.x)
    const py = Math.floor(start.y)
    const pz = Math.floor(start.z)

    // A flat, mob-free arena: consistent footing for a real multi-second
    // pathfind, and no naturally-spawned mob to confuse the assertions.
    await rconCommands([
      `fill ${px - 8} ${py - 1} ${pz - 8} ${px + 8} ${py - 1} ${pz + 8} minecraft:stone`,
      `fill ${px - 8} ${py} ${pz - 8} ${px + 8} ${py + 4} ${pz + 8} minecraft:air`,
      `tp ${BOT_USERNAME} ${px + 0.5} ${py} ${pz + 0.5}`,
      `kill @e[type=!minecraft:player,distance=..30,x=${px},y=${py},z=${pz}]`,
    ])
    await sleep(1500)

    const before = await callTool<WorldState>(live.client, 'get_world_state')
    const startPos = before.position

    // A real, several-second pathfind across the arena -- long enough
    // that the creeper summon below lands while it is genuinely in
    // flight.
    const farTarget: Vec3Like = { x: startPos.x + 12, y: startPos.y, z: startPos.z + 12 }
    const movePromise = callTool<MoveResult>(live.client, 'move_to', farTarget)
    await sleep(400) // let goto() actually engage the pathfinder

    const creeperPos: Vec3Like = { x: startPos.x + 2, y: startPos.y, z: startPos.z }
    const summonResponse = await rconCommand(
      `summon creeper ${creeperPos.x} ${creeperPos.y} ${creeperPos.z} {NoAI:1b}`
    )
    assert.match(summonResponse, /Summoned new Creeper/, summonResponse)

    const moveRes = await movePromise
    assert.equal(moveRes.aborted, true, `expected the in-flight move to be preempted, got ${JSON.stringify(moveRes)}`)
    assert.equal(moveRes.arrived, false, `a preempted move must not also claim arrival, got ${JSON.stringify(moveRes)}`)

    const status = await callTool<StatusResult>(live.client, 'get_status')
    const recent = Array.isArray(status.recentEvents) ? status.recentEvents : []
    assert.ok(
      recent.some((e) => e.trigger === 'hostileNearby'),
      `expected a hostileNearby reflex event, got ${JSON.stringify(recent)}`
    )

    const after = await callTool<WorldState>(live.client, 'get_world_state')
    assert.ok(
      distance(after.position, creeperPos) > distance(startPos, creeperPos),
      `expected the reflex to flee the creeper: start=${JSON.stringify(startPos)}, after=${JSON.stringify(after.position)}, creeper=${JSON.stringify(creeperPos)}`
    )
  } finally {
    await rconCommands(['kill @e[type=minecraft:creeper]', 'gamerule doMobSpawning true']).catch(() => {})
    await live.close()
  }
})
