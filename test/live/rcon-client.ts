// test/live/rcon-client.ts
//
// A minimal Source RCON client (hand-rolled: int32 LE length-prefixed
// frames, auth packet type 3, command packet type 2), ported from the
// previous implementation's mc-leaf/test/primitives.integration.test.mjs
// (lines ~304-360). No RCON npm package exists in this repo's dependency
// tree and none should be added for this -- the protocol is small enough
// that hand-rolling it here is the whole point of "no new dependency".
//
// Contract matches server/setup_paper_server.sh's server.properties:
// enable-rcon=true, rcon.port=25575, rcon.password=test.
import net from 'node:net'

export const RCON_HOST = '127.0.0.1'
export const RCON_PORT = 25575
export const RCON_PASSWORD = 'test'

function rconFrame(id: number, type: number, body: string): Buffer {
  const bodyBuf = Buffer.from(body, 'utf8')
  const buf = Buffer.alloc(14 + bodyBuf.length)
  buf.writeInt32LE(10 + bodyBuf.length, 0)
  buf.writeInt32LE(id, 4)
  buf.writeInt32LE(type, 8)
  bodyBuf.copy(buf, 12)
  // Two trailing NUL bytes are already zeroed by Buffer.alloc.
  return buf
}

/**
 * Sends `commands` in order over one authenticated RCON connection and
 * resolves with each command's response body, in the same order. Rejects
 * on a connection/auth failure or a 5s stall waiting for a reply.
 */
export function rconCommands(commands: string[]): Promise<string[]> {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({ host: RCON_HOST, port: RCON_PORT })
    socket.setTimeout(5000, () => {
      socket.destroy()
      reject(new Error('rcon timeout'))
    })
    socket.on('error', reject)

    let buffer = Buffer.alloc(0)
    let nextId = 1
    let pendingIndex = -1 // -1: waiting for the auth response
    const responses: string[] = []

    const sendNext = (): void => {
      pendingIndex += 1
      if (pendingIndex >= commands.length) {
        socket.end()
        resolve(responses)
        return
      }
      socket.write(rconFrame(++nextId, 2, commands[pendingIndex]!))
    }

    socket.on('connect', () => socket.write(rconFrame(nextId, 3, RCON_PASSWORD)))
    socket.on('data', (chunk: Buffer) => {
      buffer = Buffer.concat([buffer, chunk])
      while (buffer.length >= 4) {
        const size = buffer.readInt32LE(0)
        if (buffer.length < 4 + size) break
        const id = buffer.readInt32LE(4)
        const body = buffer.toString('utf8', 12, 4 + size - 2)
        buffer = buffer.subarray(4 + size)
        if (pendingIndex === -1) {
          if (id === -1) {
            socket.destroy()
            reject(new Error('rcon auth failed'))
            return
          }
          sendNext()
        } else {
          responses.push(body)
          sendNext()
        }
      }
    })
  })
}

export async function rconCommand(command: string): Promise<string> {
  const [response] = await rconCommands([command])
  return response ?? ''
}
