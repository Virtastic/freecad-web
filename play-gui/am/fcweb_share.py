# SPDX-License-Identifier: LGPL-2.1-or-later
# Copyright (c) Virtastic
"""Shared sessions: the half that runs inside FreeCAD.

Loaded as an overlay from /fcweb-am at boot (see the AM_MODULES loader in freecad-gui.html).
Nothing here talks to the network -- that is the page's job. This module:

  * registers the "Sharing" preferences page and three Edit-menu commands,
  * pins ONE document and publishes it through the session's own save path
    (saveCopy into /tmp, never the autosave dir, never save()/saveAs()),
  * snapshots the environment (user.cfg, macros, add-on manifest) with the sharing group
    REDACTED, so the admin key and MCP URL never ride in the bundle every viewer downloads,
  * enforces read-only for non-holders with property statuses it can restore exactly,
  * runs the typed MCP tools when the page hands it a command file.

Talking to the page is by files under /tmp (MEMFS, never persisted): the page polls
STATE with FS.readFile on a 2 s interval and writes CTL back. Never a stdout marker for
anything secret -- stdout feeds the page's log ring.

Every entry point the page calls is wrapped: an exception here must never propagate into
fcweb_run_python, where it would look like a hang.
"""
import json
import os
import re
import sys
import time
import hashlib
import traceback

import FreeCAD as App

GROUP = 'User parameter:BaseApp/Preferences/FCWeb/Sharing'
STATE = '/tmp/fcweb_share.json'     # python -> page
CTL = '/tmp/fcweb_share_ctl.json'   # page -> python: {session, role, holder, name}
PWFILE = '/tmp/fcweb_share_pw'      # passwords, handed to the page once, mode 0600
REQ = '/tmp/fcweb_share_req'        # menu commands -> page: share|request|force|release|files
STAGE = '/tmp/_fcsession'           # the session's own save path
MCP = '/tmp/fcmcp'                  # relay command/result files
SETTLE_S = 0.6                      # publish once edits have been still this long
# Why not zero: a burst of edits (or an import) would otherwise be saved on the very
# next tick, and for a 443k-triangle document that save blocks the UI for 1.7-2.6 s
# (measured 2026-09-02, the same reason the autosaver settles). 0.6 s is short enough
# to feel immediate and long enough that a drag is still one publish, not thirty.

_last_state = None
_obs = None
_pin = None
_last_pub_change = 0.0      # staged: do not stage this same change again
_confirmed_change = 0.0     # ...and the page said the server took it
_pub_fail_seen = 0.0
_last_pub_seen = -1         # the page's own count of successful publishes
_env_hash = None
_ro = {}          # doc name -> obj name -> prop name -> original status list
_actions = {}     # our QActions on the Edit menu
_tick_n = 0
_revert_t = 0.0      # advanced whenever a non-holder's edit is noticed
_revert_undone = False   # ...and whether we undid it here, so the page need not re-apply
_was_holder = None


def _log(msg):
    try:
        sys.__stderr__.write('[fcweb] share: %s\n' % msg)
        sys.__stderr__.flush()
    except Exception:
        pass


def _p():
    return App.ParamGet(GROUP)


def _ctl():
    try:
        return json.loads(open(CTL).read())
    except Exception:
        return {}


def _gui():
    try:
        import FreeCADGui as Gui
        return Gui if Gui.getMainWindow() else None
    except Exception:
        return None


# --------------------------------------------------------------------------- observer
class _Observer(object):
    """Notices edits to the pinned document; while guarding, records that a non-holder
    tried to change it. Never mutates the document from inside a callback -- that is
    re-entrant into the C++ document. tick() acts on `tripped` later."""

    def __init__(self):
        self.changed = 0.0
        self.guard = False
        self.tripped = False

    def _touch(self, doc):
        # ANY document the session mirrors, not just the pinned one. Watching only the
        # pinned document meant an edit in another tab never marked the session dirty,
        # so it was never published and the audience never saw it -- measured: a change
        # in a background document had still not arrived a minute later.
        try:
            if doc is None:
                return
            if _mine(doc) or (_pin and doc.Name == _pin):
                self.changed = time.time()
                if self.guard:
                    self.tripped = True
        except Exception:
            pass

    # Opening or creating a document is itself a change worth publishing: a file opened
    # and not yet edited fired none of the object slots, so the session stayed clean and
    # the audience never got the file at all.
    def slotCreatedDocument(self, doc):
        self._touch(doc)

    def slotDeletedDocument(self, doc):
        self._touch(doc)

    def slotFinishRestoreDocument(self, doc):
        self._touch(doc)

    def slotChangedObject(self, obj, prop=None):
        self._touch(getattr(obj, 'Document', None))

    def slotCreatedObject(self, obj):
        self._touch(getattr(obj, 'Document', None))

    def slotDeletedObject(self, obj):
        self._touch(getattr(obj, 'Document', None))

    def slotRecomputedDocument(self, doc):
        self._touch(doc)

    def slotUndoDocument(self, doc):
        self._touch(doc)

    def slotRedoDocument(self, doc):
        self._touch(doc)


# --------------------------------------------------------------------------- pin / publish
def pin(name):
    """Share exactly this document and no other."""
    global _pin
    if name and name in App.listDocuments():
        _pin = name
        _p().SetString('PinnedDocument', name)
        if _obs:
            _obs.changed = time.time()
        _log('session pinned to %s, own observer installed' % name)
        return True
    return False


def _doc():
    return App.listDocuments().get(_pin) if _pin else None


def _safe_name(x):
    return re.sub(r'[^A-Za-z0-9._-]+', '_', str(x)).strip('_') or 'document'


def _mine(d):
    """A document of this user's own: not the copy we detached when control was taken.

    This used to drop anything whose FileName was under /freecad/, to keep FreeCAD's own
    start page out. The start page is not a document at all -- measured on the shipped
    build: with it on screen and nothing else open, App.listDocuments() is empty -- so the
    only thing that rule ever excluded was a BUNDLED EXAMPLE the user had deliberately
    opened. Open one from the Start page, press Start sharing, and the session went up
    holding nothing: "sharing with no document open: nothing to publish". A file someone
    opened is theirs to share, wherever it came from.
    """
    if d is None:
        return False
    if (d.Name or '').startswith('_fcweb_v'):
        return False
    return True


def _my_docs():
    """Every document the audience should see, the active one first."""
    act = App.ActiveDocument
    out = [d for d in App.listDocuments().values() if _mine(d)]
    out.sort(key=lambda d: (act is None or d.Name != act.Name, d.Name))
    return out


def publish(force=False):
    """Stage EVERY open document of this user's, as one zip, for the page to upload.

    The audience watches the whole desk rather than one file: opening a second model
    mid-session otherwise left everyone staring at the first with no way to say so.
    saveCopy, never save(), so sharing still cannot make an unsaved document look saved
    nor redirect Ctrl+S. The zip is STORED because FCStd files are already compressed
    archives, and because the page's reader handles stored entries without inflating.
    """
    global _last_pub_change
    if _obs is None:
        return False
    docs = _my_docs()
    if not docs:
        return False
    if not force:
        if _obs.changed <= _last_pub_change:
            return False
        if time.time() - _obs.changed < SETTLE_S:
            return False
    os.makedirs(STAGE, exist_ok=True)
    g = App.ParamGet('User parameter:BaseApp/Preferences/Document')
    lvl = g.GetInt('CompressionLevel', 3)
    g.SetInt('CompressionLevel', 0)          # same trade the autosaver makes: 3.5x less stall
    staged = []
    try:
        for d in docs:
            fn = _safe_name(d.Label or d.Name) + '.FCStd'
            p = os.path.join(STAGE, fn)
            try:
                d.saveCopy(p)
                staged.append((fn, p))
            except Exception as e:
                _log('could not stage %s: %r' % (d.Name, e))
    finally:
        g.SetInt('CompressionLevel', lvl)
    if not staged:
        return False
    import zipfile
    with zipfile.ZipFile(os.path.join(STAGE, 'doc.FCStd'), 'w', zipfile.ZIP_STORED) as z:
        for fn, p in staged:
            z.write(p, fn)
            try:
                os.unlink(p)
            except Exception:
                pass
    _last_pub_change = _obs.changed if _obs.changed else time.time()
    act = App.ActiveDocument
    open(os.path.join(STAGE, 'doc.pending'), 'w').write(json.dumps(
        {'name': staged[0][0] if len(staged) == 1 else 'session.FCStd', 'bundle': True,
         'docs': [fn for fn, _ in staged],
         'active': _safe_name(act.Label or act.Name) + '.FCStd' if _mine(act) else '',
         't': time.time()}))
    return True



