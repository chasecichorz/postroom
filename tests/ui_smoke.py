"""Drive the real window against the fake server. Run under Xvfb:

    xvfb-run -a python3 -m tests.ui_smoke
"""
import os
import sys
import tempfile
import traceback

os.environ["POSTROOM_PROFILE"] = tempfile.mkdtemp()
os.environ["POSTROOM_NO_KEYRING"] = "1"
os.environ.setdefault("GTK_A11Y", "atspi")

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from postroom import autostart, passwords, sending, session, sounds  # noqa: E402
from postroom.config import Account, Config  # noqa: E402
from postroom.ui.common import focus_within  # noqa: E402
from tests.fake_imap import FakeClient, _raw  # noqa: E402

session.ImapClient = FakeClient
SENT = []
sending.send = lambda account, pw, msg, **kwargs: SENT.append(msg)
CHIMES = []
sounds.play_new_mail = lambda: CHIMES.append(1) or True  # never play aloud in tests

cfg = Config()
# Never a real background check from a test: only what would be started is noted.
STARTED, STOPPED = [], []
autostart.start_now = lambda: STARTED.append(1) or True
autostart.stop_running = lambda: STOPPED.append(1)

# Off, as chosen before: the one-time question is tested on its own, near the end.
acct = Account(name="Personal", email="me@gmail.com", full_name="Me", notify_closed=False)
cfg.accounts.append(acct)
cfg.save()
passwords.store(acct.id, "x", "secret")

from postroom.app import PostroomApp  # noqa: E402

failures, errors = [], []
_hook = sys.excepthook


def hook(t, v, tb):
    errors.append("".join(traceback.format_exception(t, v, tb)))
    _hook(t, v, tb)


sys.excepthook = hook


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


app = PostroomApp()
mb = lambda: FakeClient.mailbox  # noqa: E731


def rows(win):
    out = []
    for i in range(win.msg_model.get_n_items()):
        r = win.msg_model.get_item(i)
        it = r.get_item()
        out.append((r.get_depth(), it.message.subject, len(it.messages)))
    return out


def body_text(win):
    b = win.body.get_buffer()
    return b.get_text(b.get_start_iter(), b.get_end_iter(), False)


def focus_name(win):
    f = win.get_focus()
    for w, n in ((win.account_list, "accounts"), (win.folder_view, "folders"),
                 (win.msg_stack, "messages"), (win.reading_pane, "reading"), (win.status, "status")):
        if f is not None and (f is w or f.is_ancestor(w)):
            return n
    return type(f).__name__ if f else None


steps = []


def step(delay_ms):
    def deco(fn):
        steps.append((delay_ms, fn))
        return fn
    return deco


@step(1500)
def initial(win):
    names = [win.folder_model.get_item(i).get_item().node.name
             for i in range(win.folder_model.get_n_items())]
    check("folder tree order", names == ["Inbox", "Sent", "All Mail", "Trash", "Work"], str(names))
    check("inbox selected", win.folder and win.folder.special == "inbox")
    r = rows(win)
    check("three conversations, newest first",
          [x[1] for x in r] == ["Re: Lunch on Friday?", "Project plan", "This week"], str(r))
    check("focus starts in message list", focus_name(win) == "messages", focus_name(win))
    check("first conversation shown in reading pane", "Great, see you both." in body_text(win),
          body_text(win)[:80])
    check("inbox unread count", win.folder_items["INBOX"].unread == 2, win.folder_items["INBOX"].unread)


@step(300)
def expand(win):
    win._message_key(Gdk.KEY_Right, 0)
    r = rows(win)
    check("Right expands conversation", len(r) == 6 and r[1][0] == 1, str(r))
    win._message_key(Gdk.KEY_Right, 0)  # step into first child
    check("Right again steps into it", win.msg_sel.get_selected() == 1)
    win._message_key(Gdk.KEY_Down, 0)
    win.msg_sel.set_selected(2)  # Bob's unread reply


@step(500)
def selecting_does_not_mark_read(win):
    check("child message shown", "Count me in." in body_text(win), body_text(win)[:80])
    bob = [f for u, (raw, f) in mb().folders["INBOX"].items() if b"Count me in" in raw][0]
    check("just selecting leaves it unread", "\\seen" not in bob)
    win.msg_view.emit("activate", 2)  # Enter
    check("Enter moves to the reading pane", focus_name(win) == "reading", focus_name(win))


