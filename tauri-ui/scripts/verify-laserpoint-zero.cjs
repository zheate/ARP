// Run with playwright-cli run-code --filename; inert fixture, no hardware access.
async (page) => {
  const base = 'http://127.0.0.1:1426/scripts/fixtures/power-background.html?laserpoint=1';
  const out = 'output/playwright/laserpoint-relative-zero-20261102';
  const report = [];
  const same = (a,b) => a && b && ['x','y','width','height'].every(k => Math.abs(a[k]-b[k]) < 0.5);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.addInitScript(() => {
    document.documentElement.dataset.theme = 'dark';
    document.documentElement.classList.add('dark');
  });
  for (const width of [1440, 1180, 760]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(base);
    await page.evaluate(() => document.fonts.ready);
    const cards = await page.getByTestId('cards').boundingBox();
    for (const name of ['电源设置', '功率计设置', '光谱仪设置']) {
      await page.getByRole('button', { name, exact: true }).click();
      const dialog = page.getByRole('dialog');
      if (!same(cards, await page.getByTestId('cards').boundingBox())) throw Error('Cards moved on open');
      let selectors = 0;
      for (const select of await dialog.getByRole('combobox').all()) {
        if (!await select.isEnabled()) continue;
        await select.scrollIntoViewIfNeeded();
        const before = await dialog.boundingBox();
        await select.click();
        await dialog.getByRole('listbox').waitFor();
        if (!same(before, await dialog.boundingBox())) throw Error('Dropdown resized dialog');
        await page.keyboard.press('Escape');
        if (await dialog.getByRole('listbox').count() || await dialog.count() !== 1) throw Error('Dropdown Escape failed');
        await select.click();
        const selected = dialog.getByRole('option', { selected: true });
        await (await selected.count() ? selected.first() : dialog.getByRole('option').last()).click();
        if (await dialog.getByRole('listbox').count() || await dialog.count() !== 1) throw Error('Selection closed dialog');
        selectors++;
      }
      if (!selectors) throw Error('No selectors checked');
      if (name === '功率计设置') {
        const footer = dialog.locator('.device-settings-dialog__footer');
        const before = await footer.evaluate(el => ({ text: el.textContent, box: el.getBoundingClientRect().toJSON() }));
        await dialog.getByRole('button', { name: '识别', exact: true }).click();
        const during = await footer.evaluate(el => ({ text: el.textContent, box: el.getBoundingClientRect().toJSON() }));
        if (JSON.stringify(before) !== JSON.stringify(during)) throw Error('Detection changed footer');
        await page.waitForTimeout(700);
        await dialog.getByRole('button', { name: '相对调零', exact: true }).click();
        await dialog.getByText('软件相对调零：已启用 · 基线 0.25 W · 重启清除', { exact: true }).waitFor();
        await page.screenshot({ path: `${out}/dialog-${width}.png` });
        await dialog.getByRole('button', { name: '取消调零', exact: true }).click();
        await dialog.getByText('软件相对调零：未启用', { exact: true }).waitFor();
      }
      const box = await dialog.boundingBox();
      if (!box || box.x < 0 || box.x+box.width > width+0.5) throw Error('Clipped dialog');
      await page.keyboard.press('Escape');
      if (await dialog.count()) throw Error('Dialog Escape failed');
      if (!same(cards, await page.getByTestId('cards').boundingBox())) throw Error('Cards moved after close');
      report.push({ width, name, selectors, passed: true });
    }
    await page.goto(base + '&manual=1');
    const manualCards = await page.locator('.manual-device-card').evaluateAll(cards => cards.map(card => {
      const r = card.getBoundingClientRect(); return { x:r.x, y:r.y, width:r.width, height:r.height };
    }));
    for (const card of manualCards) {
      if (card.x < 0 || card.x + card.width > width + 0.5) throw Error('Clipped manual card');
      for (const other of manualCards.filter(other => Math.abs(other.y-card.y)<0.5)) {
        if (Math.abs(other.height-card.height)>0.5 || Math.abs(other.width-card.width)>0.5) throw Error('Unequal manual cards');
      }
    }
    await page.getByRole('button', { name: '相对调零', exact: true }).click();
    await page.getByText('软件相对调零：已启用 · 基线 0.25 W · 重启清除', { exact: true }).waitFor();
    await page.screenshot({ path: `${out}/manual-${width}.png`, fullPage: true });
    await page.getByRole('button', { name: '取消调零', exact: true }).click();
    await page.getByText('软件相对调零：未启用', { exact: true }).waitFor();
    if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)) throw Error('Manual page horizontal overflow');
    report.push({ width, name: '手动配置', zeroAndCancel: true, manualCards });
  }
  return report;
}