# --------------------------------------------------------------------------- environment
def _redacted_cfg():
    """user.cfg as text, with the whole FCWeb group removed. The group holds the write
    key, the passwords and the MCP URL; publishing it would hand every viewer ownership."""
    import xml.etree.ElementTree as ET
    App.saveParameter()
    path = os.path.join(App.getUserConfigDir(), 'user.cfg')
    tree = ET.parse(path)
    root = tree.getroot()
    stripped = 0
    for parent in root.iter():
        for child in list(parent):
            if child.tag == 'FCParamGroup' and child.get('Name') == 'FCWeb':
                parent.remove(child)
                stripped += 1
    text = ET.tostring(root, encoding='unicode')
    assert 'WriteKey' not in text and 'AgentUrl' not in text, 'redaction failed'
    return text, stripped


def _addons():
    """Installed add-ons as owner/repo from their package.xml repository URL. Anything
    without one is listed by name with repo=None so the page can say it cannot travel."""
    import xml.etree.ElementTree as ET
    out = []
    mod = os.path.join(App.getUserAppDataDir(), 'Mod')
    if not os.path.isdir(mod):
        return out
    for name in sorted(os.listdir(mod)):
        d = os.path.join(mod, name)
        if not os.path.isdir(d):
            continue
        repo, ref = None, 'HEAD'
        try:
            r = ET.parse(os.path.join(d, 'package.xml')).getroot()
            for u in r.iter():
                if u.tag.endswith('url') and u.get('type') == 'repository' and u.text:
                    t = u.text.strip().rstrip('/')
                    if 'github.com/' in t:
                        repo = t.split('github.com/', 1)[1].removesuffix('.git')
                    if u.get('branch'):
                        ref = u.get('branch')
        except Exception:
            pass
        out.append({'name': name, 'repo': repo, 'ref': ref})
    return out


def snapshot_env():
    """Write /tmp/_fcsession/env.json when the environment changed. True when written."""
    global _env_hash
    if not _p().GetBool('IncludeEnv', True):
        env = {'cfg': '', 'macros': {}, 'addons': [], 'provenance': _prov()}
    else:
        cfg, stripped = _redacted_cfg()
        macros = {}
        md = App.getUserMacroDir(True)
        if os.path.isdir(md):
            for f in sorted(os.listdir(md)):
                if f.endswith(('.FCMacro', '.py')) and os.path.getsize(os.path.join(md, f)) < 262144:
                    try:
                        macros[f] = open(os.path.join(md, f), encoding='utf-8', errors='replace').read()
                    except Exception:
                        pass
        env = {'cfg': cfg, 'macros': macros, 'addons': _addons(), 'provenance': _prov()}
        env['provenance']['stripped'] = stripped
    raw = json.dumps(env)
    h = hashlib.sha256(raw.encode()).hexdigest()
    if h == _env_hash:
        return False
    os.makedirs(STAGE, exist_ok=True)
    open(os.path.join(STAGE, 'env.json'), 'w').write(raw)
    _env_hash = h
    _log('env published: FCWeb/Sharing stripped (%s), %d addons, %d macros' % (
        env['provenance'].get('stripped', 0), len(env['addons']), len(env['macros'])))
    return True


def _prov():
    v = App.Version()
    # FreeCAD 1.1 keeps the user's directories under a VERSIONED name
    # (.local/share/FreeCAD/v1-1/Mod, .config/FreeCAD/v1-1). Never hardcode them: ask
    # FreeCAD and send the answer, so the page writes where this build actually reads.
    def rel(path, fallback):
        try:
            return os.path.relpath(path, os.path.expanduser('~')).replace(os.sep, '/').strip('/')
        except Exception:
            return fallback
    mdir = rel(App.getUserMacroDir(True), '.FreeCAD/Macro')
    cdir = rel(App.getUserConfigDir(), '.config/FreeCAD')
    moddir = rel(os.path.join(App.getUserAppDataDir(), 'Mod'), '.local/share/FreeCAD/Mod')
    return {'freecad': '.'.join(str(x) for x in v[:3]), 'build': os.environ.get('FCWEB_BUILD', ''),
            'owner': _p().GetString('DisplayName', ''), 'macro_dir': mdir,
            'cfg_dir': cdir, 'mod_dir': moddir}


# --------------------------------------------------------------------------- read-only
# What a watcher may still do: look. Everything else is greyed out while the document is
# not theirs to change -- undoing an edit after the fact tells someone they were not
# allowed only once they have already done it, which is a worse way to learn.
# The commands that CHANGE the document and are not workbench commands. Everything else
# under Std_ is navigation, windows, selection, preferences, help -- a watcher needs all
# of it, and greying it made the menu bar unusable for the person watching.
_EDIT_STD = set([
    'Std_Delete', 'Std_Cut', 'Std_Paste', 'Std_Undo', 'Std_Redo', 'Std_DuplicateSelection',
    'Std_Placement', 'Std_TransformManip', 'Std_Transform', 'Std_Alignment', 'Std_Edit',
    'Std_ToggleVisibility', 'Std_ToggleSelectability', 'Std_SetAppearance', 'Std_RandomColor',
    'Std_Refresh', 'Std_LinkMake', 'Std_LinkMakeRelative', 'Std_LinkReplace', 'Std_LinkUnlink',
    'Std_LinkImport', 'Std_LinkImportAll', 'Std_GroupCreate',
])
# Ours and FreeCAD's own chrome are never touched.
_KEEP_PREFIXES = ('Std_', 'Fcweb_')
_greyed = []
_greyed_on = False


def _grey_commands(on):
    """Disable, or restore, every action that would change the document.

    Only on a real transition: this walks the whole widget tree, and set_readonly runs on
    every applied version as well as every control change, so repeating the walk made the
    interpreter the slowest thing in the tab.

    What gets greyed: every workbench command (they build and modify geometry) plus the
    handful of Std_ commands that change a document. What does not: menu titles, and
    the rest of Std_ -- view, navigation, selection, windows, preferences, help. An
    allow-list greyed everything it did not recognise, which took the whole menu bar
    with it and left a watcher unable to reach things they need.

    Greying is guidance, not the enforcement: read-only is enforced by the property
    lock in set_readonly and by the observer that undoes an edit made without control.
    A command that slips through this list is caught there."""
    global _greyed, _greyed_on
    if bool(on) == _greyed_on:
        return              # already in this state: do not walk the widget tree again
    Gui = _gui()
    if Gui is None:
        return
    try:
        from PySide6 import QtGui
        mw = Gui.getMainWindow()
        if mw is None:
            return
        if not on:
            for a in _greyed:
                try:
                    a.setEnabled(True)
                except RuntimeError:
                    pass
            _greyed = []
            _greyed_on = False
            return
        fresh = []
        for a in mw.findChildren(QtGui.QAction):
            try:
                name = a.objectName()
                if not name or not a.isEnabled():
                    continue
                if a.menu() is not None:
                    continue        # a menu TITLE: disabling it closes off everything under it
                if name.startswith(_KEEP_PREFIXES) and name not in _EDIT_STD:
                    continue
                a.setEnabled(False)
                fresh.append(a)
            except RuntimeError:
                continue
        _greyed = _greyed + fresh
        _greyed_on = True
        if fresh:
            _log('read-only: %d editing commands greyed out' % len(fresh))
    except Exception as e:
        _log('could not grey the editing commands: %r' % (e,))


def _base_label(x):
    """The published label, with the read-only marker this tab added stripped off."""
    return (x or '').replace(' (read-only)', '')