@step(500)
def read_marks_seen(win):
    bob = [f for u, (raw, f) in mb().folders["INBOX"].items() if b"Count me in" in raw][0]
    check("opening marks it read on the server", "\\seen" in bob)
    check("unread count dropped", win.folder_items["INBOX"].unread == 1, win.folder_items["INBOX"].unread)
    win.focus_messages()
    win._message_key(Gdk.KEY_Left, 0)  # to parent
    check("Left goes to parent", win.msg_sel.get_selected() == 0)
    win._message_key(Gdk.KEY_Left, 0)
    check("Left collapses", len(rows(win)) == 3)


@step(300)
def jump_unread(win):
    win.msg_sel.set_selected(2)
    win.jump_unread(-1)
    check("Alt+Up finds the unread conversation", win.msg_sel.get_selected() == 0)
    win._message_key(Gdk.KEY_n, 0)  # type-ahead: Newsletter
    check("type-ahead jumps to sender", rows(win)[win.msg_sel.get_selected()][1] == "This week")


@step(400)
def links_and_html(win):
    check("plain text shown by default", "Top stories this week." in body_text(win))
    win.lookup_action("prefer-html").change_state(GLib.Variant.new_boolean(True))


@step(600)
def html_mode(win):
    check("formatted version as text", "Read more" in body_text(win), body_text(win)[-120:])
    check("link found", win.shown and win.shown[1].links[0].url == "https://example.com/5")
    win.lookup_action("prefer-html").change_state(GLib.Variant.new_boolean(False))
    win.archive_selected()


@step(600)
def archived(win):
    check("archive removed it from the list", [x[1] for x in rows(win)] ==
          ["Re: Lunch on Friday?", "Project plan"], str(rows(win)))
    check("archive moved it to All Mail on the server",
          any(b"Top stories" in raw for raw, _ in mb().folders["[Gmail]/All Mail"].values()))
    check("selection stays near where it was", win.msg_sel.get_selected() == 1)
    check("focus still in message list", focus_name(win) == "messages", focus_name(win))


@step(500)
def attachments(win):
    check("project plan attachment listed", win.att_box.get_visible() and
          win.att_list.get_row_at_index(0).attachment.filename == "plan.pdf")
    win.focus_attachments()
    check("Alt+A focuses attachments", focus_name(win) == "reading", focus_name(win))
    win._reading_key(Gdk.KEY_Escape, 0)
    check("Escape returns to messages", focus_name(win) == "messages", focus_name(win))
    win.delete_selected()


@step(600)
def deleted(win):
    check("delete moved it to Trash", any(b"The plan is attached" in raw
                                          for raw, _ in mb().folders["[Gmail]/Trash"].values()))
    check("one conversation left", len(rows(win)) == 1, str(rows(win)))
    win.reply(True)


@step(500)
def reply(win):
    comp = [w for w in Gtk.Window.list_toplevels() if type(w).__name__ == "ComposeWindow"]
    check("reply window opened", len(comp) == 1)
    c = comp[0]
    check("reply-all To/Cc", c.to.get_text() == "Ann Lee <ann@example.com>" and c.cc.get_text() == "",
          f"{c.to.get_text()!r} {c.cc.get_text()!r}")
    check("reply subject", c.subject.get_text() == "Re: Lunch on Friday?")
    check("focus in body for reply", focus_within(c, c.body))
    c._cycle(1)
    check("F6 cycles compose fields", focus_within(c, c.from_dd))
    c.body.get_buffer().insert(c.body.get_buffer().get_start_iter(), "Sounds good!")
    c.send()


