"""Small accessibility and keyboard helpers shared by every window."""
from __future__ import annotations

import time

from gi.repository import Gdk, GObject, Gtk

CSS = b"""
.unread { font-weight: bold; }
.pane-heading { font-weight: bold; padding: 4px 8px; }
.msg-row { padding: 3px 0; }
.dim { opacity: 0.7; }
.statusbar { padding: 3px 8px; }
"""


def install_css() -> None:
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                              Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def announce(widget: Gtk.Widget, text: str, important: bool = False) -> None:
    """Have the screen reader speak `text` without moving focus."""
    if not text:
        return
    prio = (Gtk.AccessibleAnnouncementPriority.HIGH if important
            else Gtk.AccessibleAnnouncementPriority.MEDIUM)
    try:
        widget.announce(text, prio)
    except (AttributeError, TypeError):
        pass


def set_label(widget: Gtk.Widget, text: str) -> None:
    widget.update_property([Gtk.AccessibleProperty.LABEL], [text])


def set_description(widget: Gtk.Widget, text: str) -> None:
    widget.update_property([Gtk.AccessibleProperty.DESCRIPTION], [text])


def dismissed(error) -> bool:
    """Whether a file box or app chooser failed only because you closed it."""
    return (error.domain == "gtk-dialog-error-quark" and
            error.code in (Gtk.DialogError.DISMISSED, Gtk.DialogError.CANCELLED))


def dropdown(strings: list[str]) -> Gtk.DropDown:
    """A drop-down list whose choices the screen reader can read. With GTK's own
    choices the open list gave each one no name ("list item", and nothing else), and
    the closed button did not say what was chosen: here each choice is named, and the
    button's description is the choice."""
    dd = Gtk.DropDown.new_from_strings(strings)

    def setup(_f, li):
        li.set_child(Gtk.Label(xalign=0))

    def bind(_f, li):
        text = li.get_item().get_string()
        li.get_child().set_text(text)
        li.set_accessible_label(text)
    factory = Gtk.SignalListItemFactory()
    factory.connect("setup", setup)
    factory.connect("bind", bind)
    dd.set_factory(factory)

    def show_choice(*_):
        item = dd.get_selected_item()
        set_description(dd, item.get_string() if item is not None else "")
    dd.connect("notify::selected", show_choice)
    show_choice()
    return dd


def _walk(widget: Gtk.Widget):
    stack = [widget]
    while stack:
        w = stack.pop()
        yield w
        child = w.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


def _name_items(popover: Gtk.Widget) -> None:
    for w in _walk(popover):
        if GObject.type_name(w.__gtype__) == "GtkModelButton":
            text = (w.get_property("text") or "").replace("_", "")
            if text:
                w.reset_relation(Gtk.AccessibleRelation.LABELLED_BY)
                set_label(w, text)


def label_menu_items(widget: Gtk.Widget) -> None:
    """Name every item in the popover menus under `widget`.

    In GTK 4.24 a popover menu item takes its name from an internal label that reports an
    empty name, so screen readers hear only "menu item" and the shortcut. Give each item
    its text directly. GTK restores the broken link when it fills in shortcuts, so do it
    each time a menu opens.
    """
    for w in _walk(widget):
        if isinstance(w, Gtk.Popover) and not getattr(w, "_postroom_labels", False):
            w._postroom_labels = True
            w.connect("map", _name_items)
            _name_items(w)


def close_on_alt_f4(win: Gtk.Window) -> None:
    """Make Alt+F4 close `win` even while one of its menus or drop-down lists is open.

    The window manager normally handles Alt+F4, but on X11 an open menu takes over the whole
    keyboard, so the window manager never sees the key. GTK doesn't pass a menu's keys up to
    the window either, so each menu listens for itself, from when focus first enters it.
    """
    def close_window(*_):
        win.close()
        return True

    def focus_moved(*_):
        w = win.get_focus()
        while w is not None and w is not win:
            if isinstance(w, Gtk.Popover) and not getattr(w, "_postroom_alt_f4", False):
                w._postroom_alt_f4 = True
                sc = Gtk.ShortcutController()
                sc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
                sc.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string("<Alt>F4"),
                                                 Gtk.CallbackAction.new(close_window)))
                w.add_controller(sc)
            w = w.get_parent()
    win.connect("notify::focus-widget", focus_moved)


def standalone_window(win: Gtk.Window, parent: Gtk.Window) -> None:
    """Make `win` an ordinary window rather than a dialog over `parent`.

    Tiling window managers such as i3 float dialogs, and Alt+Tab (focus left/right) cannot
    leave a floating window. An ordinary window tiles like any other, so Alt+Tab works.
    When it closes, the main window is brought back.
    """
    close_on_alt_f4(win)
    win.connect("close-request", lambda *_: (parent.present() if parent.get_visible() else None, False)[1])
    parent_handler = parent.connect("destroy", lambda *_: win.destroy())
    win.connect("destroy", lambda *_: parent.disconnect(parent_handler))


def focus_within(window: Gtk.Window, widget: Gtk.Widget) -> bool:
    f = window.get_focus()
    return f is not None and (f is widget or f.is_ancestor(widget))


def focus_list(view: Gtk.ListView, sel: Gtk.SingleSelection) -> bool:
    """Put keyboard focus on the selected row (selecting the first if none)."""
    n = sel.get_n_items()
    if n == 0:
        return False
    pos = sel.get_selected()
    if pos == Gtk.INVALID_LIST_POSITION or pos >= n:
        pos = 0
    select_and_focus(view, pos)
    return True


