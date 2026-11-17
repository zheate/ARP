// Keep Tauri's hot-reloading development server while serving React's
// production runtime. The React development runtime retains substantially more
// transient render metadata during a continuous measurement stream.
import { fileURLToPath } from "node:url"
import path from "node:path"

export const createProductionDevServer = async (options = {}) => {
  process.env.NODE_ENV = "production"
  const { createServer } = await import("vite")
  const server = await createServer(options)
  try {
    await server.listen()
    return server
  } catch (error) {
    await server.close()
    throw error
  }
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
if (isMain) await runStandalone()

async function runStandalone() {
  const parentPid = process.ppid
  if (parentPid <= 1) process.exit(0)

  const server = await createProductionDevServer()
  server.printUrls()

  let closing = false

  const close = async () => {
    if (closing) return
    closing = true
    clearInterval(parentWatch)
    await server.close()
    process.exit(0)
  }

  const parentWatch = setInterval(() => {
    if (process.ppid !== parentPid) {
      void close()
      return
    }
    try {
      process.kill(parentPid, 0)
    } catch (error) {
      if (error?.code === "ESRCH") void close()
    }
  }, 250)

  process.once("SIGINT", close)
  process.once("SIGTERM", close)
}