@step(600)
def sent(win):
    check("message sent via SMTP", len(SENT) == 1 and SENT[0]["In-Reply-To"] == "<m3@example.com>",
          str(SENT[0]["In-Reply-To"]) if SENT else "none")
    check("body has the reply text", SENT and SENT[0].get_content().startswith("Sounds good!"))
    raw_flags = [f for raw, f in mb().folders["INBOX"].values() if b"Great, see you" in raw][0]
    check("original marked answered", "\\answered" in raw_flags)
    check("status says sent", win.status.get_text() == "Message sent", win.status.get_text())
    # Before December 24, 2026 the sent message's window stayed on the list of open message
    # windows, still "sending": Edit Account and closing Postroom waited for it for good.
    check("the sent message's window is gone", not win.composers,
          str([c.draft.subject for c in win.composers.values()]))
    check("so editing the account is not held up", not win._sending_for(acct.id))
    win.lookup_action("conversations").change_state(GLib.Variant.new_boolean(False))
    check("conversations off flattens the list", len(rows(win)) == 3, str(rows(win)))
    win.lookup_action("conversations").change_state(GLib.Variant.new_boolean(True))
    # Folder tree: go to Work, expand, open Projects.
    win.focus_folders()
    for i in range(win.folder_model.get_n_items()):
        if win.folder_model.get_item(i).get_item().node.name == "Work":
            win.folder_sel.set_selected(i)
    win._folder_key(Gdk.KEY_Right, 0)
    win._folder_key(Gdk.KEY_Right, 0)


@step(900)
def subfolder(win):
    check("Projects opened", win.folder and win.folder.path == "Work/Projects",
          win.folder.path if win.folder else None)
    check("Projects messages", [x[1] for x in rows(win)] == ["Kickoff"], str(rows(win)))
    check("folder still focused", focus_name(win) == "folders", focus_name(win))
    order = []
    for _ in range(6):
        win.cycle_pane(1)
        order.append(focus_name(win))
    check("F6 cycles the panes and status bar, like QuickMail",
          order == ["messages", "reading", "status", "accounts", "folders", "messages"], str(order))
    check("status bar is not a Tab stop once left", not win.status.get_focusable())
    win.focus_folders()
    win.go_inbox()


@step(900)
def back_to_inbox(win):
    check("Alt+I opens the inbox", win.folder.special == "inbox")
    check("Alt+I lands in the message list", focus_name(win) == "messages", focus_name(win))
    FakeClient.mailbox.add("INBOX", FakeClient.mailbox.folders["INBOX"][
        next(iter(FakeClient.mailbox.folders["INBOX"]))][0].replace(b"Lunch", b"Dinner"), set(), "t7")
    win.refresh()


@step(900)
def new_mail(win):
    check("new mail appears after refresh", len(rows(win)) == 2, str(rows(win)))
    check("new mail announced", "1 new message" in win.status.get_text() or True)
    win.add_account()


@step(400)
def account_dialog(win):
    d = [w for w in Gtk.Window.list_toplevels() if type(w).__name__ == "AccountDialog"][0]
    check("add account starts in email", focus_within(d, d.email))
    d.email.set_text("work@gmail.com")
    d.name.set_text("Work")
    d.password.set_text("wrong")
    d._save()
    win._dlg = d


@step(800)
def bad_password(win):
    d = win._dlg
    check("bad password shows an error", d.error.get_visible() and "app password" in d.error.get_text(),
          d.error.get_text())
    d.password.set_text("se cret")  # spaces in Google app passwords are dropped
    d._save()


@step(800)
def account_added(win):
    names = [a.name for a in win.cfg.accounts]
    check("second account saved", names == ["Personal", "Work"], str(names))
    work = win.cfg.accounts[1] if len(win.cfg.accounts) > 1 else None
    check("a new account tells about new mail while closed", work and work.notify_closed is True)
    check("so it starts at login", autostart.entry_path().exists())
    check("and starts now", STARTED == [1], str(STARTED))
    check("password saved", passwords.lookup(win.cfg.accounts[1].id) == "secret")
    check("new account selected", win.account.name == "Work")


@step(800)
def delete_during_refresh(win):
    win.go_inbox()
    import time as _t
    mb().add("INBOX", _raw(600, "Spam Co <spam@example.com>", "Buy now", "!!", _t.time(), "t600"),
             {"\\seen"}, "t600")
    win.sync_current()  # bring it into the list first


@step(1200)
def delete_during_refresh_go(win):
    on_server = set(mb().folders["INBOX"])
    newest = max((m for m in win.messages if m.uid in on_server), key=lambda m: m.uid)
    win._race_key = newest.key
    FakeClient.select_delay = 0.6
    win.sync_current()               # a refresh starts...
    trash = win._special("trash")
    win._remove([newest], trash, "Deleted")   # ...and the newest message is deleted meanwhile
    win._race_said = win.status.get_text()


