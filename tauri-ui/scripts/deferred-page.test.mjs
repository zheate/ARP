import assert from "node:assert/strict"
import { createRequire } from "node:module"
import { fileURLToPath } from "node:url"
import test from "node:test"
import { createElement as h } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { build } from "esbuild"

const root = fileURLToPath(new URL("..", import.meta.url))
const result = await build({
  entryPoints: [root + "/src/components/deferred-page.tsx"],
  tsconfig: root + "/tsconfig.json",
  bundle: true, write: false, platform: "node", format: "cjs",
  define: { "import.meta.env.PROD": "false" },
  external: ["react", "react-dom", "react-dom/*"],
})
const module = { exports: {} }
new Function("require", "module", "exports", result.outputFiles[0].text)(createRequire(import.meta.url), module, module.exports)
const { deferredPage } = module.exports
const pageInfo = { source: "test.tsx", exportName: "Page" }

test("hover, focus and navigation share one import and mount the latest props without a fallback", async () => {
  let calls = 0
  let resolvePage
  const Page = deferredPage(() => {
    calls++
    return new Promise(resolve => { resolvePage = resolve })
  }, pageInfo, props => h("button", null, props.action))
  const preload = Page.preload()
  assert.equal(Page.preload(), preload)
  const pending = renderToStaticMarkup(h(Page, { action: "全部急停" }))
  assert.match(pending, /role="status"/)
  assert.match(pending, /<button>全部急停<\/button>/)
  resolvePage({ default: ({ station }) => h("main", null, station) })
  await preload
  for (const station of ["工位 01", "工位 04"]) {
    assert.equal(renderToStaticMarkup(h(Page, { station })), `<main>${station}</main>`)
    await Page.preload()
  }
  assert.equal(calls, 1)
})

test("a rejected optional page does not poison another page's preload or hide its pending actions", async () => {
  const broken = deferredPage(() => Promise.reject(new Error("offline")), pageInfo, () => h("button", null, "全部急停"))
  const ready = deferredPage(async () => ({ default: () => h("main", null, "PD") }), pageInfo)
  await assert.rejects(broken.preload(), /offline/)
  await ready.preload()
  assert.match(renderToStaticMarkup(h(broken)), /全部急停/)
  assert.equal(renderToStaticMarkup(h(ready)), "<main>PD</main>")
})
