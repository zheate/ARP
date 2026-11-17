import assert from "node:assert/strict"
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises"
import { createServer } from "node:http"
import { tmpdir } from "node:os"
import path from "node:path"
import test from "node:test"
import { runTauriDev } from "./tauri-dev.mjs"

const listen = (server, port = 0) => new Promise((resolve, reject) => {
  server.once("error", reject)
  server.listen(port, "127.0.0.1", resolve)
})
const close = (server) => new Promise((resolve) => server.close(resolve))

async function withFixture(run) {
  const root = await mkdtemp(path.join(tmpdir(), "arp-tauri-dev-"))
  const blocker = createServer((_request, response) => response.end("unrelated server"))
  try {
    await listen(blocker)
    const port = blocker.address().port
    await writeFile(path.join(root, "index.html"), "<title>launch fixture</title>")
    // Include a separate HMR port to check that fallback uses the listening
    // HTTP socket for both the page and WebSocket, including remote-host mode.
    await writeFile(path.join(root, "vite.config.mjs"), `export default {
      server: { host: '127.0.0.1', port: ${port}, strictPort: true,
        hmr: { host: '127.0.0.1', port: ${port} } }
    }`)
    await run({ root, blocker, port })
  } finally {
    await close(blocker)
    assert.equal(path.dirname(root), path.resolve(tmpdir()))
    assert.ok(path.basename(root).startsWith("arp-tauri-dev-"))
    await rm(root, { recursive: true, force: true })
  }
}

function configuration(args) {
  assert.equal(args[0], "dev")
  const config = JSON.parse(args[args.lastIndexOf("--config") + 1])
  assert.equal(config.build.beforeDevCommand, null)
  return config
}

async function assertReleased(url) {
  const server = createServer()
  try {
    await listen(server, Number(new URL(url).port))
  } finally {
    await close(server)
  }
}

test("occupied port: Tauri receives the actual Vite URL; existing server is preserved", async () => {
  await withFixture(async ({ root, port }) => {
    let devUrl
    await runTauriDev({ cwd: root, args: ["--no-watch"], runCli: async (args) => {
      assert.ok(args.includes("--no-watch"))
      devUrl = configuration(args).build.devUrl
      assert.notEqual(Number(new URL(devUrl).port), port)
      assert.match(await (await fetch(devUrl)).text(), /launch fixture/)
      const client = await (await fetch(new URL("/@vite/client", devUrl))).text()
      assert.match(client, /const hmrPort = null/)
      assert.equal(await (await fetch(`http://127.0.0.1:${port}`)).text(), "unrelated server")
    } })
    await assertReleased(devUrl)
  })
})

test("free port: Vite keeps the configured port", async () => {
  await withFixture(async ({ root, blocker, port }) => {
    await close(blocker)
    await runTauriDev({ cwd: root, runCli: async (args) => {
      assert.equal(Number(new URL(configuration(args).build.devUrl).port), port)
    } })
  })
})

test("demo launch keeps its query parameters on the selected port", async () => {
  await withFixture(async ({ root }) => {
    await runTauriDev({ cwd: root, args: ["--demo-data"], runCli: async (args) => {
      assert.ok(!args.includes("--demo-data"))
      const url = new URL(configuration(args).build.devUrl)
      assert.equal(url.search, "?demo=1&run=1&page=data&compare=1")
      assert.match(await (await fetch(url)).text(), /launch fixture/)
    } })
  })
})

test("CLI failure releases Vite's socket and preserves the original error", async () => {
  await withFixture(async ({ root }) => {
    let devUrl
    const failure = new Error("CLI startup failed")
    await assert.rejects(runTauriDev({ cwd: root, runCli: async (args) => {
      devUrl = configuration(args).build.devUrl
      throw failure
    } }), (error) => error === failure)
    await assertReleased(devUrl)
  })
})

test("runner and application arguments remain after the config override", async () => {
  await withFixture(async ({ root }) => {
    await runTauriDev({ cwd: root, args: ["--no-watch", "--", "--release", "--", "--help"], runCli: async (args) => {
      configuration(args)
      assert.deepEqual(args.slice(args.indexOf("--")), ["--", "--release", "--", "--help"])
      assert.ok(args.indexOf("--config") < args.indexOf("--"))
    } })
  })
})

test("concurrent launches each own their Vite socket", async () => {
  await withFixture(async ({ root }) => {
    let release
    const ready = new Promise((resolve) => { release = resolve })
    const urls = []
    const runCli = async (args) => {
      urls.push(configuration(args).build.devUrl)
      if (urls.length === 2) release()
      await ready
      assert.notEqual(urls[0], urls[1])
      assert.match(await (await fetch(urls[0])).text(), /launch fixture/)
      assert.match(await (await fetch(urls[1])).text(), /launch fixture/)
    }
    await Promise.all([runTauriDev({ cwd: root, runCli }), runTauriDev({ cwd: root, runCli })])
    await Promise.all(urls.map(assertReleased))
  })
})

test("both npm product entry points use the managed launcher", async () => {
  const pkg = JSON.parse(await readFile(new URL("../package.json", import.meta.url), "utf8"))
  assert.equal(pkg.scripts.start, "node scripts/tauri-dev.mjs")
  assert.equal(pkg.scripts["demo:data"], "node scripts/tauri-dev.mjs --demo-data")
})
