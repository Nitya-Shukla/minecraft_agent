// mc-leaf/bot.mjs
import { createBot } from 'mineflayer'
import pathfinderPkg from 'mineflayer-pathfinder'
const { pathfinder, Movements } = pathfinderPkg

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
