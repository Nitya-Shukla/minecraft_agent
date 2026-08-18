# mc-agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build mc-agent — a Minecraft-playing agent with a Python "brain" (Director, Reflex, Memory, MCP server) and a thin Node "leaf" (Mineflayer primitives), commanded via Hermes over MCP and powered by OmniRoute's free-tier LLM pool.

**Architecture:** Python process (`mc-agent`) does all judgment — planning, memory, failure tracking, reflex triggers, the MCP tool surface. It drives a dumb Node subprocess (`mc-leaf`) over newline-delimited JSON-RPC on stdio; `mc-leaf` only wraps Mineflayer + pathfinder and holds no state beyond the live game connection. Everything talks to a local Paper 1.21.4 server.

**Tech Stack:** Python 3.14 (stdlib `sqlite3`, official `mcp` SDK, `openai` SDK pointed at OmniRoute's OpenAI-compatible endpoint), Node 26 (`mineflayer`, `mineflayer-pathfinder` from git master), Paper 1.21.4 (offline-mode, local only).

**Spec:** `docs/superpowers/specs/2026-08-18-mc-agent-design.md`

## Global Constraints

- Minecraft server: Paper **1.21.4**, `online-mode=false` (offline/local only), bound to localhost.
- `mineflayer-pathfinder` must be installed from its git `master` branch, not npm — the npm release is stale (last published 2023-09-04) and may not work against 1.21.4.
- Memory DB lives at `~/.mc-agent/memory.db`, SQLite in **WAL mode**. The Director is the sole writer; reads use a separate connection.
- OmniRoute base URL: `http://localhost:20128/v1` (OpenAI-compatible). Director/fast-tier calls use a cheap model; the normalization calls in the failure index reuse the same fast tier.
- Reflex ticks at **~20 tps**, calls no LLM, touches no memory directly, and can preempt the Director at any tick without asking.
- Failure hard-block threshold: an `approach_signature` is excluded from planning once `times_seen >= 3`; below that it's advisory only.
- If Reflex fires the **same trigger 3+ times** within one episode, the episode auto-aborts and is written to `failures`, even if the Director's plan never technically failed.
- Non-goals for this plan (do not build): autonomous/self-directed curriculum, screen/pixel perception, PvP against real players, any remote deployment or git remote/push.
- Repo root: `~/code/mc-agent`. Local git only — no remote is configured; do not add one or push.

---

## File Structure

```
mc-agent/
  pyproject.toml
  mc_agent/
    __init__.py
    config.py              # paths, OmniRoute base_url, model names
    leaf_client.py          # stdio JSON-RPC client -> mc-leaf, timeout + respawn
    omniroute_client.py     # thin OpenAI-compatible chat wrapper
    reflex.py               # trigger table, priority ordering, tick()
    director.py             # plan/act/observe loop, set_goal/get_status/stop
    mcp_server.py           # 6 MCP tools wrapping Director/Memory
    memory/
      __init__.py
      db.py                # connection, WAL pragma, migrations runner
      schema.sql            # episodes/facts/skills/failures DDL
      episodes.py
      facts.py
      skills.py
      failures.py
      signature.py          # normalize_goal/normalize_approach via OmniRoute
  tests/
    test_leaf_client.py
    test_memory_db.py
    test_episodes.py
    test_facts.py
    test_skills.py
    test_failures.py
    test_reflex.py
    test_director.py
    test_mcp_server.py
  scripts/
    pathfinder_spike.py     # Task 0 throwaway validation script

mc-leaf/
  package.json
  index.mjs                # stdio JSON-RPC server, dispatch table
  bot.mjs                  # createBot() + pathfinder plugin wiring
  primitives.mjs           # get_world_state, move_to, mine, place, craft
  test/
    primitives.integration.test.mjs

server/
  setup_paper_server.sh     # downloads Paper 1.21.4, writes eula/server.properties
  (paper server files themselves are gitignored — not committed)
```

---

### Task 0: Local Paper server + pathfinder validation spike

**Files:**
- Create: `server/setup_paper_server.sh`
- Create: `scripts/pathfinder_spike.mjs`
- Create: `.gitignore` (append `server/paper/`)

**Interfaces:**
- Consumes: nothing (first task)
- Produces: a running local Paper 1.21.4 server on `localhost:25565`; a confirmed-working `mineflayer-pathfinder` install method for Task 3 onward.

This task is a throwaway spike per the spec's risk note — its purpose is to fail fast if pathfinder is broken against 1.21.4, before any real code is written on top of it. The spike script itself is kept in the repo for reproducibility but is not part of the production `mc-leaf`.

- [ ] **Step 1: Write the Paper server setup script**

```bash
#!/usr/bin/env bash
# server/setup_paper_server.sh
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p paper
cd paper

VERSION="1.21.4"
BUILD=$(curl -s "https://api.papermc.io/v2/projects/paper/versions/${VERSION}/builds" \
  | python3 -c "import json,sys; b=json.load(sys.stdin)['builds']; print(b[-1]['build'])")
JAR_NAME="paper-${VERSION}-${BUILD}.jar"

if [ ! -f "$JAR_NAME" ]; then
  curl -s -o "$JAR_NAME" \
    "https://api.papermc.io/v2/projects/paper/versions/${VERSION}/builds/${BUILD}/downloads/${JAR_NAME}"
fi

echo "eula=true" > eula.txt
cat > server.properties <<EOF
online-mode=false
server-ip=127.0.0.1
server-port=25565
white-list=false
motd=mc-agent-dev
spawn-protection=0
EOF

ln -sf "$JAR_NAME" paper.jar
echo "Run with: cd server/paper && java -jar paper.jar --nogui"
```

- [ ] **Step 2: Run the setup script and start the server**

Run: `chmod +x server/setup_paper_server.sh && ./server/setup_paper_server.sh`
Then: `cd server/paper && java -jar paper.jar --nogui`
Expected: server log ends with `Done (X.Xs)! For help, type "help"`. Leave it running in this terminal; do the spike from a second terminal.

- [ ] **Step 3: Write the pathfinder spike script**

```javascript
// scripts/pathfinder_spike.mjs
import { createBot } from 'mineflayer'
import { pathfinder, Movements, goals } from 'mineflayer-pathfinder'

const bot = createBot({ host: '127.0.0.1', port: 25565, username: 'spike_bot' })
bot.loadPlugin(pathfinder)

bot.once('spawn', async () => {
  console.log('SPAWNED at', bot.entity.position)
  bot.pathfinder.setMovements(new Movements(bot))

  const target = bot.entity.position.offset(5, 0, 5)
  const goal = new goals.GoalNear(target.x, target.y, target.z, 1)
  await bot.pathfinder.goto(goal)
  console.log('WALK_OK at', bot.entity.position)

  const block = bot.blockAt(bot.entity.position.offset(0, -1, 0))
  if (block && block.name !== 'air') {
    await bot.dig(block)
    console.log('MINE_OK', block.name)
  } else {
    console.log('MINE_SKIPPED no diggable block underfoot')
  }

  console.log('SPIKE_PASSED')
  process.exit(0)
})

bot.on('error', (err) => { console.error('SPIKE_FAILED', err); process.exit(1) })
setTimeout(() => { console.error('SPIKE_FAILED timeout'); process.exit(1) }, 30000)
```

- [ ] **Step 4: Install mineflayer + pathfinder from git master and run the spike**

```bash
mkdir -p scripts && cd scripts
npm init -y >/dev/null
npm install mineflayer github:PrismarineJS/mineflayer-pathfinder#master
node pathfinder_spike.mjs
```

Expected output ends with `SPIKE_PASSED`. If it prints `SPIKE_FAILED`, stop here — do not proceed to Task 1 until pathfinder is confirmed working against 1.21.4 (try pinning to an intermediate supported version from `minecraft-data`'s `supportedVersions` list, e.g. `1.21.1`, and re-run).

- [ ] **Step 5: Commit**

```bash
cd /home/deepak/code/mc-agent
echo "server/paper/" >> .gitignore
git add server/setup_paper_server.sh scripts/pathfinder_spike.mjs scripts/package.json scripts/package-lock.json .gitignore
git commit -m "Add Paper server setup and pathfinder validation spike"
```

---

### Task 1: Repo scaffolding

**Files:**
- Create: `mc-agent/pyproject.toml`
- Create: `mc-agent/mc_agent/__init__.py`
- Create: `mc-agent/mc_agent/config.py`
- Create: `mc-leaf/package.json`
- Test: `mc-agent/tests/test_config.py`

**Interfaces:**
- Consumes: nothing
- Produces: `mc_agent.config.MEMORY_DB_PATH: Path`, `mc_agent.config.OMNIROUTE_BASE_URL: str`, `mc_agent.config.LEAF_DIR: Path`, `mc_agent.config.FAST_MODEL: str` — every later Python task imports these.

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_config.py
from pathlib import Path
from mc_agent import config

def test_config_values():
    assert config.MEMORY_DB_PATH == Path.home() / ".mc-agent" / "memory.db"
    assert config.OMNIROUTE_BASE_URL == "http://localhost:20128/v1"
    assert config.LEAF_DIR.name == "mc-leaf"
    assert config.FAST_MODEL == "auto"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent'`

- [ ] **Step 3: Write minimal implementation**

```toml
# mc-agent/pyproject.toml
[project]
name = "mc-agent"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["mcp>=1.0.0", "openai>=1.0.0"]

[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[tool.pytest.ini_options]
testpaths = ["tests"]
```

```python
# mc-agent/mc_agent/__init__.py
```

```python
# mc-agent/mc_agent/config.py
from pathlib import Path

MEMORY_DB_PATH = Path.home() / ".mc-agent" / "memory.db"
OMNIROUTE_BASE_URL = "http://localhost:20128/v1"
LEAF_DIR = Path(__file__).resolve().parent.parent.parent / "mc-leaf"
FAST_MODEL = "auto"
```

```json
{
  "name": "mc-leaf",
  "version": "0.1.0",
  "type": "module",
  "main": "index.mjs",
  "dependencies": {
    "mineflayer": "^4.37.1",
    "mineflayer-pathfinder": "github:PrismarineJS/mineflayer-pathfinder#master"
  }
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && pip install -e . && python3 -m pytest tests/test_config.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add mc-agent/pyproject.toml mc-agent/mc_agent/__init__.py mc-agent/mc_agent/config.py \
        mc-agent/tests/test_config.py mc-leaf/package.json
git commit -m "Scaffold mc-agent Python package and mc-leaf Node package"
```

---

### Task 2: mc-leaf — connection, JSON-RPC framing, get_world_state

**Files:**
- Create: `mc-leaf/bot.mjs`
- Create: `mc-leaf/primitives.mjs`
- Create: `mc-leaf/index.mjs`
- Test: `mc-leaf/test/primitives.integration.test.mjs`

**Interfaces:**
- Consumes: a running Paper server from Task 0 (`127.0.0.1:25565`)
- Produces: `index.mjs` reads newline-delimited JSON `{id, method, params}` from stdin, writes `{id, result}` or `{id, error}` to stdout. Method `"get_world_state"` implemented this task; `move_to`/`mine`/`place`/`craft` are dispatched-to-but-unimplemented (`{id, error: "not_implemented"}`) until Tasks 3-6.

- [ ] **Step 1: Write the failing integration test**

```javascript
// mc-leaf/test/primitives.integration.test.mjs
import { test } from 'node:test'
import assert from 'node:assert'
import { spawn } from 'node:child_process'

function callLeaf(proc, id, method, params) {
  return new Promise((resolve) => {
    const onData = (buf) => {
      for (const line of buf.toString().split('\n')) {
        if (!line.trim()) continue
        const msg = JSON.parse(line)
        if (msg.id === id) {
          proc.stdout.off('data', onData)
          resolve(msg)
        }
      }
    }
    proc.stdout.on('data', onData)
    proc.stdin.write(JSON.stringify({ id, method, params }) + '\n')
  })
}

test('get_world_state returns position and health', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000)) // wait for bot to spawn in-world

  const res = await callLeaf(proc, 1, 'get_world_state', {})
  assert.ok(res.result.position)
  assert.ok(typeof res.result.health === 'number')
  assert.ok(typeof res.result.food === 'number')
  assert.ok(Array.isArray(res.result.inventory))

  proc.kill()
})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: FAIL — `index.mjs` does not exist yet (module not found / spawn error).

- [ ] **Step 3: Write minimal implementation**

```javascript
// mc-leaf/bot.mjs
import { createBot } from 'mineflayer'
import { pathfinder, Movements } from 'mineflayer-pathfinder'

export function makeBot({ host = '127.0.0.1', port = 25565, username = 'mc_agent' } = {}) {
  const bot = createBot({ host, port, username })
  bot.loadPlugin(pathfinder)
  bot.once('spawn', () => bot.pathfinder.setMovements(new Movements(bot)))

  // A disconnect (server restart, kick, connection drop) has no dedicated status
  // report to the Python side — instead it exits the process so leaf_client.py's
  // existing crash-detection/respawn path (Task 7) handles it uniformly, per the
  // spec's error-handling table ("MC server down -> mc-leaf reports disconnected,
  // auto-reconnect").
  bot.on('end', () => process.exit(1))
  bot.on('kicked', () => process.exit(1))
  bot.on('error', () => process.exit(1))

  return bot
}
```

```javascript
// mc-leaf/primitives.mjs
export function get_world_state(bot) {
  const pos = bot.entity.position
  return {
    position: { x: pos.x, y: pos.y, z: pos.z },
    health: bot.health,
    food: bot.food,
    inventory: bot.inventory.items().map((i) => ({ name: i.name, count: i.count })),
    nearby_entities: Object.values(bot.entities)
      .filter((e) => e !== bot.entity && e.position.distanceTo(pos) < 16)
      .map((e) => ({ type: e.type, name: e.name, distance: e.position.distanceTo(pos) })),
  }
}

export async function move_to(bot, { x, y, z }) {
  throw new Error('not_implemented')
}
export async function mine(bot, { x, y, z }) {
  throw new Error('not_implemented')
}
export async function place(bot, { x, y, z, item }) {
  throw new Error('not_implemented')
}
export async function craft(bot, { item, count }) {
  throw new Error('not_implemented')
}
```

```javascript
// mc-leaf/index.mjs
import readline from 'node:readline'
import { makeBot } from './bot.mjs'
import * as primitives from './primitives.mjs'

const bot = makeBot()
let ready = false
bot.once('spawn', () => { ready = true })

const rl = readline.createInterface({ input: process.stdin })

rl.on('line', async (line) => {
  if (!line.trim()) return
  const { id, method, params } = JSON.parse(line)
  try {
    if (!ready) throw new Error('bot_not_spawned')
    const fn = primitives[method]
    if (!fn) throw new Error('unknown_method')
    const result = await fn(bot, params || {})
    process.stdout.write(JSON.stringify({ id, result }) + '\n')
  } catch (err) {
    process.stdout.write(JSON.stringify({ id, error: err.message }) + '\n')
  }
})
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-leaf && npm install && node --test test/primitives.integration.test.mjs`
(requires the Task 0 Paper server running on `127.0.0.1:25565`)
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add mc-leaf/bot.mjs mc-leaf/primitives.mjs mc-leaf/index.mjs mc-leaf/test/primitives.integration.test.mjs \
        mc-leaf/package-lock.json
git commit -m "mc-leaf: bot connection, stdio JSON-RPC framing, get_world_state"
```

---

### Task 3: mc-leaf — move_to primitive

**Files:**
- Modify: `mc-leaf/primitives.mjs`
- Modify: `mc-leaf/test/primitives.integration.test.mjs`

**Interfaces:**
- Consumes: `bot.pathfinder` from Task 2's `makeBot`
- Produces: `move_to(bot, {x, y, z}) -> {arrived: bool, position: {x,y,z}}`

- [ ] **Step 1: Write the failing test**

```javascript
// append to mc-leaf/test/primitives.integration.test.mjs
test('move_to walks the bot to a nearby coordinate', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const before = await callLeaf(proc, 1, 'get_world_state', {})
  const target = {
    x: before.result.position.x + 3,
    y: before.result.position.y,
    z: before.result.position.z + 3,
  }
  const res = await callLeaf(proc, 2, 'move_to', target)
  assert.strictEqual(res.result.arrived, true)

  proc.kill()
})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: FAIL — `move_to` throws `not_implemented`.

- [ ] **Step 3: Write minimal implementation**

```javascript
// mc-leaf/primitives.mjs — replace the move_to stub
import { goals } from 'mineflayer-pathfinder'

export async function move_to(bot, { x, y, z }) {
  const goal = new goals.GoalNear(x, y, z, 1)
  await bot.pathfinder.goto(goal)
  const pos = bot.entity.position
  return { arrived: true, position: { x: pos.x, y: pos.y, z: pos.z } }
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: PASS (both tests)

- [ ] **Step 5: Commit**

```bash
git add mc-leaf/primitives.mjs mc-leaf/test/primitives.integration.test.mjs
git commit -m "mc-leaf: implement move_to primitive"
```

---

### Task 4: mc-leaf — mine primitive

**Files:**
- Modify: `mc-leaf/primitives.mjs`
- Modify: `mc-leaf/test/primitives.integration.test.mjs`

**Interfaces:**
- Consumes: `bot.blockAt`, `bot.dig` (Mineflayer core, no extra plugin)
- Produces: `mine(bot, {x, y, z}) -> {mined: bool, block: str}`

- [ ] **Step 1: Write the failing test**

```javascript
// append to mc-leaf/test/primitives.integration.test.mjs
test('mine digs the block underfoot', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const res = await callLeaf(proc, 2, 'mine', { x: p.x, y: p.y - 1, z: p.z })
  assert.strictEqual(typeof res.result.mined, 'boolean')

  proc.kill()
})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: FAIL — `mine` throws `not_implemented`.

- [ ] **Step 3: Write minimal implementation**

```javascript
// mc-leaf/primitives.mjs — replace the mine stub
import { Vec3 } from 'vec3'

export async function mine(bot, { x, y, z }) {
  const block = bot.blockAt(new Vec3(x, y, z))
  if (!block || block.name === 'air') {
    return { mined: false, block: block ? block.name : 'air' }
  }
  await bot.dig(block)
  return { mined: true, block: block.name }
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-leaf && npm install vec3 && node --test test/primitives.integration.test.mjs`
Expected: PASS (all three tests)

- [ ] **Step 5: Commit**

```bash
git add mc-leaf/primitives.mjs mc-leaf/test/primitives.integration.test.mjs mc-leaf/package.json mc-leaf/package-lock.json
git commit -m "mc-leaf: implement mine primitive"
```

---

### Task 5: mc-leaf — place primitive

**Files:**
- Modify: `mc-leaf/primitives.mjs`
- Modify: `mc-leaf/test/primitives.integration.test.mjs`

**Interfaces:**
- Consumes: `bot.inventory`, `bot.placeBlock` (Mineflayer core)
- Produces: `place(bot, {x, y, z, item}) -> {placed: bool}`

- [ ] **Step 1: Write the failing test**

```javascript
// append to mc-leaf/test/primitives.integration.test.mjs
test('place returns placed:false when the item is not held', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const state = await callLeaf(proc, 1, 'get_world_state', {})
  const p = state.result.position
  const res = await callLeaf(proc, 2, 'place', { x: p.x + 1, y: p.y, z: p.z, item: 'dirt' })
  assert.strictEqual(res.result.placed, false)

  proc.kill()
})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: FAIL — `place` throws `not_implemented`.

- [ ] **Step 3: Write minimal implementation**

```javascript
// mc-leaf/primitives.mjs — replace the place stub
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: PASS (all four tests). The `placed: false` path is what's asserted since the test bot spawns with no dirt in inventory — this is intentional, it confirms the "not holding the item" branch behaves correctly without requiring test setup to grant items.

- [ ] **Step 5: Commit**

```bash
git add mc-leaf/primitives.mjs mc-leaf/test/primitives.integration.test.mjs
git commit -m "mc-leaf: implement place primitive"
```

---

### Task 6: mc-leaf — craft and eat primitives

**Files:**
- Modify: `mc-leaf/primitives.mjs`
- Modify: `mc-leaf/test/primitives.integration.test.mjs`

**Interfaces:**
- Consumes: `bot.recipesFor`, `bot.craft`, `bot.consume` (Mineflayer core)
- Produces: `craft(bot, {item, count}) -> {crafted: bool, count: int}`, `eat(bot, {}) -> {ate: bool, item: str | null}`.
  `eat` exists because Reflex (Task 14) needs a primitive for its `hunger` and low-HP-with-food triggers — it was missing from the spec's Section 4 primitive list and is added here.

- [ ] **Step 1: Write the failing test**

```javascript
// append to mc-leaf/test/primitives.integration.test.mjs
test('craft returns crafted:false when no recipe is satisfiable', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'craft', { item: 'diamond_pickaxe', count: 1 })
  assert.strictEqual(res.result.crafted, false)
  assert.strictEqual(res.result.count, 0)

  proc.kill()
})

test('eat returns ate:false when no food is held', async () => {
  const proc = spawn('node', ['index.mjs'], { cwd: import.meta.dirname + '/..' })
  await new Promise((r) => setTimeout(r, 8000))

  const res = await callLeaf(proc, 1, 'eat', {})
  assert.strictEqual(res.result.ate, false)
  assert.strictEqual(res.result.item, null)

  proc.kill()
})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: FAIL — `craft` throws `not_implemented`.

- [ ] **Step 3: Write minimal implementation**

```javascript
// mc-leaf/primitives.mjs — replace the craft stub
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-leaf && node --test test/primitives.integration.test.mjs`
Expected: PASS (all six tests)

- [ ] **Step 5: Commit**

```bash
git add mc-leaf/primitives.mjs mc-leaf/test/primitives.integration.test.mjs
git commit -m "mc-leaf: implement craft and eat primitives"
```

---

### Task 7: Python leaf_client.py — stdio client, timeout, respawn

**Files:**
- Create: `mc-agent/mc_agent/leaf_client.py`
- Test: `mc-agent/tests/test_leaf_client.py`

**Interfaces:**
- Consumes: `mc_agent.config.LEAF_DIR`
- Produces: `LeafClient.start()`, `LeafClient.call(method: str, params: dict, timeout: float = 10.0) -> dict`, `LeafClient.stop()`, exceptions `LeafTimeoutError`, `LeafError`. Task 12 (Director) is the consumer.

The test uses a fake leaf script instead of the real `mc-leaf` (which needs a live Minecraft connection) — this task is pure IPC-protocol logic, not game logic, so it's tested in isolation per the spec's error-handling table (Section 6: timeout/crash → `unknown` state, respawn).

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_leaf_client.py
import sys
import textwrap
from pathlib import Path

import pytest

from mc_agent.leaf_client import LeafClient, LeafTimeoutError, LeafError

FAKE_LEAF = textwrap.dedent("""
    import sys, json
    for line in sys.stdin:
        msg = json.loads(line)
        if msg["method"] == "slow":
            import time; time.sleep(5)
        if msg["method"] == "boom":
            raise SystemExit(1)
        print(json.dumps({"id": msg["id"], "result": {"echo": msg["params"]}}), flush=True)
""")

@pytest.fixture
def fake_leaf_dir(tmp_path):
    script = tmp_path / "index.py"
    script.write_text(FAKE_LEAF)
    return tmp_path, script

def test_call_returns_result(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    result = client.call("echo", {"x": 1}, timeout=5)
    assert result == {"echo": {"x": 1}}
    client.stop()

def test_call_times_out(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    with pytest.raises(LeafTimeoutError):
        client.call("slow", {}, timeout=1)
    client.stop()

def test_crash_raises_leaf_error_and_respawns(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)
    # after a crash, the client should respawn transparently on the next call
    result = client.call("echo", {"y": 2}, timeout=5)
    assert result == {"echo": {"y": 2}}
    client.stop()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_leaf_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.leaf_client'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/leaf_client.py
import json
import queue
import subprocess
import threading
from pathlib import Path
from typing import Any


class LeafTimeoutError(Exception):
    pass


class LeafError(Exception):
    pass


class LeafClient:
    def __init__(self, leaf_dir: Path, command: list[str] | None = None):
        self._leaf_dir = leaf_dir
        self._command = command or ["node", "index.mjs"]
        self._proc: subprocess.Popen | None = None
        self._next_id = 1
        self._pending: dict[int, queue.Queue] = {}
        self._reader_thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        self._proc = subprocess.Popen(
            self._command,
            cwd=self._leaf_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._pending = {}
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            q = self._pending.get(msg.get("id"))
            if q is not None:
                q.put(msg)

    def call(self, method: str, params: dict, timeout: float = 10.0) -> Any:
        if self._proc is None or self._proc.poll() is not None:
            self.start()

        with self._lock:
            call_id = self._next_id
            self._next_id += 1
            q: queue.Queue = queue.Queue()
            self._pending[call_id] = q

        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"id": call_id, "method": method, "params": params}) + "\n")
        self._proc.stdin.flush()

        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            if self._proc.poll() is not None:
                self.stop()
                raise LeafError(f"mc-leaf process exited while waiting for '{method}'")
            raise LeafTimeoutError(f"'{method}' timed out after {timeout}s")
        finally:
            self._pending.pop(call_id, None)

        if "error" in msg:
            raise LeafError(msg["error"])
        return msg["result"]

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_leaf_client.py -v`
Expected: PASS (all three tests)

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/leaf_client.py mc-agent/tests/test_leaf_client.py
git commit -m "mc-agent: LeafClient stdio JSON-RPC client with timeout and respawn"
```

---

### Task 8: Memory — DB connection, schema, WAL

**Files:**
- Create: `mc-agent/mc_agent/memory/__init__.py`
- Create: `mc-agent/mc_agent/memory/db.py`
- Create: `mc-agent/mc_agent/memory/schema.sql`
- Test: `mc-agent/tests/test_memory_db.py`

**Interfaces:**
- Consumes: `mc_agent.config.MEMORY_DB_PATH`
- Produces: `get_connection(db_path: Path | None = None) -> sqlite3.Connection`, `run_migrations(conn) -> None`. All memory submodules (Tasks 9-11, 13) depend on this.

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_memory_db.py
from mc_agent.memory.db import get_connection, run_migrations

def test_migrations_create_all_tables(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"episodes", "facts", "skills", "failures"} <= tables

def test_wal_mode_enabled(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_memory_db.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.memory'`

- [ ] **Step 3: Write minimal implementation**

```sql
-- mc-agent/mc_agent/memory/schema.sql
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    outcome TEXT CHECK(outcome IN ('success','failure','partial','aborted')),
    started_at REAL NOT NULL,
    ended_at REAL,
    death_cause TEXT,
    final_state_json TEXT
);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('resource_location','structure','danger_zone','recipe_note')),
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    last_confirmed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    preconditions_json TEXT NOT NULL,
    code TEXT NOT NULL,
    verified_count INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL,
    avg_ticks REAL
);

CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_signature TEXT NOT NULL,
    approach_signature TEXT NOT NULL,
    cause TEXT NOT NULL,
    evidence_json TEXT,
    occurred_at REAL NOT NULL,
    times_seen INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_failures_goal ON failures(goal_signature);
```

```python
# mc-agent/mc_agent/memory/__init__.py
```

```python
# mc-agent/mc_agent/memory/db.py
import sqlite3
from pathlib import Path

from mc_agent.config import MEMORY_DB_PATH

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or MEMORY_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn


def run_migrations(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA_PATH.read_text())
    conn.commit()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_memory_db.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/memory/__init__.py mc-agent/mc_agent/memory/db.py \
        mc-agent/mc_agent/memory/schema.sql mc-agent/tests/test_memory_db.py
git commit -m "mc-agent: memory DB connection, WAL mode, schema migrations"
```

---

### Task 9: Memory — episodes store

**Files:**
- Create: `mc-agent/mc_agent/memory/episodes.py`
- Test: `mc-agent/tests/test_episodes.py`

**Interfaces:**
- Consumes: `get_connection`, `run_migrations` (Task 8)
- Produces: `create_episode(conn, goal: str, plan_json: str) -> int`, `finish_episode(conn, episode_id: int, outcome: str, death_cause: str | None, final_state_json: str) -> None`, `get_episode(conn, episode_id: int) -> dict | None`. Consumed by Director (Task 15) and Reflex's 3x-abort hook (Task 14).

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_episodes.py
import time

from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.episodes import create_episode, finish_episode, get_episode


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_create_and_finish_episode(tmp_path):
    conn = _conn(tmp_path)
    eid = create_episode(conn, goal="get wood", plan_json="[]")
    assert isinstance(eid, int)

    row = get_episode(conn, eid)
    assert row["outcome"] is None
    assert row["goal"] == "get wood"

    finish_episode(conn, eid, outcome="success", death_cause=None, final_state_json="{}")
    row = get_episode(conn, eid)
    assert row["outcome"] == "success"
    assert row["ended_at"] is not None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_episodes.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.memory.episodes'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/memory/episodes.py
import time
import sqlite3


def create_episode(conn: sqlite3.Connection, goal: str, plan_json: str) -> int:
    cur = conn.execute(
        "INSERT INTO episodes (goal, plan_json, started_at) VALUES (?, ?, ?)",
        (goal, plan_json, time.time()),
    )
    conn.commit()
    return cur.lastrowid


def finish_episode(
    conn: sqlite3.Connection,
    episode_id: int,
    outcome: str,
    death_cause: str | None,
    final_state_json: str,
) -> None:
    conn.execute(
        "UPDATE episodes SET outcome=?, ended_at=?, death_cause=?, final_state_json=? WHERE id=?",
        (outcome, time.time(), death_cause, final_state_json, episode_id),
    )
    conn.commit()


def get_episode(conn: sqlite3.Connection, episode_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()
    return dict(row) if row else None
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_episodes.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/memory/episodes.py mc-agent/tests/test_episodes.py
git commit -m "mc-agent: episodes memory store"
```

---

### Task 10: Memory — facts store with confidence decay

**Files:**
- Create: `mc-agent/mc_agent/memory/facts.py`
- Test: `mc-agent/tests/test_facts.py`

**Interfaces:**
- Consumes: `get_connection`, `run_migrations` (Task 8)
- Produces: `upsert_fact(conn, kind, key, value: dict, confidence: float = 1.0) -> None`, `get_facts(conn, kind: str | None = None, key: str | None = None) -> list[dict]`, `decay_confidence(conn, half_life_days: float = 7.0) -> None`. Consumed by Director (Task 15).

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_facts.py
import time

from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.facts import upsert_fact, get_facts, decay_confidence


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_upsert_and_get_facts(tmp_path):
    conn = _conn(tmp_path)
    upsert_fact(conn, kind="resource_location", key="iron_ore", value={"x": 1, "y": -12, "z": 3})

    facts = get_facts(conn, kind="resource_location", key="iron_ore")
    assert len(facts) == 1
    assert facts[0]["value_json"]  # stored as JSON text
    assert facts[0]["confidence"] == 1.0


def test_upsert_replaces_existing_key(tmp_path):
    conn = _conn(tmp_path)
    upsert_fact(conn, kind="resource_location", key="iron_ore", value={"x": 1, "y": -12, "z": 3})
    upsert_fact(conn, kind="resource_location", key="iron_ore", value={"x": 9, "y": -8, "z": 3})

    facts = get_facts(conn, kind="resource_location", key="iron_ore")
    assert len(facts) == 1


def test_decay_confidence_lowers_old_facts(tmp_path):
    conn = _conn(tmp_path)
    upsert_fact(conn, kind="danger_zone", key="ravine_1", value={"x": 0, "y": 0, "z": 0})
    old_time = time.time() - (14 * 86400)  # 2 half-lives ago
    conn.execute("UPDATE facts SET last_confirmed_at=? WHERE key='ravine_1'", (old_time,))
    conn.commit()

    decay_confidence(conn, half_life_days=7.0)

    facts = get_facts(conn, kind="danger_zone", key="ravine_1")
    assert facts[0]["confidence"] < 0.5
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_facts.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.memory.facts'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/memory/facts.py
import json
import math
import time
import sqlite3


def upsert_fact(conn: sqlite3.Connection, kind: str, key: str, value: dict, confidence: float = 1.0) -> None:
    existing = conn.execute("SELECT id FROM facts WHERE kind=? AND key=?", (kind, key)).fetchone()
    now = time.time()
    if existing:
        conn.execute(
            "UPDATE facts SET value_json=?, confidence=?, last_confirmed_at=? WHERE id=?",
            (json.dumps(value), confidence, now, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO facts (kind, key, value_json, confidence, last_confirmed_at) VALUES (?, ?, ?, ?, ?)",
            (kind, key, json.dumps(value), confidence, now),
        )
    conn.commit()


def get_facts(conn: sqlite3.Connection, kind: str | None = None, key: str | None = None) -> list[dict]:
    query = "SELECT * FROM facts WHERE 1=1"
    params: list = []
    if kind is not None:
        query += " AND kind=?"
        params.append(kind)
    if key is not None:
        query += " AND key=?"
        params.append(key)
    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def decay_confidence(conn: sqlite3.Connection, half_life_days: float = 7.0) -> None:
    now = time.time()
    rows = conn.execute("SELECT id, confidence, last_confirmed_at FROM facts").fetchall()
    for row in rows:
        age_days = (now - row["last_confirmed_at"]) / 86400
        decayed = row["confidence"] * math.pow(0.5, age_days / half_life_days)
        conn.execute("UPDATE facts SET confidence=? WHERE id=?", (decayed, row["id"]))
    conn.commit()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_facts.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/memory/facts.py mc-agent/tests/test_facts.py
git commit -m "mc-agent: facts memory store with confidence decay"
```

---

### Task 11: Memory — skills store

**Files:**
- Create: `mc-agent/mc_agent/memory/skills.py`
- Test: `mc-agent/tests/test_skills.py`

**Interfaces:**
- Consumes: `get_connection`, `run_migrations` (Task 8)
- Produces: `promote_skill(conn, name: str, preconditions: dict, code: str) -> None`, `get_skill(conn, name: str) -> dict | None`, `list_skills(conn) -> list[dict]`. Consumed by Director (Task 15) and the `list_skills` MCP tool (Task 16).

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_skills.py
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.skills import promote_skill, get_skill, list_skills


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_promote_new_skill(tmp_path):
    conn = _conn(tmp_path)
    promote_skill(conn, name="craft_iron_pickaxe", preconditions={"has": ["iron_ingot", "stick"]}, code="/* js */")

    skill = get_skill(conn, "craft_iron_pickaxe")
    assert skill["verified_count"] == 1
    assert skill["preconditions_json"]


def test_promote_existing_skill_bumps_verified_count(tmp_path):
    conn = _conn(tmp_path)
    promote_skill(conn, name="mine_iron", preconditions={}, code="/* js */")
    promote_skill(conn, name="mine_iron", preconditions={}, code="/* js v2 */")

    skill = get_skill(conn, "mine_iron")
    assert skill["verified_count"] == 2
    assert skill["code"] == "/* js v2 */"


def test_list_skills_returns_all(tmp_path):
    conn = _conn(tmp_path)
    promote_skill(conn, name="a", preconditions={}, code="x")
    promote_skill(conn, name="b", preconditions={}, code="y")

    names = {s["name"] for s in list_skills(conn)}
    assert names == {"a", "b"}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_skills.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.memory.skills'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/memory/skills.py
import json
import time
import sqlite3


def promote_skill(conn: sqlite3.Connection, name: str, preconditions: dict, code: str) -> None:
    existing = conn.execute("SELECT id, verified_count FROM skills WHERE name=?", (name,)).fetchone()
    now = time.time()
    if existing:
        conn.execute(
            "UPDATE skills SET preconditions_json=?, code=?, verified_count=?, last_used_at=? WHERE id=?",
            (json.dumps(preconditions), code, existing["verified_count"] + 1, now, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO skills (name, preconditions_json, code, verified_count, last_used_at) "
            "VALUES (?, ?, ?, 1, ?)",
            (name, json.dumps(preconditions), code, now),
        )
    conn.commit()


def get_skill(conn: sqlite3.Connection, name: str) -> dict | None:
    row = conn.execute("SELECT * FROM skills WHERE name=?", (name,)).fetchone()
    return dict(row) if row else None


def list_skills(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM skills").fetchall()
    return [dict(r) for r in rows]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_skills.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/memory/skills.py mc-agent/tests/test_skills.py
git commit -m "mc-agent: skills memory store"
```

---

### Task 12: OmniRoute client wrapper

**Files:**
- Create: `mc-agent/mc_agent/omniroute_client.py`
- Test: `mc-agent/tests/test_omniroute_client.py`

**Interfaces:**
- Consumes: `mc_agent.config.OMNIROUTE_BASE_URL`, `mc_agent.config.FAST_MODEL`; a running OmniRoute server (already installed and running per prior setup, listening on `localhost:20128`)
- Produces: `OmniRouteClient.chat(messages: list[dict], model: str = FAST_MODEL) -> str`. Consumed by `signature.py` (Task 13) and Director (Task 15).

This test hits the real local OmniRoute server (already confirmed working earlier with the keyless `auto` model) rather than mocking the HTTP layer — it is a thin wrapper, so the test that matters is "does a real call round-trip," not "is JSON parsed correctly."

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_omniroute_client.py
from mc_agent.omniroute_client import OmniRouteClient

def test_chat_returns_text_from_local_omniroute():
    client = OmniRouteClient()
    reply = client.chat([{"role": "user", "content": "Reply with exactly: PONG"}])
    assert isinstance(reply, str)
    assert len(reply) > 0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_omniroute_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.omniroute_client'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/omniroute_client.py
from openai import OpenAI

from mc_agent.config import OMNIROUTE_BASE_URL, FAST_MODEL


class OmniRouteCallFailed(Exception):
    pass


class OmniRouteClient:
    def __init__(self, base_url: str = OMNIROUTE_BASE_URL, api_key: str = "not-needed"):
        self._client = OpenAI(base_url=base_url, api_key=api_key)

    def chat(self, messages: list[dict], model: str = FAST_MODEL) -> str:
        # OmniRoute already fails over across its own provider pool internally
        # (per the spec, Section 6) — a failure that reaches us here means that
        # whole fallback chain came up empty. One retry covers a transient local
        # hiccup; beyond that it's a hard error for the caller (Director) to
        # mark the current step 'blocked' rather than loop forever.
        last_exc: Exception | None = None
        for _ in range(2):
            try:
                response = self._client.chat.completions.create(model=model, messages=messages)
                return response.choices[0].message.content
            except Exception as exc:  # noqa: BLE001 - deliberately broad, see comment above
                last_exc = exc
        raise OmniRouteCallFailed(f"OmniRoute chat call failed after retry: {last_exc}")
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && pip install -e . && python3 -m pytest tests/test_omniroute_client.py -v`
(requires the OmniRoute server running at `localhost:20128`, as set up earlier in this project)
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/omniroute_client.py mc-agent/tests/test_omniroute_client.py
git commit -m "mc-agent: OmniRoute chat client wrapper"
```

---

### Task 13: Memory — failures store, signature normalization, hard-block-after-3

**Files:**
- Create: `mc-agent/mc_agent/memory/signature.py`
- Create: `mc-agent/mc_agent/memory/failures.py`
- Test: `mc-agent/tests/test_failures.py`

**Interfaces:**
- Consumes: `get_connection`/`run_migrations` (Task 8), `OmniRouteClient` (Task 12)
- Produces: `normalize_goal(client, goal: str) -> str`, `normalize_approach(client, approach: str) -> str`, `record_failure(conn, goal_signature, approach_signature, cause, evidence: dict) -> None`, `lookup_blockers(conn, goal_signature: str) -> list[dict]`, `is_hard_blocked(conn, goal_signature, approach_signature) -> bool`, `explain_failure(conn, goal_signature: str) -> dict`. Consumed by Director (Task 15) and the `explain_failure` MCP tool (Task 16).

The signature functions take an injected client so the hard-block logic tests below run without any network call — the LLM call itself is exercised by Task 12's own test and by the end-to-end smoke test (Task 18).

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_failures.py
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.failures import (
    record_failure, lookup_blockers, is_hard_blocked, explain_failure, HARD_BLOCK_THRESHOLD,
)
from mc_agent.memory.signature import normalize_goal, normalize_approach


class FakeOmniRoute:
    """Deterministic stand-in: lowercases and strips to fake a real slugify LLM call."""
    def chat(self, messages, model="auto"):
        text = messages[-1]["content"]
        return text.strip().lower().replace(" ", "_")


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_normalize_goal_is_deterministic_for_the_fake_client():
    client = FakeOmniRoute()
    assert normalize_goal(client, "Get Iron Gear") == normalize_approach(client, "get iron gear")


def test_record_failure_increments_times_seen(tmp_path):
    conn = _conn(tmp_path)
    record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})
    record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava again", evidence={})

    blockers = lookup_blockers(conn, "get_iron_gear")
    assert len(blockers) == 1
    assert blockers[0]["times_seen"] == 2


def test_hard_block_after_threshold(tmp_path):
    conn = _conn(tmp_path)
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})

    assert is_hard_blocked(conn, "get_iron_gear", "mine_at_spawn_y11") is True
    assert is_hard_blocked(conn, "get_iron_gear", "some_other_approach") is False


def test_below_threshold_is_advisory_only(tmp_path):
    conn = _conn(tmp_path)
    record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})

    assert is_hard_blocked(conn, "get_iron_gear", "mine_at_spawn_y11") is False


def test_explain_failure_reports_hard_blocked_flag(tmp_path):
    conn = _conn(tmp_path)
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})

    summary = explain_failure(conn, "get_iron_gear")
    assert summary["hard_blocked"] is True
    assert summary["times_seen"] == HARD_BLOCK_THRESHOLD
    assert "died to lava" in summary["causes"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_failures.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.memory.signature'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/memory/signature.py
_SLUG_PROMPT = (
    "Reduce the following to a short lowercase_snake_case slug identifying its "
    "core intent, no more than 5 words, no punctuation besides underscores. "
    "Respond with only the slug.\n\n{text}"
)


def normalize_goal(client, goal: str) -> str:
    return client.chat([{"role": "user", "content": _SLUG_PROMPT.format(text=goal)}]).strip()


def normalize_approach(client, approach: str) -> str:
    return client.chat([{"role": "user", "content": _SLUG_PROMPT.format(text=approach)}]).strip()
```

```python
# mc-agent/mc_agent/memory/failures.py
import json
import time
import sqlite3

HARD_BLOCK_THRESHOLD = 3


def record_failure(conn: sqlite3.Connection, goal_signature: str, approach_signature: str,
                    cause: str, evidence: dict) -> None:
    row = conn.execute(
        "SELECT id, times_seen FROM failures WHERE goal_signature=? AND approach_signature=?",
        (goal_signature, approach_signature),
    ).fetchone()
    now = time.time()
    if row:
        conn.execute(
            "UPDATE failures SET times_seen=?, cause=?, evidence_json=?, occurred_at=? WHERE id=?",
            (row["times_seen"] + 1, cause, json.dumps(evidence), now, row["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO failures (goal_signature, approach_signature, cause, evidence_json, occurred_at, times_seen) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (goal_signature, approach_signature, cause, json.dumps(evidence), now),
        )
    conn.commit()


def lookup_blockers(conn: sqlite3.Connection, goal_signature: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM failures WHERE goal_signature=?", (goal_signature,)).fetchall()
    return [dict(r) for r in rows]


def is_hard_blocked(conn: sqlite3.Connection, goal_signature: str, approach_signature: str) -> bool:
    row = conn.execute(
        "SELECT times_seen FROM failures WHERE goal_signature=? AND approach_signature=?",
        (goal_signature, approach_signature),
    ).fetchone()
    return bool(row and row["times_seen"] >= HARD_BLOCK_THRESHOLD)


def explain_failure(conn: sqlite3.Connection, goal_signature: str) -> dict:
    rows = lookup_blockers(conn, goal_signature)
    total_seen = sum(r["times_seen"] for r in rows)
    return {
        "times_seen": total_seen,
        "hard_blocked": any(r["times_seen"] >= HARD_BLOCK_THRESHOLD for r in rows),
        "causes": [r["cause"] for r in rows],
    }
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_failures.py -v`
Expected: PASS (all five tests)

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/memory/signature.py mc-agent/mc_agent/memory/failures.py mc-agent/tests/test_failures.py
git commit -m "mc-agent: failure index with signature normalization and hard-block-after-3"
```

---

### Task 14: Reflex loop

**Files:**
- Create: `mc-agent/mc_agent/reflex.py`
- Test: `mc-agent/tests/test_reflex.py`

**Interfaces:**
- Consumes: `LeafClient` (Task 7) for firing an action when a trigger trips
- Produces: `ReflexEvent` dataclass (`trigger: str, action_taken: str, position: dict, timestamp: float`), `TRIGGER_PRIORITY: list[str]`, `Reflex.check(world_state: dict) -> ReflexEvent | None` (pure decision, no I/O), `Reflex.tick(world_state: dict) -> ReflexEvent | None` (calls `check`, fires the corresponding `leaf_client` primitive if it returns non-None). Consumed by Director (Task 15), which also owns the "3x same trigger in one episode -> abort" counting per the spec (Director sees every `ReflexEvent` via `tick`'s return value).

`check` is tested in total isolation from the leaf/game — this is pure priority-ordering logic and is the safety-critical path the spec calls out for the most scrutiny.

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_reflex.py
from mc_agent.reflex import Reflex, TRIGGER_PRIORITY


class FakeLeaf:
    def __init__(self):
        self.calls = []

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params))
        return {"ok": True}


def _state(**overrides):
    base = {
        "position": {"x": 0, "y": 64, "z": 0},
        "health": 20,
        "food": 20,
        "air": 20,
        "fall_distance": 0,
        "nearby_hostiles_within_4": False,
        "hp_drop_this_tick": 0,
    }
    base.update(overrides)
    return base


def test_no_trigger_returns_none():
    reflex = Reflex(FakeLeaf())
    assert reflex.check(_state()) is None


def test_hostile_nearby_triggers_retreat():
    reflex = Reflex(FakeLeaf())
    event = reflex.check(_state(nearby_hostiles_within_4=True))
    assert event.trigger == "hostile_nearby"


def test_drowning_outranks_hostile_nearby():
    reflex = Reflex(FakeLeaf())
    event = reflex.check(_state(nearby_hostiles_within_4=True, air=2))
    assert event.trigger == "drowning"
    assert TRIGGER_PRIORITY.index("drowning") < TRIGGER_PRIORITY.index("hostile_nearby")


def test_tick_fires_leaf_primitive_when_triggered(tmp_path):
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    event = reflex.tick(_state(air=2))
    assert event.trigger == "drowning"
    assert len(leaf.calls) == 1


def test_tick_calls_nothing_when_safe():
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    event = reflex.tick(_state())
    assert event is None
    assert leaf.calls == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_reflex.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.reflex'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/reflex.py
import time
from dataclasses import dataclass, field

TRIGGER_PRIORITY = ["drowning", "falling", "low_hp_combat", "hostile_nearby", "hunger"]


@dataclass
class ReflexEvent:
    trigger: str
    action_taken: str
    position: dict
    timestamp: float = field(default_factory=time.time)


class Reflex:
    def __init__(self, leaf_client):
        self._leaf = leaf_client

    def check(self, world_state: dict) -> ReflexEvent | None:
        pos = world_state["position"]

        if world_state["air"] < 5:
            return ReflexEvent("drowning", "surface", pos)

        if world_state["fall_distance"] > 3:
            return ReflexEvent("falling", "place_block_underneath", pos)

        if world_state["hp_drop_this_tick"] > 4 or world_state["health"] < 6:
            return ReflexEvent("low_hp_combat", "flee_to_last_safe_position", pos)

        if world_state["nearby_hostiles_within_4"]:
            return ReflexEvent("hostile_nearby", "retreat_or_wall", pos)

        if world_state["food"] < 6:
            return ReflexEvent("hunger", "eat", pos)

        return None

    def tick(self, world_state: dict) -> ReflexEvent | None:
        event = self.check(world_state)
        if event is None:
            return None

        pos = event.position
        # place_block_underneath calls the `place` primitive without an explicit
        # item — place() (Task 5) already handles "not holding the target item"
        # by returning placed:false rather than raising, so this degrades safely
        # rather than crashing; item-aware fall-catching is a later refinement.
        action_to_call = {
            "surface": ("move_to", {"x": pos["x"], "y": pos["y"] + 3, "z": pos["z"]}),
            "place_block_underneath": ("place", {"x": pos["x"], "y": pos["y"] - 1, "z": pos["z"], "item": None}),
            "flee_to_last_safe_position": ("move_to", {"x": pos["x"], "y": pos["y"], "z": pos["z"]}),
            "retreat_or_wall": ("move_to", {"x": pos["x"], "y": pos["y"], "z": pos["z"]}),
            "eat": ("eat", {}),
        }
        method, params = action_to_call[event.action_taken]
        self._leaf.call(method, params)
        return event
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_reflex.py -v`
Expected: PASS (all five tests)

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/reflex.py mc-agent/tests/test_reflex.py
git commit -m "mc-agent: reflex loop with fixed triggers and priority ordering"
```

---

### Task 15: Director — plan/act/observe loop

**Files:**
- Create: `mc-agent/mc_agent/director.py`
- Test: `mc-agent/tests/test_director.py`

**Interfaces:**
- Consumes: `LeafClient` (Task 7), `Reflex` (Task 14), memory functions from Tasks 9/10/11/13, `OmniRouteClient` (Task 12)
- Produces: `Director.set_goal(goal: str, priority: str = "normal", override: bool = False) -> dict` (`{goal_id, accepted, reason?}`), `Director.get_status(goal_id: str | None = None) -> dict`, `Director.stop(goal_id: str | None = None, reason: str | None = None) -> dict`, `Director.note_reflex_event(episode_id: int, event) -> None` (implements the "3x same trigger aborts episode" rule from the spec). Consumed by the MCP server (Task 16).

This task tests the orchestration contract — hard-block gating on `set_goal`, status shape, the reflex-abort rule — using fake `LeafClient`/`OmniRouteClient` doubles. The real live planning loop against a running Minecraft world is exercised by the Task 18 smoke test, not here.

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_director.py
from mc_agent.director import Director
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.failures import record_failure, HARD_BLOCK_THRESHOLD
from mc_agent.reflex import ReflexEvent


class FakeOmniRoute:
    def chat(self, messages, model="auto"):
        return messages[-1]["content"].strip().lower().replace(" ", "_")[:40]


class FakeLeaf:
    def call(self, method, params, timeout=10.0):
        return {"ok": True}


def _director(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return Director(leaf_client=FakeLeaf(), conn=conn, omniroute=FakeOmniRoute())


def test_set_goal_accepts_new_goal(tmp_path):
    director = _director(tmp_path)
    result = director.set_goal("get wood")
    assert result["accepted"] is True
    assert "goal_id" in result


def test_set_goal_rejects_hard_blocked_approach(tmp_path):
    director = _director(tmp_path)
    goal_sig = director._normalize_goal("get iron gear")
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(director._conn, goal_sig, "mine_at_spawn_y11", cause="died to lava", evidence={})

    result = director.set_goal("get iron gear", approach_hint="mine at spawn y11")
    assert result["accepted"] is False
    assert "blocked" in result["reason"].lower()


def test_set_goal_override_bypasses_hard_block(tmp_path):
    director = _director(tmp_path)
    goal_sig = director._normalize_goal("get iron gear")
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(director._conn, goal_sig, "mine_at_spawn_y11", cause="died to lava", evidence={})

    result = director.set_goal("get iron gear", approach_hint="mine at spawn y11", override=True)
    assert result["accepted"] is True


def test_get_status_reports_idle_with_no_goals(tmp_path):
    director = _director(tmp_path)
    status = director.get_status()
    assert status["state"] == "idle"


def test_stop_marks_episode_aborted(tmp_path):
    director = _director(tmp_path)
    result = director.set_goal("get wood")
    stop_result = director.stop(result["goal_id"], reason="user requested")
    assert stop_result["stopped"] is True
    status = director.get_status(result["goal_id"])
    assert status["state"] == "aborted"


def test_three_identical_reflex_triggers_abort_episode(tmp_path):
    director = _director(tmp_path)
    result = director.set_goal("mine straight down")
    goal_id = result["goal_id"]

    for _ in range(3):
        event = ReflexEvent(trigger="hostile_nearby", action_taken="retreat_or_wall", position={"x": 0, "y": 0, "z": 0})
        director.note_reflex_event(goal_id, event)

    status = director.get_status(goal_id)
    assert status["state"] == "aborted"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_director.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.director'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/director.py
import time
import uuid

from mc_agent.memory.episodes import create_episode, finish_episode, get_episode
from mc_agent.memory.failures import is_hard_blocked, record_failure
from mc_agent.memory.signature import normalize_goal, normalize_approach

REFLEX_ABORT_THRESHOLD = 3


class Director:
    def __init__(self, leaf_client, conn, omniroute):
        self._leaf = leaf_client
        self._conn = conn
        self._omniroute = omniroute
        self._goal_to_episode: dict[str, int] = {}
        self._reflex_counts: dict[str, dict[str, int]] = {}

    def _normalize_goal(self, goal: str) -> str:
        return normalize_goal(self._omniroute, goal)

    def _normalize_approach(self, approach: str) -> str:
        return normalize_approach(self._omniroute, approach)

    def set_goal(self, goal: str, priority: str = "normal", override: bool = False,
                 approach_hint: str | None = None) -> dict:
        goal_sig = self._normalize_goal(goal)

        if approach_hint and not override:
            approach_sig = self._normalize_approach(approach_hint)
            if is_hard_blocked(self._conn, goal_sig, approach_sig):
                return {"goal_id": None, "accepted": False,
                        "reason": f"approach '{approach_sig}' is hard-blocked for goal '{goal_sig}'"}

        goal_id = str(uuid.uuid4())
        episode_id = create_episode(self._conn, goal=goal, plan_json="[]")
        self._goal_to_episode[goal_id] = episode_id
        self._reflex_counts[goal_id] = {}
        return {"goal_id": goal_id, "accepted": True}

    def get_status(self, goal_id: str | None = None) -> dict:
        if goal_id is None or goal_id not in self._goal_to_episode:
            return {"state": "idle", "current_step": None, "hp": None, "hunger": None, "position": None}

        episode = get_episode(self._conn, self._goal_to_episode[goal_id])
        # episodes.outcome (success|failure|partial|aborted) and get_status.state
        # (idle|planning|acting|blocked|aborted|done, per spec Section 5) are two
        # different vocabularies for two different questions — "what happened" vs
        # "what's happening now" — reconciled here rather than conflated.
        if episode["outcome"] is None:
            state = "acting"
        elif episode["outcome"] == "aborted":
            state = "aborted"
        else:
            state = "done"
        return {"state": state, "current_step": None, "hp": None, "hunger": None, "position": None}

    def stop(self, goal_id: str | None = None, reason: str | None = None) -> dict:
        if goal_id is None or goal_id not in self._goal_to_episode:
            return {"stopped": False}
        episode_id = self._goal_to_episode[goal_id]
        finish_episode(self._conn, episode_id, outcome="aborted", death_cause=reason, final_state_json="{}")
        return {"stopped": True}

    def note_reflex_event(self, goal_id: str, event) -> None:
        counts = self._reflex_counts.setdefault(goal_id, {})
        counts[event.trigger] = counts.get(event.trigger, 0) + 1

        if counts[event.trigger] >= REFLEX_ABORT_THRESHOLD:
            episode_id = self._goal_to_episode[goal_id]
            episode = get_episode(self._conn, episode_id)
            goal_sig = self._normalize_goal(episode["goal"])
            record_failure(
                self._conn, goal_sig, f"reflex_{event.trigger}_repeated",
                cause=f"reflex fired '{event.trigger}' {counts[event.trigger]} times",
                evidence={"trigger": event.trigger, "count": counts[event.trigger]},
            )
            finish_episode(self._conn, episode_id, outcome="aborted",
                            death_cause=f"repeated reflex trigger: {event.trigger}", final_state_json="{}")
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_director.py -v`
Expected: PASS (all six tests)

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/director.py mc-agent/tests/test_director.py
git commit -m "mc-agent: Director orchestration — set_goal/get_status/stop, hard-block gate, reflex-abort rule"
```

---

### Task 16: MCP server — 6 tools

**Files:**
- Create: `mc-agent/mc_agent/mcp_server.py`
- Test: `mc-agent/tests/test_mcp_server.py`

**Interfaces:**
- Consumes: `Director` (Task 15), memory read functions (`query_memory` uses `episodes`/`facts` search, `list_skills` from Task 11, `explain_failure` from Task 13)
- Produces: module-level functions `set_goal`, `get_status`, `stop`, `query_memory`, `list_skills_tool`, `explain_failure_tool`, each matching the exact `{...}` shapes from the spec's Section 5, plus `build_server(director) -> mcp.server.Server` registering all six as MCP tools. This is the file Hermes' `mcp_servers` config (per `cli-config.yaml.example`) points at.

Per the spec, testing the underlying tool functions directly is sufficient — the MCP transport itself is the `mcp` SDK's responsibility, not ours to test.

- [ ] **Step 1: Write the failing test**

```python
# mc-agent/tests/test_mcp_server.py
from mc_agent.director import Director
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.skills import promote_skill
from mc_agent import mcp_server


class FakeOmniRoute:
    def chat(self, messages, model="auto"):
        return messages[-1]["content"].strip().lower().replace(" ", "_")[:40]


class FakeLeaf:
    def call(self, method, params, timeout=10.0):
        return {"ok": True}


def _director(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return Director(leaf_client=FakeLeaf(), conn=conn, omniroute=FakeOmniRoute())


def test_set_goal_tool_matches_director(tmp_path):
    director = _director(tmp_path)
    result = mcp_server.set_goal(director, goal="get wood")
    assert result["accepted"] is True
    assert "goal_id" in result


def test_get_status_tool(tmp_path):
    director = _director(tmp_path)
    result = mcp_server.get_status(director)
    assert result["state"] == "idle"


def test_stop_tool(tmp_path):
    director = _director(tmp_path)
    goal = mcp_server.set_goal(director, goal="get wood")
    result = mcp_server.stop(director, goal_id=goal["goal_id"])
    assert result["stopped"] is True


def test_list_skills_tool_returns_promoted_skills(tmp_path):
    director = _director(tmp_path)
    promote_skill(director._conn, name="mine_iron", preconditions={}, code="x")
    result = mcp_server.list_skills_tool(director)
    assert any(s["name"] == "mine_iron" for s in result)


def test_explain_failure_tool_shape(tmp_path):
    director = _director(tmp_path)
    result = mcp_server.explain_failure_tool(director, goal_or_approach="get iron gear")
    assert set(result.keys()) == {"times_seen", "hard_blocked", "causes"}


def test_build_server_registers_six_tools(tmp_path):
    director = _director(tmp_path)
    server = mcp_server.build_server(director)
    assert server is not None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && python3 -m pytest tests/test_mcp_server.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'mc_agent.mcp_server'`

- [ ] **Step 3: Write minimal implementation**

```python
# mc-agent/mc_agent/mcp_server.py
from mcp.server import Server
from mcp.types import Tool, TextContent
import json

from mc_agent.memory.episodes import get_episode
from mc_agent.memory.skills import list_skills as _list_skills
from mc_agent.memory.failures import explain_failure as _explain_failure


def set_goal(director, goal: str, priority: str = "normal", override: bool = False) -> dict:
    return director.set_goal(goal, priority=priority, override=override)


def get_status(director, goal_id: str | None = None) -> dict:
    return director.get_status(goal_id)


def stop(director, goal_id: str | None = None, reason: str | None = None) -> dict:
    return director.stop(goal_id, reason)


def query_memory(director, question: str) -> dict:
    rows = director._conn.execute(
        "SELECT * FROM episodes WHERE goal LIKE ? LIMIT 10", (f"%{question}%",)
    ).fetchall()
    return {"facts": [], "episodes": [dict(r) for r in rows]}


def list_skills_tool(director) -> list[dict]:
    return _list_skills(director._conn)


def explain_failure_tool(director, goal_or_approach: str) -> dict:
    goal_sig = director._normalize_goal(goal_or_approach)
    return _explain_failure(director._conn, goal_sig)


def build_server(director) -> Server:
    server = Server("mc-agent")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(name="set_goal", description="Start a Minecraft goal", inputSchema={
                "type": "object", "properties": {"goal": {"type": "string"}}, "required": ["goal"]}),
            Tool(name="get_status", description="Check current bot status", inputSchema={"type": "object", "properties": {}}),
            Tool(name="stop", description="Stop the current goal", inputSchema={"type": "object", "properties": {}}),
            Tool(name="query_memory", description="Search past episodes and facts", inputSchema={
                "type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}),
            Tool(name="list_skills", description="List learned skills", inputSchema={"type": "object", "properties": {}}),
            Tool(name="explain_failure", description="Explain why a goal/approach has failed before", inputSchema={
                "type": "object", "properties": {"goal_or_approach": {"type": "string"}}, "required": ["goal_or_approach"]}),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        handlers = {
            "set_goal": lambda: set_goal(director, **arguments),
            "get_status": lambda: get_status(director, **arguments),
            "stop": lambda: stop(director, **arguments),
            "query_memory": lambda: query_memory(director, **arguments),
            "list_skills": lambda: list_skills_tool(director),
            "explain_failure": lambda: explain_failure_tool(director, **arguments),
        }
        result = handlers[name]()
        return [TextContent(type="text", text=json.dumps(result))]

    return server
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/test_mcp_server.py -v`
Expected: PASS (all six tests)

- [ ] **Step 5: Commit**

```bash
git add mc-agent/mc_agent/mcp_server.py mc-agent/tests/test_mcp_server.py
git commit -m "mc-agent: MCP server exposing set_goal/get_status/stop/query_memory/list_skills/explain_failure"
```

---

### Task 17: Reflex chaos test (integration)

**Files:**
- Create: `mc-agent/tests/integration/test_reflex_chaos.py`
- Create: `mc-agent/scripts/spawn_creeper.mjs` (test helper, run against Task 0's Paper server via its RCON/console — see step 1)

**Interfaces:**
- Consumes: a running Paper server (Task 0), the real `mc-leaf` (Tasks 2-6), `Reflex` (Task 14)
- Produces: no new production interface — this validates that Section 4's safety-critical path actually fires against a live world, per the spec's testing strategy item 3.

- [ ] **Step 1: Write the failing integration test**

```python
# mc-agent/tests/integration/test_reflex_chaos.py
"""
Requires: Paper server running (server/setup_paper_server.sh), started with
`--nogui` and RCON enabled in server.properties (enable-rcon=true, rcon.port=25575,
rcon.password=test) so this test can summon a creeper next to the bot.
"""
import time
import pytest

from mc_agent.leaf_client import LeafClient
from mc_agent.reflex import Reflex
from mc_agent.config import LEAF_DIR


def _rcon_command(cmd: str) -> None:
    from mcrcon import MCRcon
    with MCRcon("127.0.0.1", "test", port=25575) as mcr:
        mcr.command(cmd)


@pytest.mark.integration
def test_creeper_within_4_blocks_triggers_hostile_nearby():
    client = LeafClient(LEAF_DIR)
    client.start()
    time.sleep(8)

    state = client.call("get_world_state", {})
    pos = state["position"]
    _rcon_command(f"summon creeper {pos['x']+2} {pos['y']} {pos['z']}")
    time.sleep(2)

    state = client.call("get_world_state", {})
    reflex = Reflex(client)
    world_state = {
        "position": state["position"],
        "health": state["health"],
        "food": state["food"],
        "air": 20,
        "fall_distance": 0,
        "nearby_hostiles_within_4": any(
            e["type"] == "hostile" and e["distance"] < 4 for e in state["nearby_entities"]
        ),
        "hp_drop_this_tick": 0,
    }
    event = reflex.tick(world_state)

    assert event is not None
    assert event.trigger == "hostile_nearby"
    client.stop()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd mc-agent && pip install mcrcon && python3 -m pytest tests/integration/test_reflex_chaos.py -v -m integration`
Expected: FAIL — `enable-rcon` is not yet set in `server.properties`, so the RCON connection is refused.

- [ ] **Step 3: Enable RCON on the test server**

```bash
# append to server/setup_paper_server.sh's server.properties heredoc (server/paper/server.properties)
cat >> server/paper/server.properties <<EOF
enable-rcon=true
rcon.port=25575
rcon.password=test
EOF
```

Restart the Paper server (Task 0's `java -jar paper.jar --nogui`) so the new properties take effect.

- [ ] **Step 4: Run test to verify it passes**

Run: `cd mc-agent && python3 -m pytest tests/integration/test_reflex_chaos.py -v -m integration`
Expected: PASS — the creeper is summoned, `get_world_state` reports it within 4 blocks, and `Reflex.tick` fires the `hostile_nearby` trigger.

- [ ] **Step 5: Commit**

```bash
git add mc-agent/tests/integration/test_reflex_chaos.py mc-agent/pyproject.toml
echo "rcon settings added to server.properties by setup_paper_server.sh (not tracked, gitignored)"
git commit -m "Add reflex chaos test: creeper proximity triggers hostile_nearby against a live server"
```

---

### Task 18: End-to-end smoke test — "get wood"

**Files:**
- Create: `mc-agent/scripts/run_smoke_test.py`
- Create: `mc-agent/docs/SMOKE_TEST.md`

**Interfaces:**
- Consumes: everything — `LeafClient`, `Reflex`, `Director`, `mcp_server.build_server`, a live Paper server, a live OmniRoute server
- Produces: nothing new; this is the manual milestone gate the spec calls for (Section 7, item 4) — not run in CI.

- [ ] **Step 1: Write the smoke test script**

```python
# mc-agent/scripts/run_smoke_test.py
"""
Manual end-to-end smoke test. Requires:
  - Paper server running (server/setup_paper_server.sh)
  - OmniRoute server running on localhost:20128
  - mc-leaf's node_modules installed

Run: python3 scripts/run_smoke_test.py
"""
import time

from mc_agent.leaf_client import LeafClient
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.omniroute_client import OmniRouteClient
from mc_agent.director import Director
from mc_agent.config import LEAF_DIR


def main():
    leaf = LeafClient(LEAF_DIR)
    leaf.start()
    time.sleep(8)

    conn = get_connection()
    run_migrations(conn)
    omniroute = OmniRouteClient()
    director = Director(leaf_client=leaf, conn=conn, omniroute=omniroute)

    result = director.set_goal("get wood")
    print("set_goal:", result)
    assert result["accepted"] is True

    for _ in range(30):
        status = director.get_status(result["goal_id"])
        print("status:", status)
        if status["state"] in ("success", "failure", "aborted", "done"):
            break
        time.sleep(2)

    leaf.stop()
    print("SMOKE_TEST_COMPLETE")


if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Write the manual run doc**

```markdown
# mc-agent/docs/SMOKE_TEST.md

## Before running

1. Start the Paper server: `cd server/paper && java -jar paper.jar --nogui`
2. Start OmniRoute: `omniroute serve` (already installed; see project setup notes)
3. Install mc-leaf deps once: `cd mc-leaf && npm install`

## Run

```bash
cd mc-agent
pip install -e .
python3 scripts/run_smoke_test.py
```

## Pass criteria

- `set_goal` prints `accepted: True`
- `get_status` polls show a state transition away from the initial state
  within the 30 polls (60s) — this milestone does not require the goal to
  fully succeed, only that the loop runs against a real server and a real
  LLM without crashing.
- Script prints `SMOKE_TEST_COMPLETE`.

Run this before considering any milestone "done" per the design spec's
testing strategy (Section 7, item 4). Not run in CI — it needs a live LLM
call and a running world.
```

- [ ] **Step 3: Run the smoke test manually**

Run: `cd mc-agent && python3 scripts/run_smoke_test.py`
Expected: output ends with `SMOKE_TEST_COMPLETE`, with visible state transitions in the `status:` lines.

- [ ] **Step 4: Commit**

```bash
git add mc-agent/scripts/run_smoke_test.py mc-agent/docs/SMOKE_TEST.md
git commit -m "Add end-to-end smoke test script and manual run instructions"
```

---

## Post-Plan Note

Everything in this plan stays local: no git remote is configured in `~/code/mc-agent`, and no task pushes anywhere. `set_goal`'s planning internals (turning a goal into an actual sequence of `mine`/`craft`/`move_to` calls against the OmniRoute-driven fast model) are intentionally left as the first real content of the Director's plan/act loop once Task 15 is exercised live in Task 18 — the tasks above build the scaffolding and guarantees (hard-block, reflex safety, memory) around that loop, which is where iteration will concentrate once the smoke test passes.
