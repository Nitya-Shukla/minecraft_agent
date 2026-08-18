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
  let id, method, params
  try {
    ({ id, method, params } = JSON.parse(line))
  } catch (err) {
    console.error('mc-leaf: failed to parse input line:', err.message)
    return
  }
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
