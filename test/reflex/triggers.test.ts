import { test } from 'node:test'
import assert from 'node:assert/strict'
import { detect, TRIGGER_PRIORITY, HOSTILE_TRIGGER_RADIUS } from '../../src/reflex/triggers.ts'
import type { WorldState, EntityRef } from '../../src/bot/types.ts'

// A fully-healthy, fully-safe baseline. Every test overrides only the
// field(s) its trigger cares about -- this is the whole point of `detect`
// being pure over WorldState: no bot, no fakes, one-line construction.
function ws(overrides: Partial<WorldState> = {}): WorldState {
  return {
    position: { x: 0, y: 64, z: 0 },
    health: 20,
    food: 20,
    air: 20,
    isOnGround: true,
    velocityY: 0,
    distanceToGroundBelow: 0,
    standingOn: 'stone',
    inventory: [],
    notableBlocks: {},
    nearbyEntities: [],
    nearbyHostiles: [],
    ...overrides,
  }
}

function hostile(distance: number): EntityRef {
  return { name: 'zombie', position: { x: distance, y: 64, z: 0 }, distance }
}

// --- drowning ---------------------------------------------------------

test('air below 5 fires drowning', () => {
  assert.equal(detect(ws({ air: 4 }), null), 'drowning')
})

test('air at exactly 5 does not fire drowning', () => {
  assert.equal(detect(ws({ air: 5 }), null), null)
})

// --- falling ------------------------------------------------------------

test('airborne, descending, with nothing below within scan range fires falling', () => {
  const state = ws({ isOnGround: false, velocityY: -0.2, distanceToGroundBelow: null })
  assert.equal(detect(state, null), 'falling')
})

test('airborne, descending, more than 3 empty blocks below fires falling', () => {
  const state = ws({ isOnGround: false, velocityY: -0.2, distanceToGroundBelow: 4 })
  assert.equal(detect(state, null), 'falling')
})

test('exactly 3 empty blocks below does not fire falling (not "more than 3")', () => {
  const state = ws({ isOnGround: false, velocityY: -0.2, distanceToGroundBelow: 3 })
  assert.equal(detect(state, null), null)
})

test('grounded with nothing below (e.g. standing at the lip of a shaft) does not fire falling', () => {
  const state = ws({ isOnGround: true, velocityY: 0, distanceToGroundBelow: null })
  assert.equal(detect(state, null), null)
})

test('top of a jump arc -- airborne, velocityY exactly 0, ground not yet found -- does not fire falling', () => {
  // Gravity hasn't started pulling it down yet on this tick: velocityY is
  // still 0 (or positive on the way up), not negative. This is the case
  // the brief calls out explicitly as a false-positive to avoid.
  const state = ws({ isOnGround: false, velocityY: 0, distanceToGroundBelow: null })
  assert.equal(detect(state, null), null)
})

test('rising (velocityY positive), airborne, ground not found does not fire falling', () => {
  const state = ws({ isOnGround: false, velocityY: 0.3, distanceToGroundBelow: null })
  assert.equal(detect(state, null), null)
})

// --- lowHpCombat ----------------------------------------------------------

test('a health drop greater than 4 since the previous observation fires lowHpCombat', () => {
  assert.equal(detect(ws({ health: 15 }), 20), 'lowHpCombat')
})

test('a health drop of exactly 4 does not fire lowHpCombat on drop alone', () => {
  assert.equal(detect(ws({ health: 16 }), 20), null)
})

test('health below 6 fires lowHpCombat regardless of trend', () => {
  assert.equal(detect(ws({ health: 5 }), 5), 'lowHpCombat')
})

test('health at exactly 6 does not fire lowHpCombat on the absolute check alone', () => {
  assert.equal(detect(ws({ health: 6 }), 6), null)
})

test('previousHealth of null (first observation ever) never fires the drop branch and never throws', () => {
  assert.doesNotThrow(() => detect(ws({ health: 20 }), null))
  assert.equal(detect(ws({ health: 20 }), null), null)
})

// --- hostileNearby ----------------------------------------------------

test('a hostile exactly at HOSTILE_TRIGGER_RADIUS fires hostileNearby', () => {
  const state = ws({ nearbyHostiles: [hostile(HOSTILE_TRIGGER_RADIUS)] })
  assert.equal(detect(state, null), 'hostileNearby')
})

test('a hostile just beyond HOSTILE_TRIGGER_RADIUS does not fire hostileNearby', () => {
  const state = ws({ nearbyHostiles: [hostile(HOSTILE_TRIGGER_RADIUS + 0.01)] })
  assert.equal(detect(state, null), null)
})

test('no hostiles at all does not fire hostileNearby', () => {
  assert.equal(detect(ws({ nearbyHostiles: [] }), null), null)
})

// --- hunger -------------------------------------------------------------

test('food below 6 fires hunger', () => {
  assert.equal(detect(ws({ food: 5 }), null), 'hunger')
})

test('food at exactly 6 does not fire hunger', () => {
  assert.equal(detect(ws({ food: 6 }), null), null)
})

// --- nothing wrong --------------------------------------------------------

test('a fully healthy, safe WorldState fires nothing', () => {
  assert.equal(detect(ws(), 20), null)
})

// --- priority order ----------------------------------------------------

test('TRIGGER_PRIORITY is the full, ordered set of trigger names', () => {
  assert.deepEqual(TRIGGER_PRIORITY, [
    'drowning',
    'falling',
    'lowHpCombat',
    'hostileNearby',
    'hunger',
  ])
})

test('drowning beats hostileNearby when both are simultaneously true', () => {
  const state = ws({ air: 2, nearbyHostiles: [hostile(1)] })
  assert.equal(detect(state, null), 'drowning')
})

test('falling beats lowHpCombat when both are simultaneously true', () => {
  const state = ws({
    isOnGround: false,
    velocityY: -0.5,
    distanceToGroundBelow: null,
    health: 4,
  })
  assert.equal(detect(state, 4), 'falling')
})

test('lowHpCombat beats hostileNearby when both are simultaneously true', () => {
  const state = ws({ health: 4, nearbyHostiles: [hostile(1)] })
  assert.equal(detect(state, 4), 'lowHpCombat')
})

test('hostileNearby beats hunger when both are simultaneously true', () => {
  const state = ws({ food: 3, nearbyHostiles: [hostile(1)] })
  assert.equal(detect(state, null), 'hostileNearby')
})

// --- never throws across the realistic edge-value space -----------------

test('detect never throws across a battery of edge-value WorldStates', () => {
  const edgeStates: Array<[WorldState, number | null]> = [
    [ws({ distanceToGroundBelow: null }), null],
    [ws({ nearbyHostiles: [] }), null],
    [ws({ health: 0 }), null],
    [ws({ health: 0 }), 0],
    [ws({ air: 0, food: 0, health: 0, isOnGround: false, velocityY: -10, distanceToGroundBelow: null, nearbyHostiles: [hostile(0)] }), 20],
    [ws({ velocityY: 0, isOnGround: false, distanceToGroundBelow: 0 }), null],
  ]
  for (const [state, previousHealth] of edgeStates) {
    assert.doesNotThrow(() => detect(state, previousHealth))
  }
})
