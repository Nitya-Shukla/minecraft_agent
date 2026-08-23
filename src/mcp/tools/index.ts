import type { ToolDef } from './types.ts'
import { tool as moveToTool } from './move-to.ts'
import { tool as mineTool } from './mine.ts'
import { tool as placeTool } from './place.ts'
import { tool as craftTool } from './craft.ts'
import { tool as eatTool } from './eat.ts'
import { tool as abortTool } from './abort.ts'
import { tool as getWorldStateTool } from './get-world-state.ts'
import { tool as findBlocksTool } from './find-blocks.ts'
import { tool as getStatusTool } from './get-status.ts'
import { tool as tossTool } from './toss.ts'

export type { ToolDef, ToolContext } from './types.ts'

export const ALL_TOOLS: ToolDef<any>[] = [
  moveToTool,
  mineTool,
  placeTool,
  craftTool,
  eatTool,
  abortTool,
  getWorldStateTool,
  findBlocksTool,
  getStatusTool,
  tossTool,
]
