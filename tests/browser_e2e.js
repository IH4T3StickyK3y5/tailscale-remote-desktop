const { chromium } = require('__PLAYWRIGHT__');
const fs = require('fs');
const fx = JSON.parse(fs.readFileSync('fixture.json'));
const html = fs.readFileSync('client.html', 'utf8');
const check = (c, m) => { if (!c) { console.log('FAIL:', m); process.exitCode = 1; } else console.log('ok  ', m); };
(async () => {
  const browser = await chromium.launch({ executablePath: '__CHROME__', args: ['--no-sandbox'] });
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 }, deviceScaleFactor: 1 });
  const errors = []; page.on('pageerror', (e) => errors.push(String(e)));
  await page.route('http://localhost:8099/', (r) => r.fulfill({ contentType: 'text/html', body: html }));
  const inbox = []; let server;
  await page.routeWebSocket('ws://localhost:8099/ws', (ws) => {
    server = ws;
    ws.onMessage((m) => inbox.push(JSON.parse(m)));
    ws.send(JSON.stringify({ t: 'info', monitors: [{ left: 0, top: 0, width: 1280, height: 720 }], monitor: 1, mode: 'auto', scale: 1, quality: 70, host: 'gaming-pc' }));
    ws.send(JSON.stringify({ t: 'mon', monitor: 1, left: 0, top: 0, width: 1280, height: 720 }));
  });
  await page.goto('http://localhost:8099/');
  const waitFor = async (pred, ms = 5000) => { const t = Date.now(); while (Date.now() - t < ms) { if (pred()) return true; await page.waitForTimeout(50); } return false; };
  check(await waitFor(() => inbox.some((m) => m.t === 'caps')), 'client sends caps on connect');
  const caps = inbox.find((m) => m.t === 'caps');
  check(caps.h264 === true, `Chrome on localhost reports H.264 decode support (h264=${caps.h264})`);

  // ---- H.264 path ----
  server.send(JSON.stringify({ t: 'vcfg', codec: fx.codec, desc: fx.desc, w: fx.w, h: fx.h, enc: 'h264_nvenc' }));
  server.send(JSON.stringify({ t: 'video', on: true, enc: 'h264_nvenc', pref: 'auto', why: null }));
  const ack0 = inbox.filter((m) => m.t === 'ack').length;
  for (const [key, b64] of fx.frames) server.send(Buffer.concat([Buffer.from([key]), Buffer.from(b64, 'base64')]));
  check(await waitFor(() => inbox.filter((m) => m.t === 'ack').length - ack0 >= 30), `all 30 H.264 frames decoded + acked (${inbox.filter((m) => m.t === 'ack').length - ack0})`);
  const st = await page.evaluate(() => {
    const c = document.getElementById('cv'); const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
    let lit = 0; for (let i = 0; i < d.length; i += 4 * 97) if (d[i] + d[i + 1] + d[i + 2] > 60) lit++;
    return { w: c.width, h: c.height, cssW: c.style.width, lit, stat: document.getElementById('stat').textContent, scaleDisabled: document.getElementById('scale').disabled };
  });
  check(st.w === 1280 && st.h === 720, `canvas sized from video (${st.w}x${st.h})`);
  check(st.lit > 500, `decoded pixels are drawn (non-black samples: ${st.lit})`);
  check(st.cssW === '1280px', `#12 full-res frame not upscaled past 1:1 in a 1600px window (css ${st.cssW})`);
  check(st.scaleDisabled, 'Scale selector disabled while H.264 is on');
  await page.waitForTimeout(1100);
  check((await page.textContent('#stat')).includes('H.264 nvenc'), 'status shows H.264 nvenc: ' + (await page.textContent('#stat')));

  // delta before any keyframe after reconfigure is skipped (needKey) but still acked
  server.send(JSON.stringify({ t: 'vcfg', codec: fx.codec, desc: fx.desc, w: fx.w, h: fx.h, enc: 'h264_nvenc' }));
  const a1 = inbox.filter((m) => m.t === 'ack').length;
  server.send(Buffer.concat([Buffer.from([0]), Buffer.from(fx.frames[5][1], 'base64')]));
  check(await waitFor(() => inbox.filter((m) => m.t === 'ack').length > a1), 'delta frame before keyframe is skipped and acked');
  check(!inbox.some((m) => m.t === 'vfail_client'), 'no decoder error so far');

  // corrupt keyframe -> decoder error -> client reports vfail_client
  server.send(Buffer.concat([Buffer.from([1]), Buffer.from([0, 0, 0, 5, 0x65, 1, 2, 3, 4])]));
  server.send(Buffer.concat([Buffer.from([0]), Buffer.from([0, 0, 0, 3, 0x41, 9, 9])]));
  check(await waitFor(() => inbox.some((m) => m.t === 'vfail_client'), 4000), 'broken stream -> client reports vfail_client (host then falls back to JPEG)');
  server.send(JSON.stringify({ t: 'vfail', why: 'test' }));
  server.send(JSON.stringify({ t: 'video', on: false, enc: null, pref: 'auto', why: 'test' }));

  // ---- JPEG path ----
  const a2 = inbox.filter((m) => m.t === 'ack').length;
  server.send(Buffer.from(fx.jpeg, 'base64'));
  check(await waitFor(() => inbox.filter((m) => m.t === 'ack').length > a2), 'JPEG frame decoded + acked after fallback');
  const j = await page.evaluate(() => { const c = document.getElementById('cv'); const p = c.getContext('2d').getImageData(10, 10, 1, 1).data; return { w: c.width, r: p[0], g: p[1], css: c.style.width, sd: document.getElementById('scale').disabled }; });
  check(j.w === 640 && j.r > 150 && j.g < 80, `JPEG drawn (640 wide, red pixel ${j.r},${j.g})`);
  check(j.css !== '640px', `scaled-down JPEG frame may be enlarged to fit (css ${j.css})`);
  check(!j.sd, 'Scale selector re-enabled in JPEG mode');

  // ---- #11 Keys menu ----
  inbox.length = 0;
  await page.selectOption('#keys', 'desktop');
  await page.waitForTimeout(200);
  const seq = inbox.filter((m) => m.t === 'kd' || m.t === 'ku').map((m) => m.t + ':' + m.c).join(' ');
  check(seq === 'kd:MetaLeft kd:KeyD ku:KeyD ku:MetaLeft', 'Win+D combo: ' + seq);
  inbox.length = 0; await page.selectOption('#keys', 'lock'); await page.waitForTimeout(150);
  check(inbox.some((m) => m.t === 'action' && m.a === 'lock'), 'Lock PC -> host action (not injected Win+L)');
  inbox.length = 0; await page.selectOption('#keys', 'taskmgr'); await page.waitForTimeout(150);
  check(inbox.some((m) => m.t === 'action' && m.a === 'taskmgr'), 'Task Manager -> host action');
  check((await page.inputValue('#keys')) === '', 'Keys menu resets to its label');
  await page.click('#ctl'); inbox.length = 0; await page.selectOption('#keys', 'alttab'); await page.waitForTimeout(150);
  check(!inbox.some((m) => m.t === 'kd'), 'View-only mode: shortcuts are not sent');
  await page.click('#ctl');

  // ---- #12 1:1 + DPR ----
  server.send(Buffer.concat([Buffer.from([0])])); // ignored junk
  await page.click('#one');
  const one = await page.evaluate(() => ({ css: document.getElementById('cv').style.width, on: document.getElementById('one').classList.contains('on') }));
  check(one.on && one.css === '640px', `1:1 mode shows exact pixels (css ${one.css})`);
  // video select sends set
  inbox.length = 0; await page.selectOption('#vsel', 'jpeg'); await page.waitForTimeout(100);
  check(inbox.some((m) => m.t === 'set' && m.video === 'jpeg'), 'Video selector -> set video=jpeg');

  // HiDPI laptop (125%): a full-res 1280 frame should be shown at 1024 CSS px = 1280 device px
  const p2 = await browser.newPage({ viewport: { width: 1500, height: 900 }, deviceScaleFactor: 1.25 });
  await p2.route('http://localhost:8099/', (r) => r.fulfill({ contentType: 'text/html', body: html }));
  let s2; await p2.routeWebSocket('ws://localhost:8099/ws', (ws) => { s2 = ws; ws.onMessage(() => {});
    ws.send(JSON.stringify({ t: 'mon', monitor: 1, left: 0, top: 0, width: 1280, height: 720 }));
    ws.send(JSON.stringify({ t: 'vcfg', codec: fx.codec, desc: fx.desc, w: fx.w, h: fx.h, enc: 'x' }));
    for (const [key, b64] of fx.frames.slice(0, 3)) ws.send(Buffer.concat([Buffer.from([key]), Buffer.from(b64, 'base64')])); });
  await p2.goto('http://localhost:8099/'); await p2.waitForTimeout(1500);
  const hd = await p2.evaluate(() => document.getElementById('cv').style.width);
  check(hd === '1024px', `#12 125% scaling: 1280px frame shown at ${hd} CSS (= 1280 device px, crisp)`);

  check(errors.length === 0, 'no page errors ' + JSON.stringify(errors));
  await browser.close();
  console.log(process.exitCode ? 'E2E FAILED' : 'E2E PASSED');
})();