def apply_files(want, active='', readonly=True, force=False):
    """Open an incoming version WITHOUT tearing down the documents it did not change.

    The page used to close every mirrored document and reopen all of them on every
    version. A watcher therefore saw the whole desk flash on each edit -- three tabs
    rebuilt because one of them changed -- and lost their viewpoint every time, since a
    reopened document comes back with a default camera. The sharer opening a file and
    importing into it produced a stream of those.

    `want` is [[path, label, digest], ...]. A document whose digest is unchanged and is
    still open is left completely alone. One that changed is reopened, and its camera is
    put back, so the watcher keeps looking at what they were looking at.
    """
    Gui = _gui()
    sig = dict(getattr(App, '_fcweb_shared_sig', None) or {})
    open_now = App.listDocuments()
    names, fresh, cams = [], {}, {}
    byname = {}
    for n in (getattr(App, '_fcweb_shared_docs', None) or []):
        d = open_now.get(n)
        if d is not None:
            byname[_base_label(d.Label or n)] = n
            try:
                cams[_base_label(d.Label or n)] = Gui.getDocument(n).ActiveView.getCamera() if Gui else ''
            except Exception:
                cams[_base_label(d.Label or n)] = ''
    keep, reopened = 0, 0
    for item in want:
        path, label = item[0], item[1]
        digest = item[2] if len(item) > 2 else ''
        cur = byname.get(label)
        # `force` is the re-apply that discards an edit made without control. The
        # digest describes the SERVER's bytes, which did not change when a watcher
        # edited their own copy, so trusting it there left the edit in place -- the
        # revert ran, said so in the log, and changed nothing. Measured.
        if cur and not force and digest and sig.get(label) == digest and cur in App.listDocuments():
            names.append(cur)
            fresh[label] = digest
            keep += 1
            continue
        if cur and cur in App.listDocuments():
            try:
                App.closeDocument(cur)
            except Exception as e:
                _log('apply: close %s failed: %r' % (cur, e))
            if cur in App.listDocuments():
                _log('apply: %s did NOT close -- openDocument will hand back the edited copy' % cur)
        try:
            d = App.openDocument(path)
            d.Label = label
            names.append(d.Name)
            fresh[label] = digest
            reopened += 1
            cam = cams.get(label)
            if cam:
                try:
                    Gui.getDocument(d.Name).ActiveView.setCamera(cam)
                except Exception:
                    pass          # no 3D view yet (or headless): the default camera stands
        except Exception as e:
            _log('apply: open %s failed: %r' % (path, e))
    # anything the sharer closed goes away too
    for label, n in byname.items():
        if n not in names and n in App.listDocuments():
            try:
                App.closeDocument(n)
            except Exception as e:
                _log('apply: close %s failed: %r' % (n, e))
    App._fcweb_shared_docs = names
    App._fcweb_shared_sig = fresh
    # Follow the sharer's tab only when it actually MOVED. Re-asserting it on every
    # version yanked a watcher out of the tab they had clicked into.
    if active and active != getattr(App, '_fcweb_shared_active', None):
        n = byname.get(active) or next((x for x in names if (App.listDocuments()[x].Label or '') == active), None)
        if n:
            try:
                App.setActiveDocument(n)
            except Exception:
                pass
        App._fcweb_shared_active = active
    if names:
        pin(names[0])
    set_readonly(bool(readonly))
    _log('apply: %d document(s), %d reopened, %d left alone' % (len(names), reopened, keep))
    return {'names': names, 'reopened': reopened, 'kept': keep}


def set_readonly(on):
    """Lock or unlock every document we are mirroring, and grey out the editing commands.

    Statuses are snapshotted per property before locking and restored exactly on unlock:
    Shape and every computed output are read-only by design and must stay that way."""
    if _obs is None:
        return 0
    n = 0
    changed_before = _obs.changed      # status flips fire the observer; they are not edits
    # Every document of the mirror, not just the pinned one. The page records the set it
    # opened as App._fcweb_shared_docs; those keep their own names (Bracket, Housing),
    # so matching on a name prefix locked the first and left the rest editable.
    mirrored = set(getattr(App, '_fcweb_shared_docs', None) or [])
    if _pin:
        mirrored.add(_pin)
    for d in list(App.listDocuments().values()):
        if d.Name not in mirrored and not (d.Name or '').startswith('_fcweb_v'):
            continue                   # not part of what we are mirroring
        saved = _ro.setdefault(d.Name, {})
        for o in d.Objects:
            props = saved.setdefault(o.Name, {})
            for prop in o.PropertiesList:
                try:
                    if on:
                        if prop not in props:
                            props[prop] = list(o.getPropertyStatus(prop))
                        o.setPropertyStatus(prop, 'ReadOnly')
                        n += 1
                    elif prop in props:
                        if 'ReadOnly' not in props[prop]:
                            o.setPropertyStatus(prop, '-ReadOnly')
                        n += 1
                except Exception:
                    pass
        if not on:
            _ro.pop(d.Name, None)
        try:
            base = d.Label.replace(' (read-only)', '')
            d.Label = base + (' (read-only)' if on else '')
        except Exception:
            pass
    _obs.changed = changed_before
    _obs.guard = bool(on)
    _obs.tripped = False
    _grey_commands(on)
    _log('read-only: %d properties %s, guard observer %s' % (
        n, 'locked, statuses snapshotted' if on else 'restored', 'on' if on else 'off'))
    return n



# --------------------------------------------------------------------------- menu + prefs
class _Cmd(object):
    def __init__(self, text, tip, req):
        self.text, self.tip, self.req = text, tip, req

    def GetResources(self):
        return {'MenuText': self.text, 'ToolTip': self.tip}

    def IsActive(self):
        c = _ctl()
        if self.req == 'share':
            return True
        if self.req == 'files':
            # Always offered: whether THIS site keeps documents is the page's business
            # (it asks the session service), and a disabled entry would need the page to
            # tell us -- so the entry opens and the page says plainly that there are none.
            # An entry that vanished on some sites and not others is worse than one that
            # always explains itself.
            return True
        if not c.get('session') or c.get('ended'):
            return False
        if self.req == 'release':
            return bool(c.get('holder'))
        if c.get('holder'):
            return False
        # Anyone in the session may ASK; the holder decides. TAKING needs an edit token
        # (the editor password) or the owner's own authority -- the same rule as the bar.
        if self.req == 'force':
            return bool(c.get('edit')) or c.get('role') == 'admin'
        return True

    def Activated(self):
        if self.req == 'share':
            try:
                import FreeCADGui as Gui
                Gui.showPreferences('Sharing', 0)
            except Exception as e:
                _log('showPreferences failed: %r' % (e,))
            return
        if self.req == 'files':
            # The browser half owns fetch() and MEMFS, so the panel is built there.
            _req('files')
            return
        _req(self.req)


def _try(fn):
    """Best effort on a widget this page may no longer be allowed to touch."""
    try:
        fn()
    except Exception as e:
        _log('Sharing page widget touch failed: %r' % (e,))


def _guard(fn):
    """Wrap a button handler. Qt swallows an exception raised inside one, so a failing
    button would do nothing and say nothing; this reports it instead."""
    def run(*a, **k):
        try:
            return fn(*a, **k)
        except Exception as e:
            import traceback
            _log('session button failed: %r%s' % (e, traceback.format_exc()[-300:]))
    return run


def _later(fn, secs):
    """Run fn once, secs from now, on Qt's own call stack."""
    try:
        from PySide6 import QtCore
        QtCore.QTimer.singleShot(int(secs * 1000), lambda: _try(fn))
    except Exception as e:
        _log('could not schedule a repaint: %r' % (e,))


def _req(verb):
    """Ask the browser half to do something it alone can (control, the clipboard). The
    page reads and unlinks REQ every 500 ms."""
    try:
        open(REQ, 'w').write(verb)
    except Exception:
        pass


COMMANDS = (
    ('Fcweb_ShareSession', _Cmd('Share Session...', 'Share this document as a live, durable link', 'share')),
    ('Fcweb_RequestControl', _Cmd('Request Control', 'Ask the current editor for control of the shared session', 'request')),
    ('Fcweb_TakeControl', _Cmd('Take Control', 'Take control now; the current editor keeps their unpublished work as a separate document', 'force')),
    ('Fcweb_ServerFiles', _Cmd('Server Files...', 'Open, keep or delete documents on this site\'s server, so you can reopen them later or on another machine', 'files')),
)

_ICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
             '<circle cx="18" cy="32" r="9" fill="#5b8def"/><circle cx="46" cy="16" r="9" fill="#5b8def"/>'
             '<circle cx="46" cy="48" r="9" fill="#5b8def"/>'
             '<path d="M25 28 L39 20 M25 36 L39 44" stroke="#5b8def" stroke-width="5" fill="none"/></svg>')


def ensure_menu():
    """Put our entries on the Edit menu, and put them BACK after a workbench switch,
    which rebuilds the menu bar. Called from tick()."""
    Gui = _gui()
    if Gui is None:
        return False
    try:
        from PySide6 import QtWidgets, QtGui
    except ImportError:
        return False
    mw = Gui.getMainWindow()
    edit = None
    for a in mw.menuBar().actions():
        m = a.menu()
        if m is None:
            continue
        if m.objectName() == 'Edit' or a.text().replace('&', '').strip() == 'Edit':
            edit = m
            break
    if edit is None:
        return False
    present = set(x.objectName() for x in edit.actions())
    if 'Fcweb_ShareSession' in present:
        for name, _ in COMMANDS:
            act = _actions.get(name)
            if act is not None:
                act.setEnabled(dict(COMMANDS)[name].IsActive())
        return True
    sep = edit.addSeparator()
    sep.setObjectName('Fcweb_Sep')
    for name, cmd in COMMANDS:
        act = QtGui.QAction(cmd.text, mw)
        act.setObjectName(name)
        act.setToolTip(cmd.tip)
        act.triggered.connect(lambda checked=False, n=name: Gui.runCommand(n))
        act.setEnabled(cmd.IsActive())
        edit.addAction(act)
        _actions[name] = act
    _log('Edit menu: Share Session, Request Control, Take Control, Server Files installed')
    return True