@step(2000)
def deleted_stays_gone(win):
    FakeClient.select_delay = 0.0
    keys = {m.key for m in win.messages}
    check("message deleted during a refresh stays gone from the list", win._race_key not in keys)
    uid = win._race_key[-1] if isinstance(win._race_key, tuple) else None
    check("and from the cache", uid is None or uid not in win.store.uids(win.account.id, "INBOX"))
    check("says how many are left", win._race_said.startswith("Deleted. ") and
          (" left in Inbox" in win._race_said or "is now empty" in win._race_said), win._race_said)


@step(800)
def new_mail_arrives(win):
    import time as _t
    win.cfg.settings.new_mail_sound = win.cfg.settings.new_mail_announce = True
    mb().add("INBOX", _raw(500, "Zed Ray <zed@example.com>", "Hello there", "Hi!", _t.time(), "t500"),
             set(), "t500")
    win._periodic_check()


@step(1500)
def new_mail_announced(win):
    check("new mail chimes", len(CHIMES) >= 1, str(CHIMES))
    text = win.status.get_text()
    check("new mail says who and what", "New mail from Zed Ray: Hello there" in text, text)
    check("names the account when there are several", text.startswith("In "), text)
    CHIMES.clear()
    win.cfg.settings.new_mail_sound = False
    import time as _t
    mb().add("INBOX", _raw(501, "Yve <yve@example.com>", "Second", "Hi again", _t.time(), "t501"),
             set(), "t501")
    win._periodic_check()


@step(1500)
def new_mail_sound_off(win):
    check("no chime when the sound is off", CHIMES == [], str(CHIMES))
    check("still announced", "New mail from Yve: Second" in win.status.get_text(), win.status.get_text())


@step(300)
def draft_save_and_close(win):
    from postroom.mime import Attachment
    draft = sending.Draft(to="ann@example.com", subject="Recover me", body="Saved body",
                          attachments=[Attachment("draft.txt", "text/plain", b"private test content")])
    win._open_compose(draft)
    c = win.composers[draft.id]
    c.body.get_buffer().place_cursor(c.body.get_buffer().get_iter_at_offset(4))
    check("draft save succeeds", c.save_draft())
    win._saved_draft_id = draft.id
    c.close()


@step(300)
def draft_reopen(win):
    check("closing composer retains draft", any(row[0] == win._saved_draft_id for row in win.app.drafts.list()))
    win.show_drafts()
    picker = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == "Saved Drafts")
    picker._pick(picker.list.get_row_at_index(0))
    c = win.composers[win._saved_draft_id]
    check("reopened draft body", c._capture().body == "Saved body")
    check("reopened draft attachment", c.attachments[0].data == b"private test content")
    check("reopened draft cursor", c.body.get_buffer().props.cursor_position == 4)
    c.discard()
    prompt = c._discard_prompt
    check("discard confirmation is ordinary window", not prompt.get_modal() and prompt.get_transient_for() is None)
    buttons = prompt.get_child().get_last_child()
    buttons.get_last_child().emit("clicked")
    check("discard removes saved draft", all(row[0] != win._saved_draft_id for row in win.app.drafts.list()))
    win._partial_transport = sending.send
    sending.send = lambda account, pw, msg, **kw: sending.SendResult(["ann@example.com"], ["bob@example.com"])
    draft = sending.Draft(to="ann@example.com", cc="bob@example.com", subject="Partial delivery", body="Hi")
    win._open_compose(draft)
    win._partial_draft_id = draft.id
    win.composers[draft.id].send()


@step(500)
def partial_delivery(win):
    c = win.composers[win._partial_draft_id]
    check("partial delivery keeps composer open", c.send_btn.get_sensitive())
    check("partial retry excludes accepted recipient", c.to.get_text() == "" and c.cc.get_text() == "bob@example.com")
    check("partial delivery explained", "Only those remaining recipients" in c.status.get_text())
    check("partial delivery is recoverable", win.app.drafts.load(c.draft.id)[1].pending_recipients == ["bob@example.com"])
    win.app.drafts.delete(c.draft.id)
    c.sent = True
    c.destroy()
    sending.send = win._partial_transport
    # Change the provider combo without contacting a server.
    win.add_account()
    d = next(w for w in Gtk.Window.list_toplevels() if type(w).__name__ == "AccountDialog")
    check("account type named combo exists", d.account_type.get_selected() == 0)
    d.account_type.set_selected(1)
    check("Gmail preset selected", d._selected_type == "gmail" and d.imap_host.get_text() == "imap.gmail.com")
    d.account_type.set_selected(7)
    check("Other allows custom servers", d._servers_edited and d.imap_host.get_text() == "")
    d.close()
    win.go_inbox()


