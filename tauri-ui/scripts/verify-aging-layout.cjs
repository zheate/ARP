// playwright-cli run-code --filename scripts/verify-aging-layout.cjs
// Open the local /?demo=1&page=aging in an isolated browser context first.
async (page) => {
  const check = (ok, message) => { if (!ok) throw Error(message) }
  const url = new URL(page.url())
  check(["localhost", "127.0.0.1"].includes(url.hostname) && url.searchParams.get("demo") === "1"
    && url.searchParams.get("page") === "aging", "Open the local aging demo first")
  await page.getByText(/虚拟数据演示/).waitFor()
  const dialog = page.getByRole("dialog", { name: "工位设置" })
  const show = () => page.getByRole("button", { name: "工位设置", exact: true }).click()
  const cards = page.locator(".aging-card:not([hidden])")
  const boxes = dialog.getByRole("checkbox")
  const key = "power-test.aging.visible-stations.v1"
  const initial = await page.evaluate(k => localStorage.getItem(k), key)
  const viewport = page.viewportSize()
  const results = []
  try {
    // Count real markers on each redraw. The tooltip uses a separate canvas.
    await page.evaluate(() => {
      const context = CanvasRenderingContext2D.prototype
      const { clearRect, arc } = context
      context.clearRect = function (...args) {
        if (this.canvas.matches?.(".aging-plot canvas[role=img]")) this.canvas.recordedMarkers = 0
        return clearRect.apply(this, args)
      }
      context.arc = function (...args) {
        if (this.canvas.recordedMarkers != null) this.canvas.recordedMarkers++
        return arc.apply(this, args)
      }
    })
    for (const count of [4, 3, 2, 4]) {
      await show()
      for (const i of [0, 1]) {
        check(await boxes.nth(i).isChecked() && await boxes.nth(i).isDisabled(), "Running station is not locked")
      }
      // Keep station 04 as the idle card in the three-column view.
      await boxes.nth(2).setChecked(count === 4)
      await boxes.nth(3).setChecked(count >= 3)
      const ids = await dialog.locator(".aging-preview-grid strong").allTextContents()
      check(ids.join() === ({ 2: "01,02", 3: "01,02,04", 4: "01,02,03,04" })[count], "Wrong preview order")
      await dialog.getByRole("button", { name: "应用布局" }).click()
      check((await cards.locator("h2 .aging-number").allTextContents()).join() === ids.join(), "Preview differs from grid")
      for (const [width, height] of [[1180, 720], [1672, 941]]) {
        await page.setViewportSize({ width, height })
        await page.waitForFunction(() => document.querySelector(".aging-card:not([hidden]) .aging-plot canvas[role=img]")?.recordedMarkers > 0)
        const layout = await cards.evaluateAll(nodes => {
          const rect = node => node.getBoundingClientRect()
          const panels = nodes.map(rect)
          const first = nodes[0]
          const plot = rect(first.querySelector(".aging-plot"))
          const metrics = rect(first.querySelector(".aging-metrics"))
          return {
            columns: panels.filter(r => r.y === panels[0].y).length,
            equal: panels.every(r => Math.abs(r.width - panels[0].width) < 1 && Math.abs(r.height - panels[0].height) < 1),
            fits: panels.every(r => r.right <= innerWidth && r.bottom <= innerHeight),
            beside: plot.left >= metrics.right && plot.top < metrics.bottom,
            points: first.querySelector(".aging-plot canvas[role=img]").recordedMarkers,
          }
        })
        check(layout.columns === (count === 4 ? 2 : count) && layout.equal && layout.fits, "Station grid does not fit")
        check(layout.beside === (count === 4), "Unexpected trend placement")
        // The running demo has 18,720 s of a 300 s schedule.
        check(layout.points === 62, "Layout change lost scheduled readings")
        results.push({ count, width, ...layout })
      }
    }
    await show()
    await boxes.nth(3).uncheck()
    await page.keyboard.press("Escape")
    check(!await dialog.isVisible() && await cards.count() === 4, "Escape applied a pending change")

    // The idle lane's settings and card must edit the same draft, even for sub-minute intervals.
    const idle = page.getByRole("article", { name: "工位 04" })
    const settings = page.getByRole("dialog", { name: "工位 04 · 设备设置" })
    const edit = () => idle.getByRole("button", { name: "设备设置", exact: true }).click()
    const draft = [
      ["工位 04 产品 SN", "QA-04"], ["老化电流 (A)", "6.25"],
      ["老化时长 (h)", "1.5"], ["记录间隔 (min)", "0.5"],
    ]
    await edit()
    for (const [label, text] of draft) {
      const input = settings.getByLabel(label, { exact: true })
      check(await input.isEditable(), label + " is read-only in station settings")
      await input.click()
      await input.press("ControlOrMeta+a")
      await input.pressSequentially(text)
    }
    await settings.getByRole("button", { name: "关闭", exact: true }).click()
    for (const [label, text] of draft) {
      check(await idle.getByLabel(label, { exact: true }).inputValue() === text, label + " lost its edit")
    }
    check(await idle.locator(".aging-plan strong").textContent() === "180", "Record count did not track edits")
    await idle.getByLabel("老化时长 (h)", { exact: true }).fill("2")
    await edit()
    check(await settings.getByLabel("老化时长 (h)", { exact: true }).inputValue() === "2", "Card edit missing in dialog")
    const pickUnit = async (scope, field, unit) => {
      const trigger = scope.getByRole("combobox", { name: field + "单位", exact: true })
      const before = await trigger.boundingBox()
      await trigger.click()
      await scope.getByRole("option", { name: unit, exact: true }).click()
      check(await trigger.innerText() === unit, "Unit was not selected")
      check(JSON.stringify(before) === JSON.stringify(await trigger.boundingBox()), "Unit selection moved the control")
    }
    await pickUnit(settings, "老化时长", "分钟")
    check(await settings.getByLabel("老化时长 (min)", { exact: true }).inputValue() === "120", "Duration conversion failed")
    await pickUnit(settings, "记录间隔", "天")
    await settings.getByRole("combobox", { name: "记录间隔单位" }).click()
    await page.keyboard.press("Escape")
    check(await settings.isVisible() && !await settings.getByRole("listbox").count(), "Escape closed the settings dialog")
    await page.keyboard.press("Escape")
    check(await idle.locator(".aging-plan strong").textContent() === "240", "Unit change altered the schedule")
    await pickUnit(idle, "记录间隔", "分钟")
    check(await idle.getByLabel("记录间隔 (min)", { exact: true }).inputValue() === "0.5", "Interval drifted")
    check(await idle.getByLabel("老化时长 (min)", { exact: true }).inputValue() === "120", "Units were coupled")
    await pickUnit(idle, "老化时长", "天")
    await idle.getByLabel("老化时长 (d)", { exact: true }).fill("1.5")
    check(await idle.locator(".aging-plan strong").textContent() === "4320", "Duration was not interpreted in days")
    await idle.getByRole("button", { name: "启动检查", exact: true }).click()
    const summary = page.getByRole("dialog").locator(".aging-summary")
    check(await summary.getByText("1.5 天", { exact: true }).isVisible(), "Start check has stale duration units")
    check(await summary.getByText("0.5 分钟", { exact: true }).isVisible(), "Start check has stale interval units")
    await page.keyboard.press("Escape")
    return results
  } finally {
    await page.evaluate(([k, v]) => v === null ? localStorage.removeItem(k) : localStorage.setItem(k, v), [key, initial])
    if (viewport) await page.setViewportSize(viewport)
    await page.reload()
  }
}