def select_and_focus(view: Gtk.ListView, pos: int) -> None:
    """Select row `pos` and give it keyboard focus.

    ListView.scroll_to(FOCUS) only moves focus when the list already has it, so pull focus
    into the list first.
    """
    root = view.get_root()
    if root is not None and not focus_within(root, view):
        view.grab_focus()
    view.scroll_to(pos, Gtk.ListScrollFlags.FOCUS | Gtk.ListScrollFlags.SELECT, None)


def mods(state: Gdk.ModifierType) -> Gdk.ModifierType:
    return state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK |
                    Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.SUPER_MASK)


class TypeAhead:
    """Type letters to jump to the next row whose text starts with them, like QuickMail.

    Letters typed within a second build a longer prefix; pressing the same letter again
    steps through the matches; the search wraps around.
    """

    TIMEOUT = 1.0

    def __init__(self, view: Gtk.ListView, sel: Gtk.SingleSelection, text_of):
        self.view, self.sel, self.text_of = view, sel, text_of
        self.buf = ""
        self.last = 0.0

    @property
    def active(self) -> bool:
        return bool(self.buf) and time.monotonic() - self.last < self.TIMEOUT

    def handle(self, keyval: int, state: Gdk.ModifierType) -> bool:
        if mods(state) & ~Gdk.ModifierType.SHIFT_MASK:
            return False
        code = Gdk.keyval_to_unicode(keyval)
        if not code:
            return False
        ch = chr(code)
        if not ch.isprintable() or (ch == " " and not self.active):
            return False
        now = time.monotonic()
        if now - self.last >= self.TIMEOUT:
            self.buf = ""
        self.last = now
        repeat = self.buf == ch.lower() * len(self.buf) and self.buf != ""
        self.buf += ch.lower()
        prefix = ch.lower() if repeat else self.buf
        n = self.sel.get_n_items()
        if n == 0:
            return True
        cur = self.sel.get_selected()
        cur = 0 if cur == Gtk.INVALID_LIST_POSITION else cur
        start = cur + 1 if (repeat or len(self.buf) == 1) else cur
        for i in range(n):
            pos = (start + i) % n
            if self.text_of(self.sel.get_item(pos)).lower().startswith(prefix):
                select_and_focus(self.view, pos)
                break
        return True


def confirm(parent, message, detail, cancel_label, ok_label, on_ok):
    """Ask in an ordinary tiled window, with the safe choice focused."""
    win = Gtk.Window(title=message, default_width=440)
    win.set_application(parent.get_application())
    standalone_window(win, parent)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                  margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
    win.set_child(box)
    box.append(Gtk.Label(label=detail, wrap=True, xalign=0))
    buttons = Gtk.Box(spacing=12)
    cancel = Gtk.Button(label=cancel_label, use_underline=True)
    accept = Gtk.Button(label=ok_label, use_underline=True)
    buttons.append(cancel)
    buttons.append(accept)
    box.append(buttons)
    cancel.connect("clicked", lambda *_: win.close())

    def accepted(*_):
        win.close()
        on_ok()
    accept.connect("clicked", accepted)
    keys = Gtk.EventControllerKey()
    keys.connect("key-pressed", lambda _c, key, _code, state:
                 (win.close(), True)[1] if key == Gdk.KEY_Escape and not mods(state) else False)
    win.add_controller(keys)
    cancel.grab_focus()
    win.present()
    return win


def ask(parent, question, detail, yes_label, no_label, on_answer):
    """Ask a yes or no question in an ordinary tiled window. on_answer(True) for yes;
    on_answer(False) for no, Escape or closing the window. Nothing is called if the
    window goes away unanswered (Postroom quitting): the question is asked again later.
    The question is the window's title, and the explanation is read with each button."""
    win = Gtk.Window(title=question, default_width=460)
    win.set_application(parent.get_application())
    standalone_window(win, parent)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                  margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
    win.set_child(box)
    heading = Gtk.Label(label=question, wrap=True, xalign=0)
    heading.add_css_class("pane-heading")
    box.append(heading)
    box.append(Gtk.Label(label=detail, wrap=True, xalign=0, selectable=False))
    buttons = Gtk.Box(spacing=12)
    yes = Gtk.Button(label=yes_label, use_underline=True)
    no = Gtk.Button(label=no_label, use_underline=True)
    for b in (yes, no):
        set_description(b, detail)
        buttons.append(b)
    box.append(buttons)
    answered = []

    def answer(value, closing=False):
        if answered:
            return
        answered.append(value)
        if not closing:
            win.close()
        on_answer(value)
    yes.connect("clicked", lambda *_: answer(True))
    no.connect("clicked", lambda *_: answer(False))
    # Escape, Alt+F4 and the close button count as no. (answer closes the window this way
    # too, by then already answered.)
    win.connect("close-request", lambda *_: (answer(False, closing=True), False)[1])
    keys = Gtk.EventControllerKey()
    keys.connect("key-pressed", lambda _c, key, _code, state:
                 (answer(False), True)[1] if key == Gdk.KEY_Escape and not mods(state) else False)
    win.add_controller(keys)
    yes.grab_focus()
    win.present()
    return win


def bring_forward(win: Gtk.Window) -> None:
    """Present `win` so that it really gets the keyboard, also when a program in the
    background asked for it (a new-mail notification). On X11 the window manager wants the
    X server's own time for that, or it opens the window behind the others and the screen
    reader never reads it."""
    win.present()
    try:
        import gi
        gi.require_version("GdkX11", "4.0")
        from gi.repository import GdkX11
    except (ImportError, ValueError):
        return
    surface = win.get_surface()
    if surface is not None and isinstance(surface, GdkX11.X11Surface):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            win.present_with_time(GdkX11.x11_get_server_time(surface))
