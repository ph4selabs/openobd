// Browser scroll acceptance check (test-only, not shipped). Usage:
//   node tests/scroll_check.mjs <base-url> <session-id|none> [--quick]
// Needs puppeteer-core and a Chrome/Chromium binary (CHROME_BIN, default /usr/bin/google-chrome).
// Drives REAL input through the DevTools protocol: mouseWheel events, touch drags, keyboard, scrollbar drag.
import { createRequire } from 'node:module';
const require = createRequire(process.env.PUPPETEER_FROM || import.meta.url);
const puppeteer = require('puppeteer-core');

const base = process.argv[2];
const session = process.argv[3] && process.argv[3] !== 'none' ? process.argv[3] : null;
const quick = process.argv.includes('--quick');
const sleep = ms => new Promise(r => setTimeout(r, ms));
const failures = [];
let checks = 0;
const ok = (cond, label) => { checks++; if (!cond) { failures.push(label); console.log('FAIL', label); } };

const browser = await puppeteer.launch({ executablePath: process.env.CHROME_BIN || '/usr/bin/google-chrome',
  headless: 'new', ignoreDefaultArgs: ['--hide-scrollbars'], args: ['--no-sandbox', '--disable-gpu'] });
const TABS = ['live', 'trends', 'faults', 'sessions', 'raw', 'tests', 'references', 'vehicle'];
const SIZES = quick ? [[1366, 768]] : [[1366, 768], [1920, 1080], [1920, 1040], [1280, 688], [1024, 768]];
const TEXT = quick ? ['1'] : ['0.85', '1', '1.35'];

const top = page => page.evaluate(() => document.getElementById('main').scrollTop);
const setTop = (page, v) => page.evaluate(v => { document.getElementById('main').scrollTop = v; }, v);
const geometry = page => page.evaluate(() => {
  const m = document.getElementById('main');
  const r = m.getBoundingClientRect();
  return { sh: m.scrollHeight, ch: m.clientHeight, top: r.top, bottom: r.bottom, left: r.left, right: r.right,
           vh: innerHeight, vw: innerWidth, docOverflow: document.scrollingElement.scrollHeight - document.scrollingElement.clientHeight };
});

async function prepare(page, tab) {
  await page.evaluate(tab => document.querySelector(`[data-tab="${tab}"]`).click(), tab);
  await sleep(900);
  // Make sure the pane has something to scroll even on a short page: append a spacer inside the active view.
  await page.evaluate(() => {
    document.querySelectorAll('.scroll-test-spacer').forEach(e => e.remove());
    const view = [...document.querySelectorAll('.content > section.view')].find(v => !v.hidden) || document.querySelector('.content');
    const s = document.createElement('div');
    s.className = 'scroll-test-spacer'; s.style.cssText = 'height:1600px;flex:none'; s.textContent = '';
    view.append(s);
  });
  await setTop(page, 0);
  await sleep(150);
}

async function wheelAt(page, x, y, dy) {
  await page.mouse.move(x, y);
  await page.mouse.wheel({ deltaY: dy });
  // Chromium animates wheel scrolling; wait until the pane stops moving (max ~3 s) before reading scrollTop.
  let last = -1;
  for (let i = 0; i < 20; i++) {
    await sleep(150);
    const now = await top(page);
    if (now === last && i > 1) break;
    last = now;
  }
}

async function touchDrag(page, x, y0, y1) {
  const c = await page.createCDPSession();
  await c.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y: y0 }] });
  const steps = 12;
  for (let i = 1; i <= steps; i++) {
    await c.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: y0 + (y1 - y0) * i / steps }] });
    await sleep(16);
  }
  await c.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  await sleep(500);
  await c.detach();
}

async function penDrag(page, x, y0, y1) {
  // Real pen pointer events through CDP (pointerType pen).
  await page.mouse.move(x, y0);
  const c = await page.createCDPSession();
  const ev = (type, y, extra = {}) => c.send('Input.dispatchMouseEvent', { type, x, y, button: 'left', buttons: 1, pointerType: 'pen', clickCount: 1, ...extra });
  await c.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y: y0, pointerType: 'pen' });
  await ev('mousePressed', y0);
  for (let i = 1; i <= 12; i++) { await c.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y: y0 + (y1 - y0) * i / 12, button: 'left', buttons: 1, pointerType: 'pen' }); await sleep(16); }
  await c.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y: y1, button: 'left', buttons: 0, pointerType: 'pen', clickCount: 1 });
  await sleep(350);
  await c.detach();
}

