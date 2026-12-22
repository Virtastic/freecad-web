// GitHub #28: FreeCAD as the document editor of the page around it. A host page frames
// freecad-gui.html?embed=host, and every way of saving -- a request, File > Save, Ctrl+S,
// Save As -- has to reach it as a 'saved' event with the file, with nothing downloaded and
// no prompt shown. Then the same host with ?embed=1, for the events and the 3MF export
// outside host mode. See apptest.js to run.
//   DIP=1 serves the host page WITHOUT isolation headers and isolates only the frame, with
//   Document-Isolation-Policy (Chromium 137+).
const { FIREFOX, sl, serve, launch, ready, py, menu, ok, finish } = require('./apptest.js');
const HOST = (q) => `<!doctype html><meta charset="utf-8"><style>body{margin:0}</style>
<iframe id="f" src="freecad-gui.html?noidbfs&${q}" allow="cross-origin-isolated" style="border:0;width:1400px;height:900px"></iframe>
<script>window.got = [];
addEventListener('message', (e) => { if (e.data && e.data.fcweb) window.got.push(e.data); });
window.send = (m) => document.getElementById('f').contentWindow.postMessage(m, '*');</script>`;
(async () => {
  const mode = process.argv[2] === 'plain' ? 'plain' : 'host';
  const dip = !!process.env.DIP;
  const srv = await serve({ '/host.html': HOST('embed=host&thumbnails=1'), '/plain.html': HOST('embed=1') }, dip ? (u) => /^\/(host|plain)\.html$/.test(u) ? {}
    : { 'Document-Isolation-Policy': 'isolate-and-require-corp', 'Cross-Origin-Resource-Policy': 'same-origin' } : null);
  const { p, close } = await launch();
  const errors = []; p.on('pageerror', (e) => errors.push(String(e).slice(0, 200)));
  await p.goto('http://127.0.0.1:' + srv.port + '/' + mode + '.html', { waitUntil: 'domcontentloaded' });
  await sl(1000);
  const f = p.frames().find((x) => /freecad-gui/.test(x.url()));
  if (!ok(await ready(f), 'the frame boots' + (dip ? ', the host page isolated: ' + await p.evaluate(() => crossOriginIsolated) : ''))) return finish(close, srv.close);
  // Anything that would reach the user outside the host: a download, the OS dialog, a toast.
  await f.evaluate(() => {
    window.__leaks = [];
    if (window.showSaveFilePicker) window.showSaveFilePicker = async () => { window.__leaks.push('picker'); throw new DOMException('', 'AbortError'); };
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () { if (this.download) { window.__leaks.push('download ' + this.download); return; } return click.call(this); };
    const note = window.fcwebNotify; window.fcwebNotify = function (t) { window.__leaks.push('toast ' + t); return note.apply(this, arguments); };
  });
  // Events since the last call, bytes reduced to what can be asserted.
  const events = (ms = 1500) => sl(ms).then(() => p.evaluate(() => { const g = window.got; window.got = []; return g.map((m) => { const o = Object.assign({}, m); if (m.data) { o.size = m.data.byteLength; o.zip = new TextDecoder('latin1').decode(m.data.slice(0, 2)) === 'PK'; window.lastData = m.data; delete o.data; } return o; }); }));
  const until = async (test, ms = 20000) => { const all = []; for (const t = Date.now(); Date.now() - t < ms;) { all.push(...await events(250)); if (all.some(test)) { all.push(...await events(700)); break; } } return all; };
  const ask = async (m) => { await p.evaluate((m) => { if (m.useLast) { delete m.useLast; m.data = window.lastData.slice(0); } window.send(m); }, m); return until((e) => e.fcweb === 'result' && e.id === m.id, m.fcweb === 'undo-save-as' ? 2500 : 20000); };
  const has = (l, t) => l.some((e) => Object.keys(t).every((k) => e[k] === t[k]));
  const brief = (l) => JSON.stringify(l.filter((e) => e.fcweb !== 'ready'));
  const edit = (n) => py(f, 'import FreeCAD as App\nd = App.ActiveDocument; d.getObject("Box").Length = ' + n + '; d.recompute()');
  await until((e) => e.fcweb === 'ready', 5000);

  await py(f, 'import FreeCAD as App\nd = App.newDocument("Wiki"); d.addObject("Part::Box", "Box"); d.recompute()');
  let e = await until((x) => x.fcweb === 'dirty');
  ok(has(e, { fcweb: 'dirty', dirty: true, document: 'Wiki' }), 'editing reports dirty: ' + brief(e));
  e = await ask({ fcweb: 'save', id: 's1' });
  ok(has(e, { fcweb: 'saved', id: 's1', name: 'Wiki.FCStd', saveAs: false, zip: true }) && has(e, { fcweb: 'result', id: 's1', ok: true }), 'a save request answers with the file: ' + brief(e));
  ok(has(e, { fcweb: 'dirty', dirty: false }), 'and the document is clean');

  if (mode === 'host') {
    e = await ask({ fcweb: 'open', id: 'o1', useLast: true, name: 'Bräcket 1.FCStd' });
    ok(has(e, { fcweb: 'result', id: 'o1', ok: true }), 'the saved file opens again: ' + brief(e));
    await edit(21); e = await until((x) => x.fcweb === 'dirty' && x.dirty);
    ok(has(e, { fcweb: 'dirty', dirty: true }), 'an edit makes it dirty');
    ok(await menu(p, f, 'file', 'save') === 'clicked', 'File > Save, clicked'); e = await until((x) => x.fcweb === 'saved');
    ok(has(e, { fcweb: 'saved', name: 'Bräcket 1.FCStd', saveAs: false, zip: true }), "reaches the host under the host's own name: " + brief(e));
    await edit(22); await events();
    await p.mouse.click(700, 450); await p.keyboard.down('Control'); await p.keyboard.press('s'); await p.keyboard.up('Control');
    e = await until((x) => x.fcweb === 'saved');
    ok(has(e, { fcweb: 'saved', name: 'Bräcket 1.FCStd', saveAs: false }) && has(e, { fcweb: 'dirty', dirty: false }), 'Ctrl+S does too, and leaves it clean: ' + brief(e));

    await edit(23); await events();
    ok(await menu(p, f, 'file', 'save as') === 'clicked', 'File > Save As, clicked'); e = await events(1500);
    ok(!has(e, { fcweb: 'saved' }) && !has(e, { fcweb: 'dirty', dirty: false }), 'nothing is reported while the name is being asked: ' + brief(e));
    await f.$eval('[data-fcweb-modal] input', (i) => { i.focus(); i.select(); }); await p.keyboard.type('Bracket 2'); await p.keyboard.press('Enter');
    e = await until((x) => x.fcweb === 'saved');
    ok(has(e, { fcweb: 'saved', name: 'Bracket 2.FCStd', saveAs: true, zip: true }) && has(e, { fcweb: 'dirty', dirty: false }), 'the new name arrives with saveAs: ' + brief(e));

    await edit(24); await events();
    const before = await py(f, 'import FreeCAD as App\nres = [App.ActiveDocument.FileName, App.ActiveDocument.Label]');
    await menu(p, f, 'file', 'save as'); await sl(900); await f.click('[data-fcweb-modal] button[type=button]'); e = await events(2000);
    ok(!has(e, { fcweb: 'saved' }), 'a cancelled Save As saves nothing: ' + brief(e));
    const after = await py(f, 'import FreeCAD as App, FreeCADGui as Gui\nres = [App.ActiveDocument.FileName, App.ActiveDocument.Label, Gui.ActiveDocument.Modified]');
    ok(JSON.stringify(after) === JSON.stringify(before.concat([true])), 'and leaves the document as it was, still modified: ' + JSON.stringify(after));
    await menu(p, f, 'file', 'save'); e = await until((x) => x.fcweb === 'saved');
    ok(has(e, { fcweb: 'saved', name: 'Bracket 2.FCStd', saveAs: false }), 'the next File > Save goes to the current name: ' + brief(e));
    ok(has(await ask({ fcweb: 'open', id: 'o2', useLast: true, name: 'check' }), { id: 'o2', ok: true }) && JSON.stringify(await py(f, 'import FreeCAD as App\nres = App.ActiveDocument.Box.Length.Value')) === '24', 'and holds the last edit');
    ok(JSON.stringify(await py(f, 'import zipfile, FreeCAD as App\nres = "thumbnails/Thumbnail.png" in zipfile.ZipFile(App.ActiveDocument.FileName).namelist()')) === 'true', '?thumbnails=1 puts a preview in the file');
    ok((await f.evaluate(() => window.__leaks)).length === 0, 'no download, system dialog or prompt in all of that: ' + JSON.stringify(await f.evaluate(() => window.__leaks)));
  } else {
    await py(f, `import FreeCAD as App, Mesh
d = App.newDocument("Mix"); b = d.addObject("PartDesign::Body", "Body"); a = d.addObject("PartDesign::AdditiveBox", "Add"); b.addObject(a)
m = d.addObject("Mesh::Feature", "Scan"); m.Mesh = Mesh.createBox(5, 5, 5); m.Placement.Base = App.Vector(40, 0, 0); d.recompute()`);
    for (const fmt of ['3mf', 'stl', 'obj']) {
      e = await ask({ fcweb: 'export', id: 'x' + fmt, format: fmt });
      const good = has(e, { id: 'x' + fmt, ok: true });
      const back = good && await p.evaluate(() => Array.from(new Uint8Array(window.lastData))).then((b) => f.evaluate((b, n) => window.fcInstance.FS.writeFile(n, Uint8Array.from(b)), b, '/tmp/back.' + fmt)).then(() => py(f, 'import Mesh\nm = Mesh.Mesh("/tmp/back.' + fmt + '"); res = [m.CountFacets, round(m.Volume, 2)]'));
      ok(JSON.stringify(back) === '[24,1125]', 'export ' + fmt + ' holds the body once and the mesh: ' + JSON.stringify(back || e));
    }
    e = await ask({ fcweb: 'export', id: 'bad', format: 'xyz' });
    ok(has(e, { id: 'bad', ok: false }), 'an unknown format is refused by name: ' + brief(e));
    // Twice: the first gives the document its file, the second is a save over it.
    await ask({ fcweb: 'save', id: 'p1' }); e = await ask({ fcweb: 'save', id: 'p2' }); await sl(1200);
    const leaks = await f.evaluate(() => window.__leaks.filter((l) => !l.startsWith('toast')));
    ok(e.some((x) => x.fcweb === 'saved' && x.zip) && leaks.length === 0, 'a save request sends the file and downloads nothing: ' + JSON.stringify(leaks));
    e = await ask({ fcweb: 'undo-save-as', id: 'u', args: ['Mix', '', 'x'] });
    ok(!has(e, { ok: true }), 'the internal request is not open to the host');
  }
  ok(errors.length === 0, 'no page errors ' + JSON.stringify(errors.slice(0, 3)));
  await finish(close, srv.close);
})().catch((e) => { console.log('DRIVER ' + (e.stack || e)); process.exit(1); });
