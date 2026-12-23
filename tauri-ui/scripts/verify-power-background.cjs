// Isolated production dialogs: never sends real device commands.
async (page) => {
  const report = [];
  const base = 'http://127.0.0.1:1420/scripts/fixtures/power-background.html';
  const same = (a, b) => a && b && ['x','y','width','height'].every(k => Math.abs(a[k] - b[k]) < 0.5);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  for (const width of [1440, 1180, 760]) {
    const height = width === 760 ? 600 : width === 1180 ? 720 : 900;
    await page.setViewportSize({width, height});
    await page.goto(base);
    await page.evaluate(() => document.fonts.ready);
    const cards = await page.getByTestId('cards').boundingBox();
    for (const name of ['电源设置', '功率计设置', '光谱仪设置']) {
      await page.getByRole('button', {name, exact: true}).click();
      const dialog = page.getByRole('dialog');
      if (!same(cards, await page.getByTestId('cards').boundingBox())) throw Error('Cards moved on open');
      const bounds = await dialog.boundingBox();
      const body = dialog.locator('.device-settings-dialog__body');
      if (width >= 1180 && (bounds.width > width * 0.8 || bounds.height > height * 0.85)) {
        throw Error(`${name} leaves too little space around the dialog at ${width}×${height}`);
      }
      if (await body.evaluate(el => el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight)) {
        throw Error(`${name} requires scrolling before expanding any settings at ${width}×${height}`);
      }
      if (name === '电源设置') {
        const tops = await body.locator('.power-settings-section').evaluateAll(sections =>
          sections.map(section => section.querySelector('[role="combobox"]').getBoundingClientRect().top));
        if (tops.length !== 2 || Math.abs(tops[0] - tops[1]) > 1) throw Error('Power and script selectors are not aligned');
      }
      let count = 0;
      for (const select of await dialog.getByRole('combobox').all()) {
        if (!await select.isEnabled()) continue;
        await select.scrollIntoViewIfNeeded();
        const before = await dialog.boundingBox();
        await select.click();
        await dialog.getByRole('listbox').waitFor();
        if (!same(before, await dialog.boundingBox())) throw Error('Dropdown changed dialog size');
        await page.keyboard.press('Escape');
        if (await dialog.getByRole('listbox').count() || await dialog.count() !== 1) throw Error('Dropdown Escape failure');
        await select.click();
        const selected = dialog.getByRole('option', {selected: true});
        await (await selected.count() ? selected.first() : dialog.getByRole('option').first()).click();
        if (await dialog.getByRole('listbox').count() || await dialog.count() !== 1) throw Error('Option close failure');
        count++;
      }
      if (!count) throw Error('No selectors checked');
      if (name === '光谱仪设置') {
        const button = name => dialog.getByRole('button', {name, exact:true});
        const spec = dialog.getByRole('textbox', {name:'中心波长规格 (nm)'});
        const center = dialog.getByRole('textbox', {name:'PIB 中心波长 (nm)'});
        const half = dialog.getByRole('textbox', {name:'PIB 半带宽 (nm)'});
        const selector = dialog.getByRole('combobox');
        if (await half.count() !== 1) throw Error('PIB bandwidth is missing or duplicated');
        await selector.click();
        await dialog.getByRole('option').last().click();
        await spec.fill('974');
        await half.fill('0');
        await button('保存设置').click();
        await dialog.getByRole('alert').filter({hasText:'PIB 半带宽必须大于 0'}).waitFor();
        await half.fill('3');
        await button('保存设置').click();
        await dialog.waitFor({state:'hidden'});
        await page.getByRole('button', {name, exact:true}).click();
        if (await spec.inputValue() !== '974' || await center.inputValue() !== '976' || await half.inputValue() !== '3') throw Error('Spectrum settings did not persist independently');
        await button('开始采集').click();
        await dialog.locator('[data-chart-band]').waitFor();
        if (await spec.isDisabled() || !await half.isDisabled() || !await center.isDisabled()) throw Error('Wrong acquisition locks');
        await button('停止采集').click();
        if (await half.isDisabled() || await dialog.locator('[data-chart-band]').count()) throw Error('Stopped spectrum still displayed as live');
      }
      if (name === '功率计设置') {
        const button = name => dialog.getByRole('button', { name, exact: true });
        const manage = button('管理方案');
        const menuAction = name => dialog.getByRole('menuitem', { name, exact: true });
        const originalBox = await dialog.boundingBox();
        await manage.click();
        await menuAction('编辑方案').waitFor();
        if (!same(originalBox, await dialog.boundingBox())) throw Error('Management menu moved dialog');
        await page.keyboard.press('Escape');
        await manage.waitFor();
        await manage.click();
        await menuAction('新建方案').click();
        if (await button('保存设置').isVisible()) throw Error('Two save targets in profile editor');
        await button('保存方案').click();
        await dialog.getByText('请填写方案名称', { exact: true }).waitFor();
        await button('取消').click();
        await manage.click();
        await menuAction('删除方案').click();
        await button('确认删除').waitFor();
        if (!await button('取消删除').evaluate(el => el === document.activeElement)) throw Error('Delete confirmation must default to cancel');
        await page.keyboard.press('Escape');
        await manage.waitFor();
        if (!same(originalBox, await dialog.boundingBox())) throw Error('Cancel did not restore settings');
        for (const label of ['自动功率判稳策略', '测试容差预设', '复核本底 (20 s)', '设备响应 · 一次确认', '维护选项（通常无需修改）']) {
          if (await dialog.getByText(label, {exact: true}).count()) throw Error('Removed setting remains: ' + label);
        }
        const footer = dialog.locator('.device-settings-dialog__footer');
        const before = await footer.evaluate(el => ({text:el.textContent,box:el.getBoundingClientRect().toJSON()}));
        await dialog.getByRole('button', {name:'识别',exact:true}).click();
        const during = await footer.evaluate(el => ({text:el.textContent,box:el.getBoundingClientRect().toJSON()}));
        if (JSON.stringify(before) !== JSON.stringify(during)) throw Error('Detection changed footer');
        await page.waitForTimeout(700);
        await dialog.getByRole('button', {name:'开始采集',exact:true}).click();
        await dialog.getByRole('img', {name:'近期功率曲线'}).waitFor();
        if (!same(originalBox, await dialog.boundingBox())) throw Error('Live power moved dialog');
        const trace = dialog.locator('.meter-monitor__plot path');
        const smooth = await trace.getAttribute('d');
        const raw = dialog.locator('.meter-monitor__reading .numeric-readout');
        const value = await raw.getAttribute('aria-label');
        const toggle = dialog.getByRole('switch', {name:'功率曲线平滑'});
        await toggle.click();
        if (smooth === await trace.getAttribute('d') || value !== await raw.getAttribute('aria-label')) throw Error('Smoothing must change only the trace');
        await toggle.click();
        await manage.click();
        if (!await menuAction('查看历史').isEnabled() || await menuAction('删除方案').count()) throw Error('Wrong profile lock during acquisition');
        await page.keyboard.press('Escape');
        if (await button('学习跳动量 (20 s)').isVisible()) throw Error('Noise controls should start collapsed');
        await button('噪声学习').click();
        if (!await button('学习跳动量 (20 s)').isDisabled()) throw Error('Learning enabled before confirmation');
        await dialog.getByLabel('已确认 0 A、无激光输出', {exact:true}).check();
        await dialog.getByRole('button', {name:'学习跳动量 (20 s)',exact:true}).click();
        await dialog.getByRole('button', {name:'取消学习',exact:true}).waitFor();
        await dialog.getByRole('button', {name:'取消学习',exact:true}).click();
        await dialog.getByRole('region', {name:'功率计跳动噪声'}).scrollIntoViewIfNeeded();
        await page.screenshot({path:`output/playwright/noise-sn-20s-20261023/dialog-${width}.png`});
      }
      const box = await dialog.boundingBox();
      if (!box || box.x < 0 || box.x + box.width > width + 0.5) throw Error('Clipped dialog');
      if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)) throw Error('Horizontal overflow');
      await page.keyboard.press('Escape');
      if (await dialog.count()) throw Error('Dialog Escape failure');
      if (!same(cards, await page.getByTestId('cards').boundingBox())) throw Error('Cards moved after close');
      report.push({width,name,selectors:count,aligned:true});
    }
    await page.goto(base + '?learned=1');
    await page.getByRole('button',{name:'功率计设置',exact:true}).click();
    const saved = page.getByRole('dialog');
    await saved.getByRole('button',{name:'噪声学习',exact:true}).click();
    await saved.getByRole('button',{name:'重新学习 (20 s)',exact:true}).waitFor();
    if (!(await saved.getByRole('region',{name:'功率计跳动噪声'}).innerText()).includes('已记住跳动量')) throw Error('Saved SN jump missing');
    await saved.getByRole('region',{name:'功率计跳动噪声'}).scrollIntoViewIfNeeded();
    await page.screenshot({path:`output/playwright/noise-sn-20s-20261023/saved-${width}.png`});
  }
  return report;
}
