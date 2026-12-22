// SPDX-License-Identifier: LGPL-2.1-or-later
// Copyright (c) Virtastic
// The acceptance line of GitHub #24, with real input, in Firefox and in Chromium: "a user can
// open the app, create a document, use the 3D view and save". See apptest.js to run it.
const { FIREFOX, sl, serve, launch, ready, py, menu, ok, finish } = require('./apptest.js');
(async () => {
  const srv = await serve();
  const { p, close } = await launch();
  const errors = []; p.on('pageerror', (e) => errors.push(String(e).slice(0, 200)));
  await p.goto('http://127.0.0.1:' + srv.port + '/freecad-gui.html', { waitUntil: 'domcontentloaded' });
  if (!ok(await ready(p), 'the app opens')) return finish(close, srv.close);
  ok(await p.evaluate(() => { const w = document.getElementById('wall'); return !w || getComputedStyle(w).display === 'none'; }), 'without the browser wall');
  console.log('       ' + await p.evaluate(() => navigator.userAgent));
  // Collect what is delivered. The system dialog cannot be scripted, so take the download path.
  await p.evaluate(() => {
    window.__out = []; window.__picker = !!window.showSaveFilePicker; window.showSaveFilePicker = undefined;
    const blobs = {}, mk = URL.createObjectURL, click = HTMLAnchorElement.prototype.click;
    URL.createObjectURL = (b) => { const u = mk.call(URL, b); blobs[u] = b; return u; };
    HTMLAnchorElement.prototype.click = function () {
      if (!this.download) return click.call(this);
      const name = this.download; blobs[this.href].arrayBuffer().then((a) => window.__out.push([name, a.byteLength, String.fromCharCode(...new Uint8Array(a, 0, 2))]));
    };
  });
  const out = async () => { for (let i = 0; i < 25; i++) { await sl(200); if (await p.evaluate(() => window.__out.length)) break; } await sl(600); return p.evaluate(() => window.__out.splice(0)); };

  ok(await menu(p, p, 'file', 'new document') === 'clicked', 'File > New Document, clicked');
  await sl(1000);
  ok((await py(p, 'import FreeCAD as App\nres = len(App.listDocuments())')) === 1, 'creates a document');

  await py(p, `import FreeCADGui as Gui, FreeCAD as App
d = App.ActiveDocument; d.addObject("Part::Box", "Box"); d.recompute()
v = Gui.ActiveDocument.ActiveView; v.viewIsometric(); v.fitAll(); Gui.updateGui()`);
  await sl(800);
  await p.mouse.click(700, 450); await sl(900);
  const sel = await py(p, 'import FreeCADGui as Gui\nres = [n for s in Gui.Selection.getSelectionEx() for n in s.SubElementNames]');
  ok(Array.isArray(sel) && /^(Face|Edge|Vertex)/.test(sel[0] || ''), 'a click in the 3D view picks part of the solid: ' + sel);
  const cam = 'import FreeCADGui as Gui, re\nv = Gui.ActiveDocument.ActiveView; res = [list(v.getCameraOrientation().Q), float(re.search(r"height\\s+(\\S+)", v.getCamera()).group(1))]';
  const [q0] = await py(p, cam);
  // From empty space at the lower left: Part Design lays its Tasks panel over the right half.
  await p.mouse.move(350, 560); await p.mouse.down({ button: 'middle' }); await p.mouse.down({ button: 'left' });
  for (let i = 0; i < 12; i++) { await p.mouse.move(350 + i * 8, 560 - i * 12); await sl(30); }
  await p.mouse.up({ button: 'left' }); await p.mouse.up({ button: 'middle' }); await sl(700);
  const [q1, h1] = await py(p, cam);
  if (process.env.SHOT) await p.screenshot({ path: process.env.SHOT });
  ok(JSON.stringify(q0) !== JSON.stringify(q1), 'dragging rotates it');
  await p.mouse.move(700, 450); await p.mouse.wheel({ deltaY: -300 }); await sl(900);
  const h2 = (await py(p, cam))[1];
  ok(h1 !== h2, 'the wheel zooms it: ' + [h1, h2].map((h) => h.toFixed(1)));

  await menu(p, p, 'file', 'save');
  let r = await out();
  ok(r.length === 1 && /\.FCStd$/.test(r[0][0]) && r[0][2] === 'PK' && r[0][1] > 1000, 'File > Save delivers the document: ' + JSON.stringify(r));
  await py(p, 'import FreeCAD as App\nd = App.ActiveDocument; d.Box.Length = 25; d.recompute()');
  await p.keyboard.down('Control'); await p.keyboard.press('s'); await p.keyboard.up('Control');
  r = await out();
  ok(r.length === 1 && r[0][2] === 'PK', 'Ctrl+S does too: ' + JSON.stringify(r));

  // What differs between the browsers. Reported, not failed: README, "Requirements and limits".
  await menu(p, p, 'help', 'about freecad'); await sl(1200);
  const during = await py(p, 'from PySide6 import QtWidgets\nres = type(QtWidgets.QApplication.activeModalWidget()).__name__', 5000);
  console.log('       system save dialog: ' + await p.evaluate(() => window.__picker) + '; Python while a dialog is open: ' + (during && during.TIMEOUT ? 'waits' : 'runs, and sees ' + during));
  await p.keyboard.press('Escape'); await sl(1500);
  ok((await py(p, 'res = 1')) === 1, 'Python runs once the dialog is closed');
  ok(!errors.length, 'no page errors ' + JSON.stringify(errors.slice(0, 3)));
  await finish(close, srv.close);
})().catch((e) => { console.error(e); process.exit(1); });