for (const [w, h] of SIZES) for (const text of TEXT) {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.evaluateOnNewDocument(t => { try { localStorage.setItem('openobd-theme', 'dark'); localStorage.setItem('openobd-text-scale', t); localStorage.setItem('openobd-text-scale-v', '2'); } catch (e) {} }, text);
  await page.setViewport({ width: w, height: h, deviceScaleFactor: 1, hasTouch: true });
  await page.goto(base, { waitUntil: 'networkidle2' });
  await sleep(1200);
  if (session) {
    await page.evaluate(() => document.querySelector('[data-tab="sessions"]').click()); await sleep(900);
    await page.evaluate(id => { const b = [...document.querySelectorAll('#session-list .table-action')].find(b => b.textContent.includes(`#${id} `)); b?.click(); }, session);
    await sleep(1800);
  }
  const tag = `${w}x${h} text×${text}`;
  for (const tab of TABS) {
    const label = `${tag} ${tab}`;
    await prepare(page, tab);
    const g = await geometry(page);
    ok(g.ch > 150, `${label}: main pane has height (${g.ch})`);
    ok(g.bottom <= g.vh + 1, `${label}: main pane fits the window (bottom ${g.bottom} vs ${g.vh})`);
    ok(g.sh > g.ch + 100, `${label}: content overflows so it can scroll (${g.sh} vs ${g.ch})`);
    ok(g.docOverflow <= 1, `${label}: no page-level overflow hiding content (${g.docOverflow})`);
    const cx = Math.round((g.left + g.right) / 2), cy = Math.round((g.top + g.bottom) / 2);

    // 1) wheel / touchpad two-finger / TrackPoint middle-button (all arrive as wheel) over the content
    await wheelAt(page, cx, cy, 300);
    ok(await top(page) > 100, `${label}: wheel over content scrolls (${await top(page)})`);
    await wheelAt(page, cx, cy, -300);
    ok(await top(page) < 5, `${label}: wheel back up returns to top`);
    // wheel while pointing at the sidebar and the header strip must still move the main pane
    const side = await page.evaluate(() => { const r = document.querySelector('.sidebar').getBoundingClientRect(); return [r.left + r.width / 2, r.top + 40]; });
    await wheelAt(page, side[0], side[1], 300);
    ok(await top(page) > 100, `${label}: wheel over sidebar scrolls main (${await top(page)})`);
    await setTop(page, 0);
    const bar = await page.evaluate(() => { const r = document.querySelector('.topbar').getBoundingClientRect(); return [r.left + r.width / 2, r.top + 6]; });
    await wheelAt(page, bar[0], bar[1], 300);
    ok(await top(page) > 100, `${label}: wheel over header scrolls main (${await top(page)})`);
    await setTop(page, 0);

    // 2) touchscreen drag
    await touchDrag(page, cx, cy + 150, cy - 150);
    ok(await top(page) > 100, `${label}: touch drag scrolls (${await top(page)})`);
    await setTop(page, 0);

    // 3) pen drag on an empty part of the pane
    // Start on a spot that is not a text field, select, slider or terminal (those keep their own pen behaviour).
    const [px, py] = await page.evaluate((cx, cy) => {
      const skip = 'input, select, textarea, .xterm, [role=slider], dialog';
      for (let dy = 0; dy < 300; dy += 25) for (const dx of [0, -120, 120, -240, 240]) {
        const el = document.elementFromPoint(cx + dx, cy + dy);
        if (el && !el.closest(skip) && document.getElementById('main').contains(el)) return [cx + dx, cy + dy];
      }
      return [cx, cy];
    }, cx, cy);
    await penDrag(page, px, py, py - 200);
    ok(await top(page) > 100, `${label}: pen drag scrolls (${await top(page)})`);
    await setTop(page, 0);

    // 4) keyboard, with focus on the nav button just clicked (the real situation), then on body
    for (const [key, test] of [['ArrowDown', t => t > 20], ['PageDown', t => t > 200], ['Space', t => t > 200], ['End', t => t > 800]]) {
      await setTop(page, 0);
      await page.evaluate(tab => document.querySelector(`[data-tab="${tab}"]`).focus(), tab);
      if (key === 'Space') await page.evaluate(() => document.activeElement.blur());
      await page.keyboard.press(key === 'Space' ? 'Space' : key); await sleep(250);
      const t = await top(page);
      ok(test(t), `${label}: ${key} key scrolls with a nav button focused (${t})`);
    }
    await page.keyboard.press('Home'); await sleep(250);
    ok(await top(page) < 5, `${label}: Home returns to top`);
    await page.keyboard.press('PageDown'); await sleep(200);
    await page.keyboard.press('PageUp'); await sleep(250);
    ok(await top(page) < 5, `${label}: PageDown then PageUp returns to top`);
    // click into the content then arrow keys
    await page.mouse.click(cx, g.top + 8); await sleep(100);
    await page.keyboard.press('ArrowDown'); await sleep(250);
    ok(await top(page) > 20, `${label}: ArrowDown after clicking content scrolls`);
    await setTop(page, 0);

    // 5) scrollbar drag: a visible scrollbar gutter that can be dragged
    const gutter = await page.evaluate(() => { const m = document.getElementById('main'); return m.offsetWidth - m.clientWidth; });
    ok(gutter >= 6, `${label}: scrollbar is visible (${gutter}px gutter)`);
    if (gutter >= 6 && !quick) {
      const x = Math.round(g.right - gutter / 2);
      await page.mouse.move(x, g.top + 30); await page.mouse.down();
      await page.mouse.move(x, g.top + 200, { steps: 8 }); await page.mouse.up(); await sleep(250);
      ok(await top(page) > 100, `${label}: dragging the scrollbar scrolls (${await top(page)})`);
    }
    await page.evaluate(() => document.querySelectorAll('.scroll-test-spacer').forEach(e => e.remove()));
  }

  // Review reader panel: opens beside the main pane; both must scroll independently.
  await page.evaluate(() => document.querySelector('[data-tab="live"]').click());
  await page.evaluate(() => { document.getElementById('toggle-assistant').click(); window.OpenOBD?.assistantView?.('reader');
    window.OpenOBD?.reader?.add('Scroll test', Array.from({ length: 160 }, (_, i) => `Line ${i + 1} of the review text.`).join('\n\n'), 'scroll-test'); });
  await sleep(900);
  const reader = await page.evaluate(() => { const b = document.querySelector('.reader-body'); const r = b.getBoundingClientRect();
    return { sh: b.scrollHeight, ch: b.clientHeight, x: r.left + r.width / 2, y: r.top + r.height / 2, bottom: r.bottom, vh: innerHeight }; });
  ok(reader.sh > reader.ch + 100 && reader.ch > 100, `${tag}: review reader is a scroll area (${reader.sh}/${reader.ch})`);
  ok(reader.bottom <= reader.vh + 1, `${tag}: review reader fits the window`);
  await page.evaluate(() => { document.querySelector('.reader-body').scrollTop = 0; });
  await page.mouse.move(reader.x, reader.y); await page.mouse.wheel({ deltaY: 300 }); await sleep(350);
  ok(await page.evaluate(() => document.querySelector('.reader-body').scrollTop) > 100, `${tag}: wheel scrolls the review reader`);
  await touchDrag(page, reader.x, reader.y + 120, reader.y - 120);
  ok(await page.evaluate(() => document.querySelector('.reader-body').scrollTop) > 250, `${tag}: touch drag scrolls the review reader`);
  await page.evaluate(() => { document.querySelector('.reader-body').scrollTop = 0; });
  await page.click('.reader-body'); await page.keyboard.press('PageDown'); await sleep(250);
  ok(await page.evaluate(() => document.querySelector('.reader-body').scrollTop) > 100, `${tag}: PageDown scrolls the review reader`);
  ok(errors.length === 0, `${tag}: no page errors (${errors.join('; ')})`);
  await page.close();
}
await browser.close();
console.log(`${checks} checks, ${failures.length} failed`);
process.exit(failures.length ? 1 : 0);
