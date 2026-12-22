# SPDX-License-Identifier: LGPL-2.1-or-later
# Copyright (c) Virtastic
"""Save and modified-state events for a page that embeds FreeCAD (GitHub #28).

Loaded by the embed block in freecad-gui.html, and only inside a frame. FreeCAD's own
document signals say when a document was written, whichever way the user saved it -- File >
Save goes straight from C++ to the document's file and tells the page nothing. Each event
is one JSON line in EVENTS; the page posts them to its parent.
"""

import json
import os

import FreeCAD as App
import FreeCADGui as Gui

EVENTS = "/tmp/fcembed-events.jsonl"
STAGING = "/home/web_user/_dl"      # where the patched save dialog stages files too

_files = {}         # document name -> (FileName, Label) before the save in progress
_last = None        # the last (document, modified) reported
_request = None     # the id of the host's save request while it runs
_observer = None
_timer = None


def _emit(**event):
    with open(EVENTS, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")


class _Observer:
    def slotFinishSaveDocument(self, doc, path):
        # saveCopy() -- autosave, every exporter that stages a copy -- signals as well. Only
        # a write to the document's own file is the user saving.
        if path != doc.FileName:
            return
        before = _files.get(doc.Name, ("", doc.Label))
        _files[doc.Name] = (doc.FileName, doc.Label)
        _emit(event="saved", document=doc.Name, path=path, before=before, id=_request)

    def slotDeletedDocument(self, doc):
        _files.pop(doc.Name, None)


def _tick():
    """Report a change of the active document's modified flag: the * in its tab."""
    global _last
    for name, doc in App.listDocuments().items():
        _files[name] = (doc.FileName, doc.Label)
    gui = Gui.ActiveDocument
    state = (gui.Document.Name, bool(gui.Modified)) if gui else (None, False)
    if state != _last:
        # Nothing open and nothing reported yet is the state a host starts from anyway.
        if _last is not None or state[0]:
            _emit(event="dirty", document=state[0], dirty=state[1])
        _last = state


def save(request=None):
    """Save the active document without asking anything; returns its file name."""
    global _request
    doc = App.ActiveDocument
    if doc is None:
        raise RuntimeError("no document is open")
    _request = request
    saver = getattr(App, "_fcweb_saver", None)      # the page's own delivery: not for the host's save
    if saver:
        saver.quiet = True
    try:
        if doc.FileName:
            doc.save()
        else:
            os.makedirs(STAGING, exist_ok=True)
            stem = "".join(c for c in doc.Label if c.isalnum() or c in "-_ ").strip()
            doc.saveAs(os.path.join(STAGING, (stem or "document") + ".FCStd"))
    finally:
        _request = None
        if saver:
            saver.quiet = False
    # App.Document.save() leaves the flag to its caller, as Gui::Document::save() is on desktop.
    Gui.getDocument(doc.Name).Modified = False
    _tick()
    return os.path.basename(doc.FileName)


def undo_save_as(name, path, label):
    """The user cancelled Save As after the document had already moved to the staged file."""
    doc = App.getDocument(name)
    doc.FileName = path
    doc.Label = label
    Gui.getDocument(name).Modified = True
    _tick()


def install():
    global _observer, _timer
    if _observer:
        return
    from PySide6 import QtCore
    _observer = _Observer()
    App.addDocumentObserver(_observer)
    _timer = QtCore.QTimer()
    _timer.timeout.connect(_tick)
    _timer.start(500)
    _tick()
