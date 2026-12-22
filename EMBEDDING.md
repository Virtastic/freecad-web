<!-- SPDX-License-Identifier: LGPL-2.1-or-later -->
<!-- Copyright (c) Virtastic -->

# Embedding freecad-web in your own page

Put FreeCAD in an `<iframe>`, hand it a `.FCStd` file, and get the file back when the user
saves. The two pages talk through `postMessage`.

```html
<iframe id="cad" src="https://cad.example.com/?embed=host"
        allow="cross-origin-isolated" style="width:100%;height:80vh"></iframe>
```

| Address | What the user sees | Saving |
|---|---|---|
| `?embed=1` | The 3D view only: no menus, toolbars or panels | As in the normal app, plus the events below |
| `?embed=host` | All of FreeCAD | Goes to your page only: no download, no install or backup-folder prompt, no server copy. Save As asks for a name. Exporting still downloads |

Add `thumbnails=1` to store a preview image in each saved file. It is off by default because
rendering the preview can darken a mesh in the live 3D view while a second document is open.

## Isolation headers

FreeCAD needs `SharedArrayBuffer`, so the frame has to be cross-origin isolated. Either:

- **Your page is isolated too.** It sends `Cross-Origin-Opener-Policy: same-origin` and
  `Cross-Origin-Embedder-Policy: require-corp`. This works in every supported browser with the
  headers freecad-web already sends.
- **Only the frame is isolated** (Chrome and Edge 137+, not Firefox). freecad-web's server sends
  `Document-Isolation-Policy: isolate-and-require-corp`, and your page needs no special headers.
  The bundled nginx config does not send it, so add it there.

## Requests

Send these to the frame once it has posted `{fcweb: 'ready'}`. Give each an `id`; the answer is
`{fcweb: 'result', id, ok, value?, data?, error?}`.

| Request | Does |
|---|---|
| `{fcweb: 'open', id, data, name}` | Opens an `.FCStd` from an `ArrayBuffer`. `url` instead of `data` fetches it |
| `{fcweb: 'save', id}` | Saves the active document. The file arrives in a `saved` event with the same `id` |
| `{fcweb: 'set', id, object, property, value}` | Sets a property and recomputes, e.g. `Box`, `Length`, `40` |
| `{fcweb: 'set', id, sheet, cell, value}` | Sets a spreadsheet cell and recomputes |
| `{fcweb: 'export', id, format, objects?}` | Returns the model in `data`. `format` is `stl`, `3mf`, `obj`, `step` or `fcstd`. `objects` is a list of object names; without it, everything visible is exported |

## Events

| Event | When |
|---|---|
| `{fcweb: 'saved', name, data, saveAs, document, id?}` | After File > Save, Ctrl+S, Save As or a `save` request. `data` is the `.FCStd` as an `ArrayBuffer`. `saveAs` is true when the user chose a new name |
| `{fcweb: 'dirty', dirty, document}` | The active document gained unsaved changes, or was saved |

## A complete host page

```html
<script>
  const ORIGIN = 'https://cad.example.com';
  const cad = document.getElementById('cad').contentWindow;
  window.addEventListener('message', async (e) => {
    if (e.origin !== ORIGIN || e.source !== cad) return;
    const m = e.data;
    if (m.fcweb === 'ready') {
      const data = await (await fetch('/files/bracket.FCStd')).arrayBuffer();
      cad.postMessage({ fcweb: 'open', id: 1, data, name: 'bracket.FCStd' }, ORIGIN, [data]);
    }
    if (m.fcweb === 'saved') await fetch('/files/' + encodeURIComponent(m.name), { method: 'PUT', body: m.data });
    if (m.fcweb === 'dirty') document.title = (m.dirty ? '* ' : '') + 'bracket';
  });
  // Your own Save button:
  // cad.postMessage({ fcweb: 'save', id: 2 }, ORIGIN);
</script>
```

Check both `origin` and `source`, as above: any window can post a message to yours.

`scratchpad/embedhost.js` drives all of this with real clicks and keys, and is the place to look
when something here is unclear.