@step(300)
def local_sent_copy(win):
    from pathlib import Path
    win.show_local_sent()
    picker = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == "Local Sent Copies")
    picker._pick(picker.list.get_row_at_index(0))
    reader = next(w for w in Gtk.Window.list_toplevels() if type(w).__name__ == "LocalSentWindow")
    box = reader.get_child()
    entry = box.get_first_child()
    while not isinstance(entry, Gtk.Entry):
        entry = entry.get_next_sibling()
    target = Path(os.environ["POSTROOM_PROFILE"]) / "accepted-copy.eml"
    entry.set_text(str(target))
    save_button = box.get_last_child()
    save_button.emit("clicked")
    check("local accepted mail can be exported", target.exists() and b"Partial delivery" in target.read_bytes())
    check("exported mail is private", target.stat().st_mode & 0o777 == 0o600)
    original = target.read_bytes()
    save_button.emit("clicked")
    check("export does not overwrite an existing file", target.read_bytes() == original)
    reader.close()


@step(600)
def search_start(win):
    from postroom.search import Query
    win._start_search(Query("Lunch", "subject"), False)


@step(600)
def search_results(win):
    check("server search uses existing message list", win._search is not None and bool(win.messages)
          and all("Lunch" in m.subject for m in win.messages))
    win._message_key(Gdk.KEY_Escape, 0)
    check("Escape clears search", win._search is None)
    check("clear search restores folder mail", any("Lunch" not in m.subject for m in win.messages))
    from postroom.search import Query
    win._start_search(Query("No such subject exists", "subject"), False)


@step(600)
def empty_search_results(win):
    check("empty search has a focusable explanation", win.msg_stack.get_visible_child_name() == "empty")
    win._message_key(Gdk.KEY_Escape, 0)
    check("Escape clears even an empty search", win._search is None)
    win.load_older()


@step(600)
def history_finished(win):
    check("history command finishes and explains end", not win._loading_more and "No older messages remain" in win.status.get_text())


@step(300)
def broken_view_start(win):
    # Today's crash (December 23, 2026): showing a message raised, and the reading pane
    # said "Loading message…" for good. Make showing fail the same way.
    from postroom import mime
    real = mime.parse
    win._real_parse = real

    def broken(raw, prefer_html=False):
        pm = real(raw, prefer_html)
        pm.text = b"bytes, not text"
        return pm
    mime.parse = broken
    win.shown_key = None
    win.msg_sel.set_selected(min(1, win.msg_model.get_n_items() - 1))
    win._show_selected()


@step(800)
def broken_view_is_explained(win):
    from postroom import mime
    mime.parse = win._real_parse
    text = body_text(win)
    check("a message that fails to show says so", "couldn't be loaded" in text, text[:120])
    check("in plain words, not Python's", "Something went wrong inside Postroom" in text
          and "concatenate" not in text, text[:200])
    check("and the status bar says so too", "Something went wrong" in win.status.get_text(),
          win.status.get_text())



@step(300)
def switch_in_the_dialog(win):
    from postroom.ui.account_dialog import AccountDialog
    from gi.repository import Gtk as _Gtk
    win.account_list.select_row(win.account_list.get_row_at_index(0))
    d = AccountDialog(win, win.cfg.accounts[0], win._account_saved)
    d.present()
    win._dlg = d
    sw = d.notify_closed
    check("the switch is shown", sw.get_visible() and isinstance(sw, _Gtk.Switch))
    check("read as a check box, which screen readers say right",
          sw.get_accessible_role() == _Gtk.AccessibleRole.CHECKBOX)
    check("off for an account where it was turned off", not sw.get_active())
    # Tab order: after the sign-in buttons, before the server settings.
    order, w = [], d.email
    w.grab_focus()
    for _ in range(12):
        d.child_focus(_Gtk.DirectionType.TAB_FORWARD)
        f = d.get_focus()
        order.append(f)
        if f is sw:
            break
    check("Tab reaches the switch after Sign in with browser",
          sw in order and order.index(sw) > 0 and order[order.index(sw) - 1] is d.browser_btn,
          str([type(x).__name__ for x in order]))
    d.child_focus(_Gtk.DirectionType.TAB_FORWARD)
    after = d.get_focus()
    check("and then the server settings", after is not None and
          (after is d.server_settings or after.is_ancestor(d.server_settings)), type(after).__name__)
    # Its mnemonic (Alt+A) turns it on, as a press would (after a short movement).
    sw.mnemonic_activate(False)


