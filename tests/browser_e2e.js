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

  // ---- v1.5: real cursor shape + connection readout ----
  const PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==';
  server.send(JSON.stringify({ t: 'cshape', id: 'c1', hx: 0, hy: 0, png: PNG }));
  await page.waitForTimeout(150);
  check((await page.evaluate(() => document.getElementById('cv').style.cursor)).startsWith('url("data:image/png'), 'the PC\'s pointer shape becomes the local pointer over the screen');
  server.send(JSON.stringify({ t: 'cshape', id: 'none' }));
  await page.waitForTimeout(100);
  check((await page.evaluate(() => document.getElementById('cv').style.cursor)) === 'none', 'a hidden pointer on the PC hides it here');
  server.send(JSON.stringify({ t: 'cshape', id: 'c1', hx: 0, hy: 0 }));
  await page.waitForTimeout(100);
  check((await page.evaluate(() => document.getElementById('cv').style.cursor)).startsWith('url('), 'a shape already sent is reused by id');
  check(await waitFor(() => inbox.some((m) => m.t === 'ping'), 3000), 'client pings for latency');
  const ping = inbox.find((m) => m.t === 'ping');
  server.send(JSON.stringify({ t: 'pong', ts: ping.ts }));
  server.send(JSON.stringify({ t: 'hstats', kbps: 7200, max: 12000, dropped: 3, rtt: 40, path: 'relayed', relay: 'lhr' }));
  await page.waitForTimeout(100);
  const net = await page.evaluate(() => { const e = document.getElementById('net'); return { text: e.textContent, cls: e.className, title: e.title }; });
  check(/\d+ ms/.test(net.text) && net.text.includes('relayed (lhr)') && net.cls === 'warn', 'connection readout: ' + net.text);
  check(net.title.includes('7.2 of 12.0 Mbit/s') && net.title.includes('Frames skipped to catch up: 3'), 'readout tooltip has bitrate + skipped frames');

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
  if (!(await page.isVisible('#one'))) await page.click('[data-dd=ddView]');
  await page.click('#one');
  const one = await page.evaluate(() => ({ css: document.getElementById('cv').style.width, on: document.getElementById('one').classList.contains('on') }));
  check(one.on && one.css === '640px', `1:1 mode shows exact pixels (css ${one.css})`);
  // video select sends set
  if (!(await page.isVisible('#vsel'))) await page.click('[data-dd=ddView]');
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

  // ---- compact toolbar ----
  const p3 = await browser.newPage({ viewport: { width: 1280, height: 720 } });
  await p3.route('http://localhost:8099/', (r) => r.fulfill({ contentType: 'text/html', body: html }));
  await p3.routeWebSocket('ws://localhost:8099/ws', (ws) => { ws.onMessage(() => {}); });
  await p3.goto('http://localhost:8099/'); await p3.waitForTimeout(300);
  const bar = await p3.evaluate(() => { const b = document.getElementById('bar'); const d = document.getElementById('disc').getBoundingClientRect();
    return { sw: b.scrollWidth, cw: b.clientWidth, discRight: d.right, vw: innerWidth }; });
  check(bar.sw <= bar.cw && bar.discRight <= bar.vw, `toolbar fits a 1280px window (content ${bar.sw}px / ${bar.cw}px, Disconnect ends at ${Math.round(bar.discRight)})`);
  check(!(await p3.isVisible('#vsel')), 'View settings are tucked into a dropdown');
  await p3.click('[data-dd=ddView]');
  check(await p3.isVisible('#vsel') && await p3.isVisible('#quality') && await p3.isVisible('#one'), 'View dropdown opens with video/mode/monitor/scale/quality/1:1');
  await p3.mouse.click(640, 500);
  check(!(await p3.isVisible('#vsel')), 'clicking the screen closes the dropdown');
  await p3.click('[data-dd=ddClip]');
  check(await p3.isVisible('#push') && await p3.isVisible('#autoclip'), 'Clipboard dropdown opens');
  await p3.click('[data-dd=ddView]');
  check(!(await p3.isVisible('#push')) && await p3.isVisible('#vsel'), 'opening one dropdown closes the other');
  await p3.keyboard.press('Escape');
  check(!(await p3.isVisible('#vsel')), 'Escape closes the dropdown');

  // ---- decoder stall watchdog (fake decoder that holds every frame until flush) ----
  const p4 = await browser.newPage();
  await p4.addInitScript(() => {
    window.__cfgs = []; window.__flushes = 0;
    window.VideoDecoder = class {
      constructor(init) { this.o = init.output; this.state = 'unconfigured'; this.held = 0; }
      static async isConfigSupported() { return { supported: true }; }
      configure(c) { window.__cfgs.push(c.hardwareAcceleration); this.state = 'configured'; }
      decode() { this.held++; }
      flush() { window.__flushes++; const n = this.held; this.held = 0;
        for (let i = 0; i < n; i++) this.o({ displayWidth: 2, displayHeight: 2, close() {} }); return Promise.resolve(); }
      close() { this.state = 'closed'; }
    };
    window.EncodedVideoChunk = class { constructor(o) { Object.assign(this, o); } };
    const orig = CanvasRenderingContext2D.prototype.drawImage;
    CanvasRenderingContext2D.prototype.drawImage = function (img, ...a) { if (img && img.displayWidth === 2) return; return orig.call(this, img, ...a); };
  });
  await p4.route('http://localhost:8099/', (r) => r.fulfill({ contentType: 'text/html', body: html }));
  const in4 = []; let s4;
  await p4.routeWebSocket('ws://localhost:8099/ws', (ws) => { s4 = ws; ws.onMessage((m) => in4.push(JSON.parse(m))); });
  await p4.goto('http://localhost:8099/'); await p4.waitForTimeout(300);
  const stallOnce = async () => {
    s4.send(JSON.stringify({ t: 'vcfg', codec: fx.codec, desc: fx.desc, w: 2, h: 2, enc: 'x' }));
    for (const [key, b64] of fx.frames.slice(0, 3)) s4.send(Buffer.concat([Buffer.from([key]), Buffer.from(b64, 'base64')]));
    await p4.waitForTimeout(1300);
  };
  await stallOnce();
  check(in4.filter((m) => m.t === 'keyreq').length === 1 && (await p4.evaluate(() => window.__flushes)) === 1, 'stall #1: decoder flushed (held frames shown) + keyframe requested');
  check(in4.filter((m) => m.t === 'ack').length >= 3, 'flushed frames are acked (host stops waiting)');
  await stallOnce();
  check((await p4.evaluate(() => window.__cfgs)).slice(-1)[0] === 'no-preference', 'stall #2 happened on the hardware decoder');
  await stallOnce();
  check((await p4.evaluate(() => window.__cfgs)).slice(-1)[0] === 'prefer-software', 'after repeated stalls the decoder is reconfigured as software');
  await stallOnce();
  check(in4.some((m) => m.t === 'vfail_client' && /stalling/.test(m.why)), 'still stalling -> client asks host to fall back to JPEG');

  check(errors.length === 0, 'no page errors ' + JSON.stringify(errors));
  await browser.close();
  console.log(process.exitCode ? 'E2E FAILED' : 'E2E PASSED');
})();
