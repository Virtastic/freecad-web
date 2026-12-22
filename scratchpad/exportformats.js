// Getting a model out in the format you want, through FreeCAD's own menus: File > Export and
// Meshes > Export Mesh open the page's format list, and what is delivered is that format.
// The OS save dialog cannot be scripted, so on Chromium it is replaced by a stand-in that
// answers with a name or with Cancel; Firefox has none and downloads. See apptest.js to run.
const { FIREFOX, sl, serve, launch, ready, py, menu, ok, finish } = require('./apptest.js');

// What the bytes ARE, not what the file is called.
const kind = (b) => {
  const s = Buffer.from(b).toString('latin1');
  if (s.startsWith('PK')) return s.includes('3D/3dmodel.model') ? '3mf' : 'zip';
  if (s.startsWith('ISO-10303-21')) return 'step';
  if (s.startsWith('ply')) return 'ply';
  if (/^\s*DBRep_DrawableShape|^\s*CASCADE Topology/.test(s)) return 'brep';
  if (b.length > 84 && b.length === 84 + 50 * Buffer.from(b).readUInt32LE(80)) return 'stl';
  if (/^v /m.test(s) && /^f /m.test(s)) return 'obj';
  if (/S[ 0]{6}1/.test(s.slice(72, 80))) return 'iges';
  return '? ' + JSON.stringify(s.slice(0, 40));
};
(async () => {
  const srv = await serve();
  const { p, close } = await launch();
  const errors = []; p.on('pageerror', (e) => errors.push(String(e).slice(0, 200)));
  await p.goto('http://127.0.0.1:' + srv.port + '/freecad-gui.html', { waitUntil: 'domcontentloaded' });
  if (!ok(await ready(p), 'boots')) return finish(close, srv.close);
  await p.evaluate(() => {
    window.__out = []; window.__asked = 0; window.__answer = null;
    const put = (name, u8) => window.__out.push({ name, bytes: Array.from(u8) });
    if (window.showSaveFilePicker) window.showSaveFilePicker = async (o) => {
      window.__asked++;
      if (window.__answer === 'cancel') throw new DOMException('', 'AbortError');
      const name = window.__answer || o.suggestedName;
      return { name, queryPermission: async () => 'granted', createWritable: async () => ({ write: async (b) => put(name, b), close: async () => {} }) };
    };
    const blobs = {}, mk = URL.createObjectURL;
    URL.createObjectURL = (b) => { const u = mk.call(URL, b); blobs[u] = b; return u; };
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
      if (!this.download) return click.call(this);
      const name = this.download; blobs[this.href].arrayBuffer().then((a) => put(name, new Uint8Array(a)));
    };
  });
  await py(p, `import FreeCAD as App, FreeCADGui as Gui, MeshPart
Gui.activateWorkbench("MeshWorkbench")
d = App.newDocument("Job")
b = d.addObject("Part::Box", "Box"); d.recompute()
m = d.addObject("Mesh::Feature", "Scan"); m.Mesh = MeshPart.meshFromShape(Shape=b.Shape, LinearDeflection=0.1); d.recompute()`);
  const select = (n) => py(p, `import FreeCAD as App, FreeCADGui as Gui
Gui.Selection.clearSelection(); Gui.Selection.addSelection(App.getDocument("Job").getObject("${n}"))`);
  const formats = () => p.evaluate(() => [...document.querySelectorAll('[data-fcweb-modal] option')].map((o) => o.value));
  // Answer the page's dialog the way a user does, then collect what was delivered.
  const answer = async (o) => {
    await p.evaluate(() => { window.__out = []; });
    const has = await p.$('[data-fcweb-modal]');
    if (!has) return { none: true };
    if (o.format) await p.select('[data-fcweb-modal] select', o.format);
    if (o.type) { await p.$eval('[data-fcweb-modal] input', (e) => { e.focus(); e.select(); }); await p.keyboard.type(o.type); }
    if (o.key) await p.keyboard.press(o.key); else await p.click('[data-fcweb-modal] button[type=' + (o.cancel ? 'button' : 'submit') + ']');
    for (let i = 0; i < 40; i++) { await sl(150); const r = await p.evaluate(() => window.__out); if (r.length) { await sl(500); break; } if ((o.cancel || o.nothing) && i > 12) break; }
    const r = await p.evaluate(() => window.__out);
    return { n: r.length, name: r[0] && r[0].name, kind: r[0] && kind(Uint8Array.from(r[0].bytes)), bytes: r[0] && r[0].bytes };
  };

  await select('Scan');
  ok(await menu(p, p, 'meshes', 'export mesh') === 'clicked', 'Meshes > Export Mesh, clicked');
  const mf = await formats();
  ok(mf.includes('3mf') && !mf.includes('step'), 'it offers the mesh formats, 3MF among them: ' + mf);
  let r = await answer({ format: '3mf' });
  ok(r.n === 1 && r.name === 'Scan.3mf' && r.kind === '3mf', 'a mesh object leaves as 3MF: ' + [r.n, r.name, r.kind]);

  await select('Box');
  await menu(p, p, 'file', 'export');
  r = await answer({ key: 'Enter' });
  ok(r.n === 1 && r.name === 'Job-Box.3mf' && r.kind === '3mf', 'File > Export, Enter: 3MF: ' + [r.n, r.name, r.kind]);
  const back = await p.evaluate((b) => { window.fcInstance.FS.writeFile('/tmp/back.3mf', Uint8Array.from(b)); }, r.bytes).then(() => py(p, 'import Mesh\nm = Mesh.Mesh("/tmp/back.3mf"); res = [m.CountFacets, round(m.Volume, 3)]'));
  ok(JSON.stringify(back) === '[12,1000]', 'and reads back as the 10 mm cube: ' + JSON.stringify(back));

  await menu(p, p, 'file', 'export');
  r = await answer({ cancel: true });
  ok(r.n === 0, 'Cancel delivers nothing');
  await menu(p, p, 'file', 'export');
  r = await answer({});
  ok(r.n === 1 && r.kind === '3mf', 'and the next export to the same name works: ' + [r.n, r.name, r.kind]);
  if (!FIREFOX) {
    await p.evaluate(() => { window.__answer = 'cancel'; });
    await menu(p, p, 'file', 'export'); r = await answer({ nothing: true });
    ok(r.n === 0, "Cancel in the system's dialog delivers nothing");
    await p.evaluate(() => { window.__answer = null; });
    await menu(p, p, 'file', 'export'); r = await answer({});
    ok(r.n === 1 && r.kind === '3mf', 'and is not remembered either: ' + [r.n, r.name, r.kind]);
    await p.evaluate(() => { window.__answer = 'renamed.stl'; });
    await menu(p, p, 'file', 'export'); r = await answer({});
    ok(r.n === 1 && r.name === 'renamed.stl' && r.kind === 'stl', "a suffix typed in the system's dialog is honoured: " + [r.n, r.name, r.kind]);
    await p.evaluate(() => { window.__answer = null; });
  }
  for (const f of ['stl', 'step', 'obj', 'ply', 'iges', 'brep']) {
    await menu(p, p, 'file', 'export'); r = await answer({ format: f });
    ok(r.n === 1 && r.name === 'Job-Box.' + f && r.kind === f, 'File > Export as ' + f + ': ' + [r.n, r.name, r.kind]);
  }
  await menu(p, p, 'file', 'export'); r = await answer({ type: 'my part v1.2.step', key: 'Enter' });
  ok(r.n === 1 && r.name === 'my part v1.2.step' && r.kind === 'step', 'typing a name with a suffix picks the format: ' + [r.n, r.name, r.kind]);
  if (!FIREFOX) {
    // File > Save after a cancelled first save: the document already points at the staged file.
    await p.evaluate(() => { window.__answer = 'cancel'; window.__out = []; });
    await menu(p, p, 'file', 'save'); await sl(1500);
    await p.evaluate(() => { window.__answer = null; window.__asked = 0; });
    await menu(p, p, 'file', 'save'); await sl(2000);
    const s = await p.evaluate(() => [window.__asked, window.__out.map((o) => o.name)]);
    ok(s[0] === 1 && s[1].length === 1, 'File > Save after a cancelled save asks again and saves: ' + JSON.stringify(s));
  }
  ok(errors.length === 0, 'no page errors ' + JSON.stringify(errors.slice(0, 3)));
  await finish(close, srv.close);
})().catch((e) => { console.log('DRIVER ' + (e.stack || e)); process.exit(1); });
