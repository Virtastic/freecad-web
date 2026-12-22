// Shared by exportformats.js and embedhost.js: serve play-gui, start a browser, run Python
// and click FreeCAD's real menus.
//   CHROME_PATH=/usr/bin/chromium node scratchpad/<harness>.js
//   BROWSER=firefox FIREFOX_PATH=/usr/bin/firefox node scratchpad/<harness>.js
// The engine (FreeCAD.js patched, FreeCAD.wasm, FreeCAD.data and FreeCAD.data.gz) has to be
// in play-gui/. Everything else, temporary profile included, is set up and removed here.
const puppeteer = require('puppeteer-core');
const http = require('http');
const fs = require('fs');
const os = require('os');
const path = require('path');
const ROOT = path.join(__dirname, '..', 'play-gui');
const FIREFOX = process.env.BROWSER === 'firefox';
const CHROME = process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const sl = (ms) => new Promise((r) => setTimeout(r, ms));
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.wasm': 'application/wasm', '.json': 'application/json' };

// pages: { '/host.html': '<html>' }; headers(url) overrides the isolation headers.
function serve(pages, headers) {
  const iso = { 'Cross-Origin-Opener-Policy': 'same-origin', 'Cross-Origin-Embedder-Policy': 'require-corp', 'Cross-Origin-Resource-Policy': 'cross-origin' };
  const srv = http.createServer((req, res) => {
    const url = decodeURIComponent(req.url.split('?')[0]);
    const h = Object.assign({}, (headers && headers(url)) || iso);
    if (pages && pages[url]) { res.writeHead(200, Object.assign(h, { 'Content-Type': 'text/html' })); return res.end(pages[url]); }
    const file = path.join(ROOT, path.normalize(url));
    if (!file.startsWith(ROOT) || !fs.existsSync(file) || !fs.statSync(file).isFile()) { res.writeHead(404, h); return res.end(); }
    h['Content-Type'] = TYPES[path.extname(file)] || 'application/octet-stream';
    if (file.endsWith('.data.gz')) h['Content-Encoding'] = 'gzip';
    res.writeHead(200, h); fs.createReadStream(file).pipe(res);
  });
  return new Promise((r) => srv.listen(0, '127.0.0.1', () => r({ port: srv.address().port, close: () => srv.close() })));
}
async function launch() {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'fcweb-test-'));
  const common = { headless: true, defaultViewport: { width: 1400, height: 900 }, protocolTimeout: 600000, userDataDir: profile };
  const b = await puppeteer.launch(FIREFOX
    ? { browser: 'firefox', executablePath: process.env.FIREFOX_PATH || '/usr/bin/firefox', ...common }
    : { executablePath: CHROME, ...common, args: ['--no-sandbox', '--use-gl=angle', '--ignore-gpu-blocklist'].concat(process.platform === 'linux' ? ['--use-angle=gl'] : []) });
  return { b, p: (await b.pages())[0], close: async () => { await b.close().catch(() => {}); fs.rmSync(profile, { recursive: true, force: true }); } };
}
// `f` is the page, or the frame FreeCAD runs in; `p` is always the page that owns the mouse.
async function ready(f, ms = 240000) {
  const t = Date.now();
  while (Date.now() - t < ms) {
    try { if (await f.evaluate(() => !!window.__fcWorkReady && !!(window.fcInstance && window.fcInstance._malloc))) { await sl(4000); return true; } } catch (e) { /* navigating */ }
    await sl(500);
  }
  return false;
}
let seq = 0;
// Run Python that sets `res`; returns it. {EXC} when it raised, {TIMEOUT} when it never ran.
async function py(f, code, ms = 60000) {
  const out = '/tmp/apptest-' + (++seq) + '.json';
  const src = 'import json, traceback\nres = None\ntry:\n' + code.split('\n').map((l) => '    ' + l).join('\n') +
    '\nexcept Exception:\n    res = {"EXC": traceback.format_exc()[-1500:]}\nopen(' + JSON.stringify(out) + ', "w").write(json.dumps(res, default=str))\n';
  const t = Date.now(); let sent = false;
  while (Date.now() - t < ms) {
    if (!sent) sent = await f.evaluate((c) => {
      if (window.__fcPyBusy) return false;
      const m = window.fcInstance, n = new TextEncoder().encode(c).length + 1, q = m._malloc(n);
      m.stringToUTF8(c, q, n); window.fcRunPy(m, q); return true;
    }, src);
    const r = await f.evaluate((o) => { try { return window.fcInstance.FS.readFile(o, { encoding: 'utf8' }); } catch (e) { return null; } }, out);
    if (r) { try { return JSON.parse(r); } catch (e) { /* half written */ } }
    await sl(150);
  }
  return { TIMEOUT: true, sent };
}
// Click a menu entry with the real mouse. The frame has to sit at 0,0 of the page.
async function menu(p, f, top, entry) {
  const n = 'n = lambda t: t.replace("&", "").strip().lower()\n';
  const at = await py(f, 'import FreeCADGui as Gui\n' + n + 'mb = Gui.getMainWindow().menuBar()\nfor a in mb.actions():\n    if a.isVisible() and n(a.text()).startswith(' + JSON.stringify(top) + '):\n        g = mb.mapToGlobal(mb.actionGeometry(a).center()); res = [g.x(), g.y()]; break');
  if (!Array.isArray(at)) return 'no menu ' + top;
  await p.mouse.click(at[0], at[1]); await sl(800);
  const e = await py(f, 'from PySide6 import QtWidgets\n' + n + 'res = []\nfor m in QtWidgets.QApplication.topLevelWidgets():\n    if isinstance(m, QtWidgets.QMenu) and m.isVisible():\n        for a in m.actions():\n            if n(a.text()).rstrip("\\u2026.") == ' + JSON.stringify(entry) + ' and not res:\n                g = m.mapToGlobal(m.actionGeometry(a).center()); res = [g.x(), g.y(), a.isEnabled()]');
  if (!Array.isArray(e) || !e.length) { await p.keyboard.press('Escape'); return 'no entry ' + entry; }
  await p.mouse.click(e[0], e[1]); await sl(1200);
  return e[2] ? 'clicked' : 'disabled';
}
let fails = 0;
const ok = (c, m) => { console.log((c ? '  ok   ' : '  FAIL ') + m); if (!c) fails++; return c; };
const finish = async (...close) => { for (const c of close) await c(); console.log(fails ? fails + ' FAILED' : 'all passed'); process.exit(fails ? 1 : 0); };
module.exports = { FIREFOX, sl, serve, launch, ready, py, menu, ok, finish };
