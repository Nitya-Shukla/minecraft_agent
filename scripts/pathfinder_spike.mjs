// scripts/pathfinder_spike.mjs
import { createBot } from 'mineflayer'
import pathfinderPkg from 'mineflayer-pathfinder'
const { pathfinder, Movements, goals } = pathfinderPkg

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
