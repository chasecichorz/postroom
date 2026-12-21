"""Keyboard and draft guards that do not need a display or real account."""
import unittest
from types import SimpleNamespace
import unittest.mock
from unittest.mock import Mock

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk

from postroom.ui.compose import ComposeWindow
from postroom.ui.main_window import MainWindow


class MenuTests(unittest.TestCase):
    def test_context_menu_arrows_do_not_expand_underlying_conversation(self):
        win = SimpleNamespace(_menu_active=lambda: True, _tree_arrow=Mock(),
                              msg_typeahead=Mock())
        for key in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_r):
            self.assertFalse(MainWindow._message_key(win, key, 0))
        win._tree_arrow.assert_not_called()
        win.msg_typeahead.handle.assert_not_called()

    def test_tab_in_menu_is_left_to_gtk(self):
        win = SimpleNamespace(_menu_active=lambda: True, child_focus=Mock())
        for key, state in ((Gdk.KEY_Tab, 0),
                           (Gdk.KEY_ISO_Left_Tab, Gdk.ModifierType.SHIFT_MASK)):
            self.assertFalse(MainWindow._tab_key(win, None, key, 0, state))
        win.child_focus.assert_not_called()

    def test_menu_focus_does_not_replace_return_location(self):
        previous = object()
        win = SimpleNamespace(get_focus=lambda: object(), _menu_active=lambda: True,
                              _last_focus=previous)
        MainWindow._track_focus(win)
        self.assertIs(win._last_focus, previous)


class MainCloseTests(unittest.TestCase):
    def _window(self, ready=True):
        app = Mock()
        session = Mock()
        win = SimpleNamespace(prepare_close=lambda: ready, _clear_browser_pages=Mock(),
                              get_default_size=lambda: (800, 600),
                              cfg=SimpleNamespace(settings=SimpleNamespace(), save=Mock()),
                              sessions={"a": session}, get_application=lambda: app)
        return win, app, session

    def test_closing_the_main_window_ends_postroom(self):
        win, app, session = self._window()
        with unittest.mock.patch("postroom.ui.main_window.GLib.idle_add",
                                 side_effect=lambda fn: fn()):
            self.assertFalse(MainWindow._on_close(win))
        session.shutdown.assert_called_once()
        app.quit.assert_called_once()

    def test_a_refused_close_does_not_end_postroom(self):
        win, app, session = self._window(ready=False)
        self.assertTrue(MainWindow._on_close(win))
        session.shutdown.assert_not_called()
        app.quit.assert_not_called()


class ComposeTests(unittest.TestCase):
    def test_closing_during_send_asks_instead_of_refusing(self):
        win = SimpleNamespace(send_btn=SimpleNamespace(get_sensitive=lambda: False),
                              sent=False, send_stalled=False, _say=Mock(),
                              _ask_close_while_sending=Mock())
        self.assertTrue(ComposeWindow._on_close_request(win))
        win._ask_close_while_sending.assert_called_once()

    def test_close_anyway_stops_waiting_keeps_the_draft_and_closes(self):
        from postroom import sending
        store = Mock()
        win = SimpleNamespace(sent=False, send_stalled=False, _send_watch=0,
                              draft=sending.Draft(to='ann@example.com'), draft_store=store,
                              accounts=[SimpleNamespace(id='a1')],
                              from_dd=SimpleNamespace(get_selected=lambda: 0),
                              body=SimpleNamespace(get_buffer=lambda: SimpleNamespace(
                                  props=SimpleNamespace(cursor_position=0))),
                              close=Mock())
        win._stop_send_watch = lambda: ComposeWindow._stop_send_watch(win)
        ComposeWindow._close_anyway(win)
        self.assertTrue(win.send_stalled)
        self.assertEqual(win.draft.delivery_state, 'uncertain')
        store.save.assert_called_once()
        win.close.assert_called_once()
        # Now the window's own close check lets it go.
        win.send_btn = SimpleNamespace(get_sensitive=lambda: False)
        win.save_draft = lambda quiet=False: True
        self.assertFalse(ComposeWindow._on_close_request(win))

    def test_can_close_once_the_send_stopped_waiting(self):
        win = SimpleNamespace(send_btn=SimpleNamespace(get_sensitive=lambda: False),
                              sent=False, send_stalled=True, _say=Mock(),
                              save_draft=lambda quiet=False: True)
        self.assertFalse(ComposeWindow._on_close_request(win))
        win._say.assert_not_called()

    def test_waiting_stops_and_says_so(self):
        from postroom import sending
        store = Mock()
        win = SimpleNamespace(sent=False, send_stalled=False, _send_watch=7,
                              draft=sending.Draft(to='ann@example.com'), draft_store=store,
                              accounts=[SimpleNamespace(id='a')],
                              from_dd=SimpleNamespace(get_selected=lambda: 0),
                              body=SimpleNamespace(get_buffer=lambda: SimpleNamespace(
                                  props=SimpleNamespace(cursor_position=0))),
                              _say=Mock())
        self.assertFalse(ComposeWindow._send_stalled_now(win))
        self.assertTrue(win.send_stalled)
        self.assertEqual(win.draft.delivery_state, 'uncertain')
        store.save.assert_called_once()
        self.assertIn('may or may not have been sent', win._say.call_args[0][0])

    def test_the_window_closes_when_accepted_and_files_sent_afterwards(self):
        from postroom import sending
        sess, main = Mock(), Mock()
        win = SimpleNamespace(sent=False, send_stalled=False, _send_watch=0, main=main,
                              _send_session=sess, destroy=Mock(), _stop_send_watch=lambda: None)
        result = sending.SendResult(['ann@example.com'], raw=b'msg')
        ComposeWindow._sent(win, sending.Draft(to='ann@example.com'), result)
        win.destroy.assert_called_once()
        self.assertEqual(sess.submit.call_args[0][0], sess.file_sent_copy)
        self.assertEqual(sess.submit.call_args[0][2], b'msg')

    def test_repeated_discard_reuses_prompt(self):
        prompt = Mock()
        win = SimpleNamespace(send_btn=SimpleNamespace(get_sensitive=lambda: True),
                              sent=False, _snapshot=lambda: ('changed',),
                              _initial=('original',), _discard_prompt=prompt)
        ComposeWindow.discard(win)
        prompt.present.assert_called_once()