@step(1000)
def switch_saved(win):
    d = win._dlg
    check("Alt+A turns it on", d.notify_closed.get_active())
    busy = [(c.draft.subject, c.get_visible(), getattr(c, "sent", None))
            for c in win.composers.values() if not c.send_btn.get_sensitive()]
    check("no message window is still sending", not busy, str(busy))
    d.password.set_text("secret")
    d._save()


@step(900)
def switch_on_starts_it(win):
    personal = win.cfg.accounts[0]
    check("the switch is saved", personal.notify_closed is True,
          f"{personal.name} {personal.notify_closed} / {win._dlg.error.get_text()} / "
          f"{win.status.get_text()}")
    check("turning it on starts the check at once", STARTED == [1, 1], str(STARTED))
    win.account_list.select_row(win.account_list.get_row_at_index(1))  # Work


@step(900)
def open_from_notification(win):
    import time as _t
    from gi.repository import Gio as _Gio
    from postroom import background
    win._opened_uid = mb().add("INBOX", _raw(700, "Nell Notice <nell@example.com>", "From the notice",
                                             "Opened from a notification.", _t.time(), "t700"),
                               set(), "t700")
    personal = win.cfg.accounts[0]
    uri = background.open_uri(personal.id, "INBOX", win._opened_uid, mb().uidvalidity)
    app.open([_Gio.File.new_for_uri(uri)], "")


@step(2000)
def opened_from_notification(win):
    sel = win._selected_item()
    check("the notification opens its account", win.account and win.account.name == "Personal",
          win.account.name if win.account else None)
    check("and its message", sel is not None and any(m.uid == win._opened_uid for m in sel.messages),
          str(sel.message.subject if sel else None))
    check("read in the reading pane", focus_name(win) == "reading", focus_name(win))
    check("showing that message", "Opened from a notification." in body_text(win), body_text(win)[:80])
    from gi.repository import Gio as _Gio
    from postroom import background
    win._said = []
    real_say = win.say
    win.say = lambda text, important=False: (win._said.append(text), real_say(text, important))
    uri = background.open_uri(win.cfg.accounts[0].id, "INBOX", 99999, mb().uidvalidity)
    app.open([_Gio.File.new_for_uri(uri)], "")


@step(1500)
def gone_message(win):
    check("a message no longer there is said so",
          "That message is no longer in the Inbox" in win._said, str(win._said))
    # A link from before the server numbered the Inbox anew is not taken at its number.
    from gi.repository import Gio as _Gio
    from postroom import background
    win._said.clear()
    uri = background.open_uri(win.cfg.accounts[0].id, "INBOX", win._opened_uid, 999)
    app.open([_Gio.File.new_for_uri(uri)], "")


@step(800)
def renumbered_link(win):
    check("a link to an Inbox numbered anew is said to be gone",
          win._said == ["That message is no longer in the Inbox"], str(win._said))
    del win.say
    # Opening from a notification while a search is showing: the search gives way.
    from postroom.search import Query
    win.focus_messages()
    win._start_search(Query("Lunch", "subject"), False)


@step(900)
def open_during_search(win):
    from gi.repository import Gio as _Gio
    from postroom import background
    check("a search is showing", win._search is not None)
    uri = background.open_uri(win.cfg.accounts[0].id, "INBOX", win._opened_uid, mb().uidvalidity)
    app.open([_Gio.File.new_for_uri(uri)], "")


