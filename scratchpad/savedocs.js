// SPDX-License-Identifier: LGPL-2.1-or-later
// Copyright (c) Virtastic
// File > Save has to hand the user a file for EVERY document, not only for new ones: opened
// from disk, saved with Ctrl+S before, restored after a reload. Real menu clicks and the real
// file input; see apptest.js to run it. `savedocs.js open` and `savedocs.js restore` run one half. On Chromium the OS dialog is a stand-in that keeps
// writing to the file it was given, as a real handle does.
const fs = require('fs'), os = require('os'), path = require('path');
const { FIREFOX, sl, serve, launch, ready, py, menu, ok, finish } = require('./apptest.js');
const PART = process.argv[2] || 'all';
(async () => {
  const srv = await serve();
  const { p, close } = await launch();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fcweb-docs-'));
  const rm = () => fs.rmSync(dir, { recursive: true, force: true });
  const errors = []; p.on('pageerror', (e) => errors.push(String(e).slice(0, 200)));
  p.on('dialog', (d) => d.accept().catch(() => {}));       // "leave site?" on the reload
  const boot = async () => {
    await p.goto('http://127.0.0.1:' + srv.port + '/freecad-gui.html', { waitUntil: 'domcontentloaded' });
    const up = await ready(p); if (!up) return false;
    await p.evaluate(() => {
      window.__out = []; window.__asked = []; window.__cancel = false; let n = 0;
      const put = (name, via, buf) => window.__out.push({ name, via, bytes: Array.from(new Uint8Array(buf)) });
      if (window.showSaveFilePicker) window.showSaveFilePicker = async (o) => {
        window.__asked.push(o.suggestedName);
        if (window.__cancel) throw new DOMException('', 'AbortError');
        const via = 'file' + (++n);
        return { name: o.suggestedName, queryPermission: async () => 'granted', createWritable: async () => ({ write: async (b) => put(o.suggestedName, via, b), close: async () => {} }) };
      };
      const blobs = {}, mk = URL.createObjectURL, click = HTMLAnchorElement.prototype.click;
      URL.createObjectURL = (b) => { const u = mk.call(URL, b); blobs[u] = b; return u; };
      HTMLAnchorElement.prototype.click = function () { if (!this.download) return click.call(this); const name = this.download; blobs[this.href].arrayBuffer().then((a) => put(name, 'download', a)); };
    });
    return true;
  };
  // Everything delivered within 2.5 s, with the box length each file holds.
  const got = async () => {
    await sl(2500);
    const r = await p.evaluate(() => ({ out: window.__out.splice(0), asked: window.__asked.splice(0) }));
    for (const o of r.out) {
      await p.evaluate((b) => window.fcInstance.FS.writeFile('/tmp/chk.zip', Uint8Array.from(b)), o.bytes); delete o.bytes;
      o.length = await py(p, 'import zipfile, re\nx = zipfile.ZipFile("/tmp/chk.zip").read("Document.xml").decode()\nres = float(re.search(r\'name="Length".*?<Float value="([^"]+)"\', x, re.S).group(1))');
    }
    return r;
  };
  const edit = (n) => py(p, `import FreeCAD as App\nd = App.ActiveDocument; d.getObject("Box").Length = ${n}; d.recompute()`);
  const save = async () => { const c = await menu(p, p, 'file', 'save'); return c === 'clicked' ? got() : { out: [], asked: [], menu: c }; };
  const one = (r, name, len) => r.out.length === 1 && r.out[0].name === name && r.out[0].length === len;
  const open = async (file) => {
    const [ch] = await Promise.all([p.waitForFileChooser(), p.evaluate(() => { window.fcwebOpen(); })]);
    await ch.accept([file]); await sl(3500);
  };
  const S = (r) => JSON.stringify(r);

  if (!ok(await boot(), 'boots')) return finish(close, srv.close, rm);
  let r;
  if (PART !== 'restore') {
  const b64 = await py(p, `import FreeCAD as App, base64
d = App.newDocument("Disk"); d.addObject("Part::Box", "Box"); d.recompute(); d.saveCopy("/tmp/Disk.FCStd"); App.closeDocument("Disk")
res = base64.b64encode(open("/tmp/Disk.FCStd", "rb").read()).decode()`);
  const NAME = 'Bräcket 1.FCStd', file = path.join(dir, NAME); fs.writeFileSync(file, Buffer.from(b64, 'base64'));

  await open(file); await edit(21);
  r = await save();
  ok(one(r, NAME, 21), 'opened from disk: File > Save delivers it, edit included, under its own name: ' + S(r));
  await edit(22); r = await save();
  ok(one(r, NAME, 22) && (FIREFOX || (r.asked.length === 0 && r.out[0].via === 'file1')), 'the next save goes to the same place without asking: ' + S(r));
  await edit(23); await sl(5000); r = await got();
  ok(r.out.length === 0, 'autosave alone delivers nothing: ' + S(r));

  await p.keyboard.down('Control'); await p.keyboard.press('s'); await p.keyboard.up('Control');
  r = await got(); ok(r.out.length === 1 && r.out[0].length === 23, 'Ctrl+S delivers once: ' + S(r));
  await edit(24); r = await save();
  ok(r.out.length === 1 && r.out[0].length === 24, 'File > Save after Ctrl+S delivers: ' + S(r));

  await py(p, 'import FreeCAD as App\nfor n in list(App.listDocuments()): App.closeDocument(n)'); await sl(800);
  await open(file); await edit(31);
  if (!FIREFOX) {
    await p.evaluate(() => { window.__cancel = true; }); r = await save(); await p.evaluate(() => { window.__cancel = false; });
    ok(r.out.length === 0 && r.asked.length === 1, 'opened again under the same name: asks again, and Cancel delivers nothing: ' + S(r));
    ok(await py(p, 'import FreeCADGui as Gui\nres = Gui.ActiveDocument.Modified') === true, 'a cancelled save leaves the document modified');
  }
  r = await save();
  ok(one(r, NAME, 31) && (FIREFOX || r.out[0].via !== 'file1'), 'and the save after that goes to a newly chosen file: ' + S(r));
  }
  if (PART !== 'open') {
  await py(p, 'import FreeCAD as App\nfor n in list(App.listDocuments()): App.closeDocument(n)\nd = App.newDocument("Kept"); d.addObject("Part::Box", "Box"); d.recompute()');
  await edit(41); await sl(6000);                          // autosave settles, then reaches IndexedDB
  if (ok(await boot(), 'reloads')) {
    for (let i = 0; i < 30 && !(await py(p, 'import FreeCAD as App\nres = len(App.listDocuments())')); i++) await sl(500);
    await sl(1500);
    const at = await py(p, 'import FreeCAD as App\nd = App.ActiveDocument or list(App.listDocuments().values())[0]; App.setActiveDocument(d.Name); res = [d.FileName, d.getObject("Box").Length.Value]');
    ok(Array.isArray(at) && at[0].includes('autosave') && at[1] === 41, 'the document comes back from autosave: ' + S(at));
    await edit(42); r = await save();
    ok(r.out.length === 1 && r.out[0].length === 42, 'restored: File > Save delivers it: ' + S(r));
    await edit(43); await sl(5000); r = await got();
    ok(r.out.length === 0, 'and autosave writing to that same file delivers nothing: ' + S(r));
  }
  }
  ok(errors.length === 0, 'no page errors ' + S(errors.slice(0, 3)));
  await finish(close, srv.close, rm);
})().catch((e) => { console.log('DRIVER ' + (e.stack || e)); process.exit(1); });
