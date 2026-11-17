import { createRequire } from "node:module"
import { readFile } from "node:fs/promises"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { createProductionDevServer } from "./vite-production-dev.mjs"

const require = createRequire(import.meta.url)
const uiRoot = fileURLToPath(new URL("../", import.meta.url))

// Own the listening socket before starting Tauri. A port probe followed by a
// separate Vite process would leave a race between concurrent launches.
export async function runTauriDev({
  cwd = uiRoot,
  args = [],
  runCli = (args) => require("@tauri-apps/cli").run(args, "npm start"),
} = {}) {
  const demoData = args.includes("--demo-data")
  const forwardedArgs = args.filter((arg) => arg !== "--demo-data")
  const server = await createProductionDevServer({
    root: cwd,
    server: { strictPort: false, hmr: true },
  })
  try {
    const address = server.resolvedUrls?.local[0] ?? server.resolvedUrls?.network[0]
    if (!address) throw new Error("Vite did not publish a development URL")
    let devUrl = new URL(address)
    if (demoData) {
      const demoConfig = JSON.parse(await readFile(new URL("../src-tauri/tauri.demo.conf.json", import.meta.url), "utf8"))
      const demoUrl = new URL(demoConfig.build.devUrl)
      devUrl = new URL(`${demoUrl.pathname}${demoUrl.search}${demoUrl.hash}`, address)
    }
    server.printUrls()
    const config = JSON.stringify({
      build: { beforeDevCommand: null, devUrl: devUrl.href },
    })
    // Use the same native CLI API as tauri.js, preserving its console signals
    // and application shutdown behavior without an extra launcher process.
    const separator = forwardedArgs.indexOf("--")
    const optionEnd = separator < 0 ? forwardedArgs.length : separator
    await runCli([
      "dev", ...forwardedArgs.slice(0, optionEnd), "--config", config,
      ...forwardedArgs.slice(optionEnd),
    ])
  } finally {
    await server.close()
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    process.chdir(uiRoot)
    await runTauriDev({ args: process.argv.slice(2) })
  } catch (error) {
    console.error(error)
    process.exitCode = 1
  }
}