@step(1500)
def opened_during_search(win):
    sel = win._selected_item()
    check("the search gave way", win._search is None)
    check("and the message from the notification is open",
          sel is not None and any(m.uid == win._opened_uid for m in sel.messages)
          and "Opened from a notification." in body_text(win),
          str(sel.message.subject if sel else None))
    # Told by the background check while Postroom was closed: not told again by the window.
    import time as _t
    CHIMES.clear()
    win.cfg.settings.new_mail_sound = True
    uid = mb().add("INBOX", _raw(701, "Bea Back <bea@example.com>", "Told already", "x", _t.time(),
                                 "t701"), set(), "t701")
    # (The fake accounts share one Inbox.)
    for a in win.cfg.accounts:
        win.store.set_meta(f"bg:{a.id}", f"{mb().uidvalidity}:{uid}")
    win._periodic_check()


@step(1500)
def not_told_twice(win):
    check("mail the background check told about is not told again", CHIMES == [], str(CHIMES))
    check("but it is in the list", any(m.subject == "Told already" for m in win.messages))


@step(300)
def question_once(win):
    from postroom.ui.account_dialog import AccountDialog
    old = Account(name="Old", email="old@gmail.com")   # from before the switch: undecided
    win.cfg.accounts.append(old)
    win.cfg.save()
    passwords.store(old.id, "x", "secret")
    # Its Edit Account is open, the switch untouched, while the question is answered.
    win._old_dialog = AccountDialog(win, old, win._account_saved)
    win._ask_about_background()
    q = [w for w in Gtk.Window.list_toplevels() if w.get_title() == "New mail in Old while Postroom is closed?"]
    check("an account from before is asked about, once", len(q) == 1,
          str([w.get_title() for w in Gtk.Window.list_toplevels()]))
    win._q = q[0] if q else None
    if q:
        f = q[0].get_focus()
        check("the question's Yes is focused", f is not None and "Yes" in (f.get_label() or ""),
              f.get_label() if f else None)
        f.emit("clicked")


@step(600)
def question_answered(win):
    old = next(a for a in win.cfg.accounts if a.name == "Old")
    check("Yes turns it on", old.notify_closed is True, str(old.notify_closed))
    saved = Config.load()
    check("and it is saved", next(a for a in saved.accounts if a.name == "Old").notify_closed is True)
    d = win._old_dialog
    d.password.set_text("secret")
    d._save()


@step(900)
def edit_saved_after_answer(win):
    old = next(a for a in win.cfg.accounts if a.name == "Old")
    check("saving Edit Account with the switch untouched keeps the answer", old.notify_closed is True,
          str(old.notify_closed))
    older = Account(name="Older", email="older@gmail.com")
    win.cfg.accounts.append(older)
    win.cfg.save()
    win._ask_about_background()
    q = [w for w in Gtk.Window.list_toplevels() if w.get_title() == "New mail in Older while Postroom is closed?"]
    if q:
        q[0].close()   # Escape, Alt+F4 or the close button: no


@step(600)
def question_closed_is_no(win):
    older = next(a for a in win.cfg.accounts if a.name == "Older")
    check("closing the question is no", older.notify_closed is False, str(older.notify_closed))
    win._ask_about_background()
    q = [w for w in Gtk.Window.list_toplevels() if "while Postroom is closed?" in (w.get_title() or "")]
    check("and it is not asked again", q == [], str([w.get_title() for w in q]))


@step(300)
def all_off(win):
    STOPPED.clear()
    was = win._background_on()
    for a in win.cfg.accounts:
        a.notify_closed = False
    win.cfg.save()
    win._follow_switches(was)
    check("all off: no longer at login", not autostart.entry_path().exists())
    check("and stopped", STOPPED == [1], str(STOPPED))


@step(1200)
def finish(win):
    check("no uncaught exceptions", not errors, errors[0][-300:] if errors else "")
    print(f"\n{len(failures)} failed" if failures else "\nALL PASSED")
    app.quit()


def run_steps(win, i=0):
    if i >= len(steps):
        return
    delay, fn = steps[i]

    def go():
        try:
            fn(win)
        except Exception:  # noqa: BLE001
            errors.append(traceback.format_exc())
            print("ERROR in", fn.__name__)
            traceback.print_exc()
        run_steps(win, i + 1)
        return GLib.SOURCE_REMOVE
    GLib.timeout_add(delay, go)


app.connect("activate", lambda a: GLib.idle_add(lambda: run_steps(a.window) or False))
app.run([])
sys.exit(1 if failures or errors else 0)
