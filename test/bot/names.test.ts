import { test } from 'node:test'
import assert from 'node:assert/strict'
import { canonicalName } from '../../src/bot/names.ts'

test('strips the default namespace and normalises spacing and case', () => {
  assert.equal(canonicalName('minecraft:oak_log'), 'oak_log')
  assert.equal(canonicalName('oak_log'), 'oak_log')
  assert.equal(canonicalName('oak log'), 'oak_log')
  assert.equal(canonicalName('  MINECRAFT:Oak_Log '), 'oak_log')
})
