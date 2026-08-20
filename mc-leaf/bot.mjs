// mc-leaf/bot.mjs
import { createBot } from 'mineflayer'
import pathfinderPkg from 'mineflayer-pathfinder'
const { pathfinder, Movements } = pathfinderPkg

// Where the bot connects and who it logs in as. The Hermes plugin (and the
// stack script) configure this via MC_HOST / MC_PORT / MC_USERNAME in the
// daemon's environment; unset vars keep the historical defaults. A
// non-numeric MC_PORT falls back to the default (never NaN) -- loudly, so a
// typo'd port is visible in the daemon log instead of silently connecting
// to the wrong place.
export function resolveBotOptions(env = process.env) {
  const host = env.MC_HOST || '127.0.0.1'
  const username = env.MC_USERNAME || 'mc_agent'
  let port = 25565
  if (env.MC_PORT !== undefined && env.MC_PORT.trim() !== '') {
    if (/^\d+$/.test(env.MC_PORT.trim())) {
      port = Number.parseInt(env.MC_PORT.trim(), 10)
    } else {
      console.error(`mc-leaf: invalid MC_PORT ${JSON.stringify(env.MC_PORT)}, using ${port}`)
    }
  }
  return { host, port, username }
}

// `createBotFn` exists so unit tests can verify the env -> createBot wiring
// with a recording spy instead of a real Minecraft login.
export function makeBot({ createBotFn = createBot, ...overrides } = {}) {
  const { host, port, username } = { ...resolveBotOptions(), ...overrides }
  const bot = createBotFn({ host, port, username })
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