# Pending "clear this password" clicks, module level because exactly one Preferences
# dialog exists at a time.
_touched = {}


def _ago(t):
    d = int(time.time() - float(t or 0))
    if not t or d < 0:
        return ''
    if d < 60:
        return 'just now'
    if d < 3600:
        return '%d min ago' % (d // 60)
    if d < 86400:
        return '%d h ago' % (d // 3600)
    return '%d days ago' % (d // 86400)


def _paint(f):
    """Show the session as it stands, on the widgets this page owns.

    Called when the page opens and from its own button handlers -- never from tick(). A
    Python preference page's widgets can only be touched from Qt's own call stack here:
    reached from the browser half's timer while the modal dialog is up, shiboken reports
    "Internal C++ object already deleted" for widgets that are plainly still on screen.
    So this page shows the state it opened with, its buttons act at once, and everything
    live -- who is editing, how many are watching, lost contact -- belongs to the session
    bar and the toasts, which are HTML and always current."""
    c = _ctl()
    p = _p()
    enabled = p.GetBool('Enabled', False)
    sharing = bool(c.get('session')) and not c.get('ended')
    if c.get('unavailable'):
        st = 'Sharing is not available on this site: the session service is not running.'
    elif sharing:
        st = 'Sharing %s' % (c.get('doc') or p.GetString('PinnedDocument', '') or 'the active document')
        st += ' \u00b7 %d watching' % int(c.get('watching') or 0)
        if c.get('t'):
            st += ' \u00b7 last updated ' + _ago(c['t'])
        if not c.get('contact', True):
            st += ' \u00b7 lost contact (%s), retrying' % (c.get('lastErr') or 'network')
    elif enabled:
        st = 'Starting\u2026'
    else:
        st = 'Not shared'
    f.lStatus.setText(st)
    f.btnStart.setEnabled(not enabled and not c.get('unavailable'))
    f.btnStop.setEnabled(bool(enabled))
    link = c.get('link') or ''
    f.leLink.setText(link)
    f.btnCopyLink.setEnabled(bool(link))
    if not sharing:
        f.lEditor.setText('-')
    elif c.get('holder'):
        f.lEditor.setText('You')
    elif c.get('holderName'):
        f.lEditor.setText('%s is editing' % c['holderName'])
    else:
        f.lEditor.setText('Nobody. The next request is granted at once')
    hp = c.get('has_pw') or {}
    for which, lab, btn in (('viewer', f.lVpwState, f.btnClearVpw), ('editor', f.lEpwState, f.btnClearEpw)):
        if _touched.get('clear_' + which):
            lab.setText('will be cleared')
            btn.setEnabled(False)
        else:
            lab.setText('set \u2713' if hp.get(which) else 'not set')
            btn.setEnabled(bool(hp.get(which)))
    exp = int(c.get('expires') or p.GetInt('Expires', 0) or 0)
    f.lExpires.setText(('expires ' + time.strftime('%Y-%m-%d', time.localtime(exp))) if exp else 'never')


def _paint_mcp(f):
    """The MCP page. Painted when it opens, and after each button."""
    p = _p()
    c = _ctl()
    on = p.GetBool('AllowAgent', False)
    sharing = bool(c.get('session')) and not c.get('ended')
    url = p.GetString('AgentUrl', '') or (c.get('agentUrl') or '')
    arming = p.GetBool('AgentArm', False)
    if not sharing and (on or arming):
        st = 'Starting a session for the assistant\u2026'
    elif not sharing:
        st = 'Off. Starting the assistant will start a session for it to attach to.'
    elif on and url:
        st = 'On. Paste the link into your AI client. This tab must stay open.'
    elif arming:
        st = 'Starting the endpoint\u2026'
    else:
        st = 'Off'
    on = bool(on and (url or arming))
    f.lMcpStatus.setText(st)
    # Not gated on `sharing`: the button starts a session itself when there is none.
    f.btnMcpStart.setEnabled(not on and not c.get('unavailable'))
    f.btnMcpStop.setEnabled(bool(on))
    f.leAgentUrl.setText(url)
    f.btnCopyMcp.setEnabled(bool(url))
    _try(lambda: f.btnCliClaude.setEnabled(bool(url)))
    _try(lambda: f.btnCliCodex.setEnabled(bool(url)))
    f.btnRegen.setEnabled(bool(url))


class FcwebSharingPage(object):
    """Edit > Preferences > Sharing. FreeCAD instantiates this with no arguments each time
    the dialog opens, shows `form`, and calls loadSettings()/saveSettings() around it.

    The buttons act at once -- Start, Stop, Copy, Regenerate, the AI toggle -- because a
    link you cannot get until you press OK is not a feature. Typed fields (name, passwords,
    expiry, include-environment) apply on OK, or when you press Start."""

    def __init__(self):
        import FreeCADGui as Gui
        self.form = Gui.PySideUic.loadUi('/fcweb-am/fcweb_share.ui')
        f = self.form
        f.btnStart.clicked.connect(self._start)
        f.btnRefresh.clicked.connect(self._repaint)
        f.btnStop.clicked.connect(self._stop)
        f.btnCopyLink.clicked.connect(lambda: _req('copy:link'))
        f.btnClearVpw.clicked.connect(lambda: self._clear('viewer'))
        f.btnClearEpw.clicked.connect(lambda: self._clear('editor'))
        f.cbExpiry.currentIndexChanged.connect(lambda i: _touched.__setitem__('expiry', i))

    # ---- FreeCAD's contract
    def loadSettings(self):
        p = _p()
        f = self.form
        _touched.clear()
        f.leName.setText(p.GetString('DisplayName', ''))
        f.cbEnv.setChecked(p.GetBool('IncludeEnv', True))
        f.cbExpiry.blockSignals(True)
        f.cbExpiry.setCurrentIndex(max(0, min(3, p.GetInt('ExpiryChoice', 0))))
        f.cbExpiry.blockSignals(False)
        f.leViewerPw.clear()
        f.leEditorPw.clear()
        try:
            _paint(f)
        except Exception as e:
            _log('Sharing page paint failed: %r' % (e,))

    def saveSettings(self):
        self._apply()

    # ---- what the buttons do
    def _apply(self):
        """Write the typed fields. Passwords go to PWFILE only when set or cleared; an
        untouched field sends nothing, so setting one never clears the other."""
        p = _p()
        f = self.form
        p.SetString('DisplayName', f.leName.text().strip())
        p.SetBool('IncludeEnv', f.cbEnv.isChecked())
        if 'expiry' in _touched:
            choice = int(_touched['expiry'])
            days = [0, 7, 30, 90][choice] if 0 <= choice < 4 else 0
            # absolute, fixed now: the page re-sends it only when it differs from the
            # server's, so a reload never restarts the countdown. ponytail: SetInt is 32-bit.
            p.SetInt('Expires', int(time.time()) + days * 86400 if days else 0)
            p.SetInt('ExpiryChoice', choice)
        pw = {}
        for which, le in (('viewer', f.leViewerPw), ('editor', f.leEditorPw)):
            if le.text():
                pw[which] = le.text()
            elif _touched.get('clear_' + which):
                pw[which] = ''
        if pw:
            fd = os.open(PWFILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.write(fd, json.dumps(pw).encode())
            os.close(fd)
            f.leViewerPw.clear()
            f.leEditorPw.clear()
        _touched.clear()
        App.saveParameter()

    def _repaint(self):
        _try(lambda: _paint(self.form))

    def _start(self):
        # The work first, then the cosmetics. Touching a widget can raise here (shiboken
        # invalidates this page's wrappers once the dialog is up), and a failed label
        # update must never stop the session from starting or the dialog from closing.
        self._apply()
        _p().SetBool('Enabled', True)
        App.saveParameter()
        _try(lambda: self.form.lStatus.setText('Starting\u2026'))
        _try(lambda: self.form.btnStart.setEnabled(False))
        # The dialog stays open. It cannot repaint on a timer -- FreeCAD rebuilds a Python
        # page's widgets and shiboken then reports the ones we hold as deleted (measured) --
        # so it repaints after each action, and on Refresh.
        _later(self._repaint, 2.5)

    def _stop(self):
        _p().SetBool('Enabled', False)
        App.saveParameter()
        _later(self._repaint, 2.0)
        self.form.lStatus.setText('Not shared')
        self.form.btnStop.setEnabled(False)
        self.form.btnStart.setEnabled(True)
        self.form.leLink.setText('')
        self.form.btnCopyLink.setEnabled(False)

    def _clear(self, which):
        _touched['clear_' + which] = True
        le, lab = ((self.form.leViewerPw, self.form.lVpwState) if which == 'viewer'
                   else (self.form.leEditorPw, self.form.lEpwState))
        le.clear()
        lab.setText('will be cleared')



class FcwebMcpPage(object):
    """Edit > Preferences > Sharing > MCP.

    Enabling the assistant is its own button, deliberately: letting people watch a document
    and letting an AI drive it are different decisions, and neither should happen as a side
    effect of the other. It attaches to a live session, so the button waits for one."""

    def __init__(self):
        import FreeCADGui as Gui
        self.form = Gui.PySideUic.loadUi('/fcweb-am/fcweb_share_mcp.ui')
        f = self.form
        f.btnMcpStart.clicked.connect(self._enable)
        f.btnMcpStop.clicked.connect(self._disable)
        f.btnMcpRefresh.clicked.connect(self._repaint)
        f.btnCopyMcp.clicked.connect(lambda: _req('copy:mcp'))
        f.btnCliClaude.clicked.connect(lambda: _req('copy:cli-claude'))
        f.btnCliCodex.clicked.connect(lambda: _req('copy:cli-codex'))
        f.btnRegen.clicked.connect(self._regen)

    def loadSettings(self):
        self._repaint()

    def saveSettings(self):
        pass          # the buttons already wrote everything, when they were pressed

    def _repaint(self):
        _try(lambda: _paint_mcp(self.form))

    def _enable(self):
        p = _p()
        p.SetBool('AllowAgent', True)
        p.SetBool('AgentArm', True)      # this press, not a remembered preference
        # The assistant works inside a session, so pressing its own button starts one
        # if there is none. Requiring the General page first meant the only button on
        # this page was greyed out with no way, from here, to ungrey it.
        c = _ctl()
        starting = not (c.get('session') and not c.get('ended'))
        if starting:
            p.SetBool('Enabled', True)
        App.saveParameter()
        _try(lambda: self.form.lMcpStatus.setText(
            'Starting a session for the assistant\u2026' if starting else 'Starting the endpoint\u2026'))
        _later(self._repaint, 2.5)

    def _disable(self):
        p = _p()
        p.SetBool('AllowAgent', False)
        p.SetBool('AgentArm', False)
        App.saveParameter()
        _try(lambda: self.form.leAgentUrl.setText(''))
        _later(self._repaint, 1.5)

    def _regen(self):
        _p().SetBool('RegenerateAgent', True)
        App.saveParameter()
        _try(lambda: self.form.leAgentUrl.setText(''))
        _try(lambda: self.form.lMcpStatus.setText('Making a new link\u2026'))
        _later(self._repaint, 2.5)


# ---------------------------------------------------------------- the session, on screen
# Who is here and what you can do about it, in two places that share one painter: a
# Session PANEL (View > Panels), which we own and can therefore keep up to date from
# tick(), and a Session PAGE in Preferences for people who look there. The panel is the
# live one on purpose -- a Python preference page's widgets are rebuilt by FreeCAD and
# every reference we hold goes stale a moment later (measured), so that copy repaints when
# it opens, after each action, and on Refresh.
def _people_rows(c):
    """(label, client id) for everyone in the session, the holder first."""
    rows = []
    for x in (c.get('people') or []):
        bits = []
        if x.get('holder'):
            bits.append('editing')
        if x.get('asking'):
            bits.append('asking for control')
        if x.get('role') == 'admin':
            bits.append('owner')
        if int(x.get('idle') or 0) > 20:
            bits.append('idle %ds' % int(x['idle']))
        label = x.get('name') or 'Guest'
        if bits:
            label += '  (' + ', '.join(bits) + ')'
        rows.append((label, x.get('id') or ''))
    return rows


def _control_line(c):
    if not c.get('session') or c.get('ended'):
        return 'Not in a session.'
    if c.get('holder'):
        line = 'You are editing.'
    elif c.get('holderName'):
        line = '%s is editing.' % c['holderName']
    else:
        line = 'Nobody is editing. The next request is granted at once.'
    if c.get('pendingName'):
        line += '  %s is asking for control.' % c['pendingName']
    return line


def _session_line(c):
    if c.get('unavailable'):
        return 'Sharing is not available on this site.'
    if not c.get('session'):
        return 'Not shared'
    if c.get('ended'):
        return 'This session has ended.'
    n = len(c.get('people') or [])
    txt = 'Sharing %s' % (c.get('doc') or 'this document')
    txt += ' \u00b7 %d here' % n if n else ''
    if c.get('t'):
        txt += ' \u00b7 last updated ' + _ago(c['t'])
    if not c.get('contact', True):
        txt += ' \u00b7 lost contact (%s), retrying' % (c.get('lastErr') or 'network')
    return txt


def _paint_session(f, selected_id=None):
    """Both copies of the session view. Reads CTL only; never suspends."""
    from PySide6 import QtCore
    c = _ctl()
    live = bool(c.get('session')) and not c.get('ended')
    f.lSessStatus.setText(_session_line(c))
    f.lControl.setText(_control_line(c))
    rows = _people_rows(c)
    lw = f.lwPeople
    want = [r[0] for r in rows]
    have = [lw.item(i).text() for i in range(lw.count())]
    if want != have:
        keep = lw.currentItem().data(QtCore.Qt.UserRole) if lw.currentItem() else selected_id
        lw.clear()
        for label, cid in rows:
            lw.addItem(label)
            lw.item(lw.count() - 1).setData(QtCore.Qt.UserRole, cid)
            if cid and cid == keep:
                lw.setCurrentRow(lw.count() - 1)
    holder, admin = bool(c.get('holder')), c.get('role') == 'admin'
    can_take = bool(c.get('edit')) or admin
    f.btnRequest.setEnabled(live and not holder)
    f.btnTake.setEnabled(live and not holder and can_take)
    f.btnRelease.setEnabled(live and holder)
    f.btnGrant.setEnabled(live and holder and bool(c.get('pendingName')))
    f.btnDeny.setEnabled(live and holder and bool(c.get('pendingName')))
    sel = lw.currentItem()
    sel_id = sel.data(QtCore.Qt.UserRole) if sel else ''
    f.btnKick.setEnabled(bool(live and admin and sel_id and sel_id != c.get('client')))
    f.btnSessCopy.setEnabled(live)
    f.btnSessDownload.setEnabled(bool(c.get('session')))
    f.btnSessStop.setEnabled(bool(live and admin))


def _wire_session(f, after=None):
    """Point one copy of the session view at the browser half. `after` repaints it."""
    from PySide6 import QtCore

    def go(verb):
        _req(verb)
        if after is not None:
            _later(after, 2.0)

    f.btnRequest.clicked.connect(_guard(lambda: go('request')))
    f.btnTake.clicked.connect(_guard(lambda: go('force')))
    f.btnRelease.clicked.connect(_guard(lambda: go('release')))
    f.btnGrant.clicked.connect(_guard(lambda: go('grant')))
    f.btnDeny.clicked.connect(_guard(lambda: go('deny')))
    f.btnSessCopy.clicked.connect(_guard(lambda: _req('copy:link')))
    f.btnSessDownload.clicked.connect(_guard(lambda: _req('download')))
    f.btnSessDiag.clicked.connect(_guard(lambda: _req('diag')))
    f.btnSessStop.clicked.connect(_guard(lambda: go('stop')))

    def kick():
        it = f.lwPeople.currentItem()
        cid = it.data(QtCore.Qt.UserRole) if it else ''
        if cid:
            go('kick:' + cid)

    f.btnKick.clicked.connect(_guard(kick))
    f.lwPeople.currentRowChanged.connect(lambda _i: _try(lambda: _paint_session(f)))
    if after is not None:
        f.btnSessRefresh.clicked.connect(_guard(after))


class FcwebSessionPage(object):
    """Edit > Preferences > Sharing > Session: the same view and the same actions as the
    Session panel, for people who look in Preferences. Repaints when it opens, after each
    action, and on Refresh."""

    def __init__(self):
        import FreeCADGui as Gui
        self.form = Gui.PySideUic.loadUi('/fcweb-am/fcweb_share_session.ui')
        _wire_session(self.form, after=self._repaint)

    def loadSettings(self):
        self._repaint()

    def saveSettings(self):
        pass          # every action here happened when its button was pressed

    def _repaint(self):
        _try(lambda: _paint_session(self.form))


def install():
    """Register the page, the icon and the commands. Idempotent."""
    global _obs
    if _obs is not None:
        return
    Gui = _gui()
    _obs = _Observer()
    App.addDocumentObserver(_obs)
    if Gui is None:
        _log('no GUI; observer only')
        return
    try:
        Gui.addIcon('preferences-sharing', _ICON_SVG, 'SVG')
    except Exception as e:
        _log('addIcon failed: %r' % (e,))
    try:
        Gui.addPreferencePage(FcwebSharingPage, 'Sharing')
        Gui.addPreferencePage(FcwebSessionPage, 'Sharing')
        Gui.addPreferencePage(FcwebMcpPage, 'Sharing')
        _log('sharing preference pages registered: General, Session, MCP')
    except Exception as e:
        _log('sharing page FAILED: %r' % (e,))
    for name, cmd in COMMANDS:
        try:
            Gui.addCommand(name, cmd)
        except Exception as e:
            _log('addCommand %s failed: %r' % (name, e))
    # Put the entries in the menu NOW rather than waiting for the first tick(). The tick is
    # what re-inserts them after a workbench switch rebuilds the menu bar, but it only runs
    # once the autosave loop starts -- which is after the restore gate, several seconds into
    # boot. Reported on 2026-10-01 as the entries not appearing until something was saved.
    #
    # _later(), NOT a direct call. install() is reached through py() from the browser half,
    # so this runs on the wasm stack, and touching Qt widgets from there is what this file
    # already has a measured scar for: a modal opened from such a callback crashed the tab
    # outright (2026-09-03), and shiboken reports "Internal C++ object already deleted" for
    # widgets reached off Qt's own call stack. Calling ensure_menu() here directly was tried
    # and took the engine down with it -- 2026-10-01, reported as "FreeCAD stopped
    # unexpectedly" on every reload. The delay is deliberate: the menu bar is still being
    # built at this point in boot, and _try() swallows any refusal so a failure here costs
    # the menu entry, never the tab.
    try:
        _later(ensure_menu, 0.5)
    except Exception as e:
        _log('could not schedule ensure_menu: %r' % (e,))
    pinned = _p().GetString('PinnedDocument', '')
    if pinned:
        pin(pinned)


# --------------------------------------------------------------------------- tick
def _camera():
    Gui = _gui()
    try:
        return Gui.ActiveDocument.ActiveView.getCamera() if Gui and Gui.ActiveDocument else ''
    except Exception:
        return ''


def tick():
    """Called from the page's 1.5 s autosave tick. Everything the page needs to know goes
    into STATE, written only when it changes. Passwords never enter the parameter tree:
    the Sharing page hands them to the browser half through PWFILE (mode 0600), because
    user.cfg is a file the session publishes."""
    global _last_state, _tick_n, _pin
    _tick_n += 1
    try:
        p = _p()
        c = _ctl()
        enabled = p.GetBool('Enabled', False)
        # The session follows the document you are WORKING ON. Pinning the first one and
        # keeping it meant opening another file left everyone watching the old one with
        # no way to say so. Only the holder re-pins -- a viewer clicking around their own
        # copy must not redirect the session.
        if enabled or c.get('session'):
            d = App.ActiveDocument
            # Same rule as _mine(), and it has to stay the same rule: publishing an
            # example while refusing to pin it would share a document nobody is watching.
            mine = _mine(d)
            if mine and _pin != d.Name and (not _pin or c.get('holder') or not c.get('session')):
                if _pin:
                    _log('session follows the active document: %s -> %s' % (_pin, d.Name))
                    set_readonly(False)          # let go of the one we are leaving
                    globals()['_last_pub_change'] = 0.0
                    globals()['_confirmed_change'] = 0.0
                pin(d.Name)
        # Read-only is reconciled HERE, every tick, from what the page says about control.
        # A page-initiated set_readonly() can be dropped while the interpreter is busy; a
        # state the interpreter re-derives itself cannot stay wrong for more than one tick.
        if _pin and _obs is not None and (enabled or c.get('session')):
            # ...and when the session ENDS, everything comes back. The documents stay as
            # the watcher's own copy, so leaving them locked with every editing command
            # greyed would hand someone a frozen FreeCAD once the sharer stopped.
            want = not bool(c.get('holder')) and not c.get('ended')
            if _obs.guard != want:
                set_readonly(want)
        # An upload the server refused (409 not_holder is the usual one) means the work
        # is still only in this tab. publish() advances _last_pub_change when it STAGES,
        # so without this the change looks published, and losing control then dropped it
        # rather than detaching it as '<Name> (my changes)'.
        global _pub_fail_seen, _last_pub_seen
        lp = p.GetInt('LastPublished', 0)
        if lp != _last_pub_seen:
            # the page writes LastPublished only after a PUT came back 200
            _last_pub_seen = lp
            globals()['_confirmed_change'] = _last_pub_change
        if c.get('pub_fail_t') and c['pub_fail_t'] != _pub_fail_seen:
            _pub_fail_seen = c['pub_fail_t']
            globals()['_last_pub_change'] = 0.0
            _log('publish was refused: the change is unpublished again')
        if _tick_n % 2 == 0:
            ensure_menu()
        staged = False
        # A joiner who took control publishes too: their ephemeral home has the sharing group
        # stripped (redaction), so 'Enabled' is false there; the page's CTL says it is a session.
        # NOT gated on _pin: the pin is only 'which document has focus', and a session
        # whose owner sat on the Start page published NOTHING -- every session on the live
        # server was at v0 and every visitor saw an empty FreeCAD. publish() decides for
        # itself, from _my_docs().
        if (enabled or c.get('session')) and c.get('holder'):
            staged = publish()
            if c.get('role') == 'admin' and (_env_hash is None or _tick_n % 20 == 0):
                snapshot_env()          # right away on first enable, then every ~30 s
        global _revert_t, _revert_undone, _was_holder
        if _obs is not None and _obs.tripped and not c.get('holder'):
            _obs.tripped = False
            _revert_t = time.time()
            # Undo it here, at a safe point, rather than having the page re-open the
            # document: reopening tears down the 3D view, and doing that while Qt is
            # delivering the very click that caused the edit crashed the tab
            # (QWasmScreen::element, memory access out of bounds). FreeCAD's own undo
            # puts a deleted object back without touching the view at all.
            _revert_undone = False
            d = _doc()
            if d is not None:
                try:
                    if int(getattr(d, 'UndoCount', 0) or 0) > 0:
                        # The guard comes OFF for the duration. Our own undo fires the
                        # observer exactly like an edit does, so leaving it on marked the
                        # session dirty again, which undid again, for ever: the interpreter
                        # never came back and the whole tab stopped answering (measured --
                        # the control gate sat 2700 s with no progress).
                        before, guard = _obs.changed, _obs.guard
                        _obs.guard = False
                        try:
                            d.undo()
                            d.recompute()
                        finally:
                            _obs.guard = guard
                            _obs.changed = before
                            _obs.tripped = False
                        _revert_undone = True
                        _log('read-only: undid an edit made without control')
                except Exception as e:
                    _log('undo after a read-only edit failed: %r' % (e,))
        # Losing control with unpublished work: keep it as a separate document, here, where
        # it cannot be dropped by a busy interpreter. The page only tells the person.
        holder_now = bool(c.get('holder'))
        if _was_holder and not holder_now and _pin and unpublished():
            d = _doc()
            if d is not None:
                try:
                    d.Label = d.Label.replace(' (read-only)', '') + ' (my changes)'
                    App._fcweb_shared_doc = None
                    _log('detached as "%s"' % d.Label)
                except Exception as e:
                    _log('detach failed: %r' % (e,))
                _pin = None
        _was_holder = holder_now
        st = {
            'enabled': enabled, 'pinned': _pin, 'name': p.GetString('DisplayName', ''),
            'include_env': p.GetBool('IncludeEnv', True), 'agent': p.GetBool('AllowAgent', False),
            'regen_agent': p.GetBool('RegenerateAgent', False),
            # A one-shot request, set only by the Enable button. AllowAgent alone is a
            # SAVED preference, and arming on that meant starting a share re-opened the
            # endpoint from a box someone ticked days ago, announced by a toast they did
            # not ask for.
            'agent_arm': p.GetBool('AgentArm', False),
            'expires': p.GetInt('Expires', 0), 'session': p.GetString('SessionId', ''),
            'key': p.GetString('WriteKey', ''), 'agent_url': p.GetString('AgentUrl', ''),
            'pw_pending': os.path.exists(PWFILE), 'staged': staged, 'revert_t': _revert_t,
            'revert_undone': _revert_undone,
            'cam': _camera(), 'docs': sorted(App.listDocuments().keys()),
            'mine': len(_my_docs()),          # 0 => the audience has nothing to open
            'active': App.ActiveDocument.Name if App.ActiveDocument else None,
            'obs_changed': _obs.changed if _obs else None, 'last_pub': _last_pub_change,
            'guard': bool(_obs and _obs.guard), 'tick': _tick_n,
            'last_published': p.GetInt('LastPublished', 0),
        }
        if st != _last_state:
            _last_state = dict(st)
            open(STATE, 'w').write(json.dumps(st))
        if st['regen_agent']:
            p.SetBool('RegenerateAgent', False)
    except Exception:
        _log('tick failed: ' + traceback.format_exc().splitlines()[-1])


def set_param(key, value):
    """The page writes back ids and links so the preferences page can show them."""
    p = _p()
    if isinstance(value, bool):
        p.SetBool(key, value)
    elif isinstance(value, int):
        p.SetInt(key, value)
    else:
        p.SetString(key, str(value))
    try:
        App.saveParameter()
    except Exception:
        pass


# --------------------------------------------------------------------------- MCP tools
def _o(d, name):
    o = d.getObject(name)
    if o is None:
        hits = d.getObjectsByLabel(name)
        o = hits[0] if hits else None
    if o is None:
        raise KeyError('no object named or labelled %r' % (name,))
    return o


def _pval(o, prop):
    v = getattr(o, prop)
    try:
        json.dumps(v)
        return v
    except Exception:
        return str(v)


def _shape_info(o):
    s = getattr(o, 'Shape', None)
    if s is None or s.isNull():
        return {'has_shape': False}
    bb = s.BoundBox
    return {'has_shape': True, 'valid': s.isValid(), 'volume': s.Volume, 'area': s.Area,
            'bbox': [bb.XMin, bb.YMin, bb.ZMin, bb.XMax, bb.YMax, bb.ZMax],
            'center_of_mass': list(s.CenterOfMass) if hasattr(s, 'CenterOfMass') else None,
            'faces': len(s.Faces), 'edges': len(s.Edges), 'vertexes': len(s.Vertexes),
            'type': s.ShapeType}


def unpublished():
    """True when this tab holds changes the SERVER has not taken.

    Staging is not publishing. publish() advances _last_pub_change as soon as it writes the
    bytes out for the page to upload, which is what stops it staging the same change every
    tick -- but the upload can still be refused, and 409 not_holder is the normal way to
    lose a race with someone taking control. Deciding on the staged mark meant work that
    never reached anyone looked safe at exactly the moment it was about to be discarded."""
    return bool(_obs and _obs.changed > _confirmed_change)


# Tools that need a document. Without one they would raise AttributeError deep inside;
# the AI gets a code and a hint instead, from one place.
NEEDS_DOC = {'get_object', 'find', 'shape_info', 'add_object', 'set_property', 'set_expression',
             'call', 'delete_object', 'undo', 'redo', 'selection_set', 'export', 'recompute'}


class ToolError(Exception):
    def __init__(self, code, hint):
        Exception.__init__(self, hint)
        self.code, self.hint = code, hint


def _scene_objects(d):
    """What "export everything" means for a mesh file: what the 3D view shows, each solid once.

    Every object of the document would write a Body AND each feature inside it (so a pocket
    comes out filled by the pad it was cut from), and a boolean's hidden operands. A child of
    a Body or Part is reached through its container.
    """
    return [o for o in d.Objects if o.Visibility and not o.getParentGeoFeatureGroup()]


def _leaf_subs(o):
    """Sub-object paths of the visible leaves under `o`; [''] when it is a leaf itself.

    expandSubObjectNames() in desktop's src/Mod/Mesh/App/Exporter.cpp. A container's own
    Shape is no substitute: it leaves out the meshes inside.
    """
    subs = o.getSubObjects()
    if not subs:
        return ['']
    out = []
    for sub in subs:
        vis = o.isElementVisible(sub)
        if vis == 0:
            continue
        child = o.getSubObject(sub, retType=1)
        if child is None or (vis < 0 and not child.Visibility):
            continue
        out += [sub + s for s in _leaf_subs(child.getLinkedObject(True))]
    return out


def _add_facets(mesh, o, linear, angular):
    """Append everything meshable in `o` to `mesh`, placed where it is; the facet count added.

    Mesh.addMesh() ignores placements and a link hands out its target's Mesh unmoved, so
    each leaf is taken in its own coordinates and moved by the matrix of its path.
    """
    import Mesh
    import MeshPart
    before = mesh.CountFacets
    for sub in _leaf_subs(o):
        leaf = o.getSubObject(sub, retType=1).getLinkedObject(True)
        if leaf.isDerivedFrom('Mesh::Feature'):
            part = Mesh.Mesh(leaf.Mesh)
            part.Placement = App.Placement()
        else:
            shape = leaf.getSubObject('', transform=False)
            if not getattr(shape, 'Faces', None):
                continue
            part = MeshPart.meshFromShape(Shape=shape, LinearDeflection=linear,
                                          AngularDeflection=angular, Relative=False)
        part.transform(o.getSubObject(sub, retType=6))
        mesh.addMesh(part)
    return mesh.CountFacets - before


def _tool(kind, a):
    Gui = _gui()
    d = App.ActiveDocument
    if d is None and kind in NEEDS_DOC:
        raise ToolError('no_document', 'No document is open. Create one first: fc_eval(\'App.newDocument("Part")\'), or fc_open_bytes.')
    if kind == 'eval':
        import io
        import ast
        import contextlib
        buf = io.StringIO()
        code = a.get('code', '')
        ns = {'__name__': '__agent__'}
        # like a REPL: if the last statement is an expression, its value comes back too
        tree = ast.parse(code, '<agent>')
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        value = None
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            exec(compile(tree, '<agent>', 'exec'), ns)
            if last is not None:
                v = eval(compile(ast.Expression(last.value), '<agent>', 'eval'), ns)
                if v is not None:
                    value = repr(v)[:4000]
        return {'out': buf.getvalue()[-16000:], 'value': value}
    if kind == 'document_info':
        if d is None:
            return {'document': None}
        return {'document': d.Name, 'label': d.Label, 'file': d.FileName,
                'unpublished': bool(_obs and _obs.changed > _last_pub_change),
                'objects': len(d.Objects), 'undo': d.UndoCount, 'redo': d.RedoCount,
                'active_workbench': Gui.activeWorkbench().name() if Gui else None,
                'pinned': _pin}
    if kind == 'env_info':
        p = App.ParamGet('User parameter:BaseApp/Preferences/Units')
        return {'addons': _addons(), 'unit_schema': p.GetInt('UserSchema', 0),
                'decimals': p.GetInt('Decimals', 2), 'provenance': _prov(),
                'workbenches': sorted(Gui.listWorkbenches().keys()) if Gui else []}
    if kind == 'tree':
        if d is None:
            return {'objects': []}
        return {'document': d.Name, 'objects': [
            {'name': o.Name, 'label': o.Label, 'type': o.TypeId,
             'parents': [x.Name for x in o.InList], 'children': [x.Name for x in o.OutList],
             'visible': bool(getattr(o, 'Visibility', True)), 'touched': ('Touched' in o.State),
             'valid': 'Invalid' not in o.State} for o in d.Objects]}
    if kind == 'list_objects':
        if d is None:
            return {'objects': []}
        f = (a.get('filter') or '').lower()
        return {'objects': [{'name': o.Name, 'label': o.Label, 'type': o.TypeId} for o in d.Objects
                            if not f or f in o.Name.lower() or f in o.Label.lower() or f in o.TypeId.lower()]}
    if kind == 'get_object':
        o = _o(d, a['name'])
        props = {}
        for pr in o.PropertiesList:
            props[pr] = {'type': o.getTypeIdOfProperty(pr), 'value': _pval(o, pr),
                         'status': list(o.getPropertyStatus(pr))}
            try:
                e = o.getEnumerationsOfProperty(pr)
                if e:
                    props[pr]['choices'] = list(e)
            except Exception:
                pass
        ex = {}
        try:
            ex = {k: v for k, v in o.ExpressionEngine}
        except Exception:
            pass
        return {'name': o.Name, 'label': o.Label, 'type': o.TypeId, 'properties': props,
                'expressions': ex, 'shape': _shape_info(o)}
    if kind == 'find':
        return {'objects': [{'name': o.Name, 'label': o.Label} for o in d.getObjectsByLabel(a['label'])]}
    if kind == 'shape_info':
        return _shape_info(_o(d, a['name']))
    if kind == 'add_object':
        o = d.addObject(a['type'], a.get('name') or a['type'].split('::')[-1])
        return {'name': o.Name, 'label': o.Label}
    if kind == 'set_property':
        o = _o(d, a['name'])
        prop = a['prop']
        if prop not in o.PropertiesList:
            raise KeyError('%s has no property %r' % (o.Name, prop))
        if 'ReadOnly' in o.getPropertyStatus(prop):
            raise PermissionError('%s.%s is read-only' % (o.Name, prop))
        setattr(o, prop, a['value'])
        return {'name': o.Name, 'prop': prop, 'value': _pval(o, prop)}
    if kind == 'set_expression':
        o = _o(d, a['name'])
        o.setExpression(a['prop'], a.get('expr') or None)
        return {'name': o.Name, 'prop': a['prop'], 'expr': a.get('expr')}
    if kind == 'call':
        o = _o(d, a['name'])
        r = getattr(o, a['method'])(*a.get('args', []))
        return {'result': _pval_any(r)}
    if kind == 'delete_object':
        o = _o(d, a['name'])
        n = o.Name
        d.removeObject(n)
        return {'deleted': n}
    if kind == 'recompute':
        n = d.recompute() if d else 0
        errs = [{'name': o.Name, 'error': o.getStatusString()} for o in (d.Objects if d else []) if 'Invalid' in o.State]
        return {'recomputed': n, 'errors': errs}
    if kind == 'undo':
        d.undo()
        return {'undo': d.UndoCount}
    if kind == 'redo':
        d.redo()
        return {'redo': d.RedoCount}
    if kind == 'selection_get':
        out = []
        for so in Gui.Selection.getSelectionEx():
            out.append({'name': so.ObjectName, 'label': so.Object.Label,
                        'sub': list(so.SubElementNames)})
        return {'selection': out}
    if kind == 'selection_set':
        Gui.Selection.clearSelection()
        for it in a.get('items', []):
            o = _o(d, it['name'])
            for sub in it.get('sub') or ['']:
                Gui.Selection.addSelection(o, sub) if sub else Gui.Selection.addSelection(o)
        return {'selected': len(a.get('items', []))}
    if kind == 'selection_clear':
        Gui.Selection.clearSelection()
        return {'selected': 0}
    if kind == 'list_workbenches':
        return {'workbenches': sorted(Gui.listWorkbenches().keys()),
                'active': Gui.activeWorkbench().name()}
    if kind == 'activate_workbench':
        ok = Gui.activateWorkbench(a['name'])
        if not ok:
            raise RuntimeError('activateWorkbench returned False for %r' % a['name'])
        return {'active': Gui.activeWorkbench().name()}
    if kind == 'list_commands':
        names = Gui.listCommands()
        out = []
        for n in names:
            info = {}
            try:
                info = Gui.Command.get(n).getInfo()
            except Exception:
                pass
            out.append({'name': n, 'menu': info.get('menuText', ''), 'tip': info.get('toolTip', '')})
        return {'commands': out, 'count': len(out)}
    if kind == 'run_command':
        Gui.runCommand(a['name'], int(a.get('item', 0)))
        return {'ran': a['name']}
    if kind == 'view_set':
        v = Gui.ActiveDocument.ActiveView
        std = a.get('standard')
        if std:
            getattr(v, 'view' + std.capitalize())()
        elif a.get('camera'):
            v.setCamera(a['camera'])
        return {'camera': v.getCamera()}
    if kind in ('fit_all', 'fit_selection'):
        Gui.SendMsgToActiveView('ViewFit' if kind == 'fit_all' else 'ViewSelection')
        # the camera travels to the watchers through the page's /live, like view_set
        return {'camera': Gui.ActiveDocument.ActiveView.getCamera()}
    if kind == 'console_tail':
        from PySide6 import QtWidgets
        w = Gui.getMainWindow().findChild(QtWidgets.QTextEdit, 'Report view')
        lines = (w.toPlainText() if w else '').splitlines()
        n = int(a.get('n', 50))
        return {'lines': lines[-n:]}
    if kind == 'export':
        import hashlib
        import importlib
        import math
        fmt = (a.get('format') or 'step').lower().lstrip('.')
        objs = [_o(d, n) for n in a.get('objects', [])] or list(d.Objects)
        stem = re.sub(r'[^A-Za-z0-9._-]+', '_', a.get('name') or d.Label or d.Name).strip('_') or 'export'
        name = stem + '.' + fmt
        out = os.path.join(MCP, a['id'] + '.' + fmt)   # a real extension: the writers pick by it
        mod = {'step': 'ImportGui', 'stp': 'ImportGui', 'iges': 'ImportGui', 'igs': 'ImportGui',
               'stl': 'Mesh', '3mf': 'Mesh', 'obj': 'Mesh', 'brep': 'Part', 'fcstd': None}.get(fmt)
        meshed = None
        if fmt == 'fcstd':
            d.saveCopy(out)
        elif mod == 'Mesh':
            import Mesh
            # Tessellate with the caller's deflections: a print-ready mesh is a choice, not
            # Mesh.export's default. Existing meshes keep their own facets.
            ld = float(a.get('linear_deflection') or 0.1)
            deg = float(a.get('angular_deflection') or 0.5)
            named = bool(a.get('objects'))
            if not named:
                objs = _scene_objects(d)
            m = Mesh.Mesh()
            empty = []
            for o in objs:
                if not _add_facets(m, o, ld, math.radians(deg)):
                    empty.append(o.Name)
            # Someone who named an object is told when it is missing from the file. Without
            # names, a sketch or a datum beside the solids is no reason to refuse the export.
            if named and empty:
                raise ToolError('no_geometry', 'Nothing to mesh in %s: no solid, surface or mesh. Export the '
                                'others without it, or use step.' % ', '.join(empty))
            if not m.CountFacets:
                raise ToolError('no_geometry', 'No visible object has a solid, surface or mesh to export. '
                                'Name the objects to export hidden ones.')
            m.write(out)
            meshed = {'facets': m.CountFacets, 'linear_deflection': ld, 'angular_deflection_deg': deg}
        elif mod:
            importlib.import_module(mod).export(objs, out)
        else:
            raise ToolError('bad_format', 'Unsupported format %r; use step, iges, stl, 3mf, obj, brep or fcstd.' % fmt)
        data = open(out, 'rb').read()
        res = {'file': out, 'name': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
               'format': fmt, 'inline': bool(a.get('inline')) or len(data) <= 262144}
        if meshed:
            res['mesh'] = meshed
        return res
    if kind in ('import_bytes', 'open_bytes'):
        src = os.path.join(MCP, a['id'] + '.in')
        name = a.get('name', 'import.' + a.get('format', 'step'))
        dst = os.path.join(MCP, name)
        os.replace(src, dst)
        if kind == 'open_bytes' or name.lower().endswith('.fcstd'):
            nd = App.openDocument(dst)
            return {'document': nd.Name}
        import importlib
        fmt = (a.get('format') or name.rsplit('.', 1)[-1]).lower().lstrip('.')
        mod = {'step': 'ImportGui', 'stp': 'ImportGui', 'iges': 'ImportGui', 'igs': 'ImportGui',
               'stl': 'Mesh', '3mf': 'Mesh', 'obj': 'Mesh', 'brep': 'Part'}.get(fmt)
        if not mod:
            raise ToolError('bad_format', 'Unsupported format %r; use step, iges, stl, 3mf, obj or brep.' % fmt)
        if d is None:
            d = App.newDocument(name.rsplit('.', 1)[0] or 'Import')
        importlib.import_module(mod).insert(dst, d.Name)
        return {'imported': name, 'objects': len(d.Objects)}
    if kind == 'screenshot':
        return {'screenshot': a.get('region', 'viewport'), 'max_px': int(a.get('max_px', 1280))}
    raise KeyError('unknown tool %r' % kind)


def _pval_any(v):
    try:
        json.dumps(v)
        return v
    except Exception:
        return str(v)


MUTATING = {'eval', 'add_object', 'set_property', 'set_expression', 'call', 'delete_object',
            'recompute', 'undo', 'redo', 'run_command', 'import_bytes', 'open_bytes'}


def run_agent(cid):
    """Run one relay command from /tmp/fcmcp/<cid>.json; write <cid>.result.json.
    Output is captured, never printed: stdout feeds the page's log ring."""
    res = {'id': cid, 'ok': False}
    try:
        cmd = json.loads(open(os.path.join(MCP, cid + '.json')).read())
        kind, args = cmd.get('kind'), dict(cmd.get('args') or {})
        args['id'] = cid
        c = _ctl()
        if kind in MUTATING and not c.get('holder'):
            res.update(code='not_holder',
                       hint='Request control first: fc_control_request(), then retry.')
        else:
            if _obs is not None and kind in MUTATING and _obs.guard:
                # CTL says this tab holds control but the tick has not unlocked yet (an
                # agent edit can land within a tick of taking control): reconcile now.
                set_readonly(False)
            out = _tool(kind, args)
            res.update(ok=True, result=out, mutating=kind in MUTATING)
            if kind in MUTATING and _obs is not None:
                _obs.changed = time.time()
    except Exception as e:
        tb = traceback.format_exc()
        res.update(code=getattr(e, 'code', res.get('code', 'tool_error')), error=str(e)[:2000], trace=tb[-4000:],
                   hint=getattr(e, 'hint', res.get('hint', 'Read the error; fc_console_tail() shows FreeCAD\'s own report.')))
    try:
        open(os.path.join(MCP, cid + '.result.json'), 'w').write(json.dumps(res))
    except Exception:
        pass
    return res
