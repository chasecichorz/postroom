"""Application entry point: menus, keyboard shortcuts, startup."""
from __future__ import annotations

import logging
import os
import sys

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, Gtk  # noqa: E402

from .config import APP_ID, APP_NAME, Config, cache_dir, config_dir  # noqa: E402
from .drafts import DraftStore
from .store import Store  # noqa: E402
from .ui.common import install_css, standalone_window  # noqa: E402

ACCELS = {
    "win.compose": ["<Control>n"],
    "win.search": ["<Control>f"],
    "win.reply": ["<Control>r"],
    "win.reply-all": ["<Control><Shift>r"],
    "win.forward": ["<Control><Shift>f"],
    "win.delete": ["Delete", "KP_Delete"],
    "win.archive": ["<Control><Shift>m"],
    "win.mark-read": ["<Control>q"],
    "win.mark-unread": ["<Control>u"],
    "win.refresh": ["F5"],
    "win.next-unread": ["<Alt>Down"],
    "win.prev-unread": ["<Alt>Up"],
    "win.links": ["<Control><Shift>o"],
    "win.prefer-html": ["<Control><Shift>h"],
    "win.open-in-browser": ["<Control><Shift>b"],
    "win.shortcuts": ["F1"],
    "win.next-pane": ["F6"],
    "win.prev-pane": ["<Shift>F6"],
    "win.focus-accounts": ["<Control>1"],
    "win.focus-folders": ["<Control>2"],
    "win.focus-messages": ["<Control>3"],
    "win.focus-status": ["<Control>9"],
    "win.focus-attachments": ["<Alt>a"],
    "win.go-inbox": ["<Alt>i"],
}


def _menu(sections):
    menu = Gio.Menu()
    for section in sections:
        sec = Gio.Menu()
        for label, action in section:
            sec.append(label, action)
        menu.append_section(None, sec)
    return menu


MESSAGE_SECTIONS = [
    [("_Reply", "win.reply"), ("Reply _All", "win.reply-all"), ("_Forward", "win.forward")],
    [("_Delete", "win.delete"), ("Arc_hive", "win.archive"), ("_Move to Folder…", "win.move")],
    [("Mark as R_ead", "win.mark-read"), ("Mark as _Unread", "win.mark-unread"),
     ("_Star or Unstar  (K)", "win.toggle-star")],
    [("_Links in Message…", "win.links"), ("Open in Web _Browser", "win.open-in-browser")],
]


def message_link(uri: str):
    """(account id, folder, uid, uidvalidity or None) from a postroom:open link
    (background.open_uri), or None."""
    from urllib.parse import parse_qs, urlsplit
    parts = urlsplit(uri)
    # GIO may hand it over as postroom:///open?...
    if parts.scheme.lower() != "postroom" or parts.path.strip("/") != "open":
        return None
    q = parse_qs(parts.query)
    try:
        uv = q.get("uidvalidity")
        return (q["account"][0], q.get("folder", ["INBOX"])[0], int(q["uid"][0]),
                int(uv[0]) if uv else None)
    except (KeyError, IndexError, ValueError):
        return None


class PostroomApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.window = None
        self.cfg = Config.load()
        self.store = Store(cache_dir() / "cache.db")
        self.drafts = DraftStore(config_dir() / "drafts.db")

    def do_startup(self):
        Gtk.Application.do_startup(self)
        install_css()
        for action, accels in ACCELS.items():
            self.set_accels_for_action(action, accels)
        for name, fn in (("quit", self._quit), ("about", self._about)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, fn=fn: fn())
            self.add_action(a)

        self.message_menu_model = _menu(MESSAGE_SECTIONS)
        bar = Gio.Menu()
        bar.append_submenu("_File", _menu([
            [("_New Message", "win.compose"), ("_Saved Drafts…", "win.saved-drafts"),
             ("_Local Sent Copies…", "win.local-sent")],
            [("_Add Account…", "win.add-account"), ("_Edit Account…", "win.edit-account"),
             ("_Remove Account…", "win.remove-account")],
            [("Update _Contacts from Google", "win.update-contacts")],
            [("_Quit", "app.quit")]]))
        bar.append_submenu("_Message", _menu(MESSAGE_SECTIONS))
        view = _menu([
            [("_Check for Mail", "win.refresh"), ("_Load Older Messages", "win.load-older")],
            [("_Find Messages…", "win.search"), ("Clear S_earch", "win.clear-search")],
            [("_Group into Conversations", "win.conversations"),
             ("Read the Formatted _Version", "win.prefer-html")],
            [("Play a Sou_nd for New Mail", "win.new-mail-sound"),
             ("Sa_y Who New Mail Is From", "win.new-mail-announce")],
            [("Next _Unread Message", "win.next-unread"),
             ("_Previous Unread Message", "win.prev-unread")],
            [("Go to _Inbox", "win.go-inbox"), ("Go to _Accounts", "win.focus-accounts"), ("Go to F_olders", "win.focus-folders"),
             ("Go to _Messages", "win.focus-messages"), ("Go to Attac_hments", "win.focus-attachments"),
             ("Go to _Status Bar", "win.focus-status")]])
        bar.append_submenu("_View", view)
        bar.append_submenu("_Help", _menu([
            [("_Keyboard Shortcuts", "win.shortcuts"), (f"_About {APP_NAME}", "app.about")]]))
        self.menubar_model = bar

    def do_activate(self):
        from .ui.main_window import MainWindow
        if self.window is None:
            self.window = MainWindow(self)
        self.window.present()
        if not self.cfg.accounts:
            self.window.add_account()

    def do_open(self, files, n_files, hint):
        # Started with a mail link (postroom mailto:someone@example.com), as
        # the default email program is when a mail link is clicked: open the
        # main window, then a new message already filled in. Or with a
        # postroom:open link, from a new-mail notification: that message.
        from .sending import from_mailto
        self.do_activate()
        if not self.cfg.accounts:
            return
        for f in files:
            uri = f.get_uri()
            target = message_link(uri)
            if target is not None:
                from .ui.common import bring_forward
                bring_forward(self.window)
                self.window.open_message(*target)
                continue
            draft = from_mailto(uri)
            if draft is not None:
                self.window._open_compose(draft)

    def _quit(self):
        if self.window is not None and not self.window.prepare_close():
            return
        if self.window is not None:
            self.window.close()
        self.quit()

    def _about(self):
        about = Gtk.AboutDialog(program_name=APP_NAME,
                                comments="A keyboard-first email client, laid out like QuickMail.")
        standalone_window(about, self.window)
        about.present()


def main(argv=None) -> int:
    # Mail, passwords and logs are private: only this user may open these folders.
    for d in (config_dir(), cache_dir()):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    argv = list(argv if argv is not None else sys.argv)
    if "--background" in argv[1:]:
        from .background import run
        return run()
    log_dir = cache_dir()
    logging.basicConfig(filename=log_dir / "postroom.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    status = PostroomApp().run(argv)
    from .session import finish_all
    finish_all()
    # Python would now wait for every worker thread, however long a mail server takes to
    # answer, leaving Postroom running with no window. Anything that matters is finished.
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (AttributeError, OSError, ValueError):
            pass
    os._exit(status)
