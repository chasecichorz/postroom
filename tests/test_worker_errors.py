"""Failures in the background must reach you in plain words, and be logged."""
import os
import smtplib
import socket
import ssl
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("POSTROOM_PROFILE", tempfile.mkdtemp())
os.environ["POSTROOM_NO_KEYRING"] = "1"

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
from gi.repository import GLib  # noqa: E402

from postroom import imap, sending, session  # noqa: E402
from postroom.config import Account  # noqa: E402
from postroom.imap import ImapClient, ImapError, network_problem  # noqa: E402
from postroom.session import AccountSession  # noqa: E402
from postroom.store import Store  # noqa: E402


def _drain(until, seconds=5):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while not until() and time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.01)


class CallbackFailureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "cache.db")
        self.addCleanup(self.store.db.close)
        self.session = AccountSession(Account(name="T", email="me@example.com"), self.store)
        self.addCleanup(self.session.pool.shutdown, wait=True)

    def test_a_failing_result_handler_is_reported_not_lost(self):
        # Today's crash: _body_loaded raised, and the view said "Loading message…" for good.
        errors = []

        def show(_result):
            raise TypeError("can only concatenate str (not \"bytes\") to str")
        with self.assertLogs("postroom.session", "ERROR") as logs:
            self.session.submit(lambda: "x", on_done=show, on_error=errors.append)
            _drain(lambda: errors)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TypeError)
        self.assertIn("Traceback", "\n".join(logs.output))

    def test_without_an_error_handler_it_still_reaches_the_window(self):
        told = []
        self.addCleanup(setattr, session, "unexpected_error", session.unexpected_error)
        session.unexpected_error = told.append
        with self.assertLogs("postroom.session", "ERROR"):
            self.session.submit(lambda: 1, on_done=lambda _r: 1 / 0)
            _drain(lambda: told)
        self.assertIsInstance(told[0], ZeroDivisionError)


class NetworkWordsTests(unittest.TestCase):
    def test_plain_words(self):
        self.assertIn("Check that this computer is online",
                      network_problem("imap.example.com", socket.gaierror(-3, "Temporary failure")))
        self.assertIn("didn't answer in time", network_problem("h", socket.timeout("timed out")))
        cert = ssl.SSLCertVerificationError(1, "certificate verify failed")
        cert.verify_message = "certificate has expired"
        self.assertIn("certificate has expired", network_problem("h", cert))
        self.assertIn("refused the connection", network_problem("h", ConnectionRefusedError(111, "x")))

    def test_connect_says_what_is_wrong(self):
        acct = Account(name="T", email="me@example.com", imap_host="imap.example.com")
        with patch.object(imap.imaplib, "IMAP4_SSL", side_effect=socket.gaierror(-3, "x")):
            with self.assertRaises(ImapError) as caught:
                ImapClient(acct, "pw").connect()
        self.assertEqual(str(caught.exception),
                         "Postroom can't find imap.example.com. Check that this computer is online.")


class StaleConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "cache.db")
        self.addCleanup(self.store.db.close)
        self.session = AccountSession(Account(name="T", email="me@example.com"), self.store)
        self.addCleanup(self.session.pool.shutdown, wait=True)

    def test_connection_is_checked_before_a_delete(self):
        calls = []
        client = Mock()
        client.check_alive.side_effect = lambda: calls.append("check")
        client.move.side_effect = lambda *a: calls.append("move")
        self.session.client = client
        self.session.move("INBOX", [1], "Trash")
        self.assertEqual(calls, ["check", "move"])

    def test_a_dropped_quiet_connection_is_replaced(self):
        client = ImapClient(Account(name="T", email="me@example.com"), "pw")
        dead = Mock()
        dead.noop.side_effect = BrokenPipeError(32, "Broken pipe")
        client.conn, client.last_used = dead, time.monotonic() - 600
        client.check_alive()
        self.assertIsNone(client.conn)   # the next command connects afresh
        busy = Mock()
        client.conn, client.last_used = busy, time.monotonic()
        client.check_alive()
        busy.noop.assert_not_called()    # in use a moment ago: no extra round trip

    def test_a_second_network_failure_is_said_plainly(self):
        client = Mock()
        client.list_folders.side_effect = socket.timeout("timed out")
        self.session.client = client
        with self.assertRaises(ImapError) as caught:
            self.session.list_folders()
        self.assertIn("didn't answer in time", str(caught.exception))


class SmtpWordsTests(unittest.TestCase):
    def setUp(self):
        self.account = Account(name="T", email="me@example.com", smtp_host="smtp.example.com")
        self.msg = sending.build(self.account, sending.Draft(to="ann@example.com", body="hi"))

    def _send(self, server=None, **kw):
        with patch.object(sending.smtplib, "SMTP_SSL", return_value=server, **kw):
            sending.send(self.account, "pw", self.msg)

    def test_certificate_problem_is_named(self):
        cert = ssl.SSLCertVerificationError(1, "certificate verify failed")
        cert.verify_message = "Hostname mismatch"
        with self.assertRaises(sending.SendError) as caught:
            self._send(side_effect=cert)
        self.assertIn("security certificate of smtp.example.com", str(caught.exception))
        self.assertIn("not sent", str(caught.exception))

    def test_no_sign_in_method_is_not_try_again_later(self):
        server = Mock()
        server.login.side_effect = smtplib.SMTPException("No suitable authentication method found.")
        with self.assertRaises(sending.SendError) as caught:
            self._send(server)
        self.assertNotIsInstance(caught.exception, sending.DeliveryUncertain)
        self.assertIn("No suitable authentication method", str(caught.exception))

    def test_refused_before_sending_is_not_uncertain(self):
        server = Mock()
        server.send_message.side_effect = smtplib.SMTPNotSupportedError("SMTPUTF8 not supported by server")
        with self.assertRaises(sending.SendError) as caught:
            self._send(server)
        self.assertNotIsInstance(caught.exception, sending.DeliveryUncertain)
        self.assertIn("not sent", str(caught.exception))

    def test_dropped_while_delivering_is_still_uncertain(self):
        server = Mock()
        server.send_message.side_effect = smtplib.SMTPServerDisconnected("gone")
        with self.assertRaises(sending.DeliveryUncertain):
            self._send(server)


class WindowWordsTests(unittest.TestCase):
    def test_python_errors_are_not_read_out(self):
        from postroom.ui.main_window import plain_error
        said = plain_error(TypeError("can only concatenate str (not \"bytes\") to str"))
        self.assertIn("Something went wrong inside Postroom", said)
        self.assertIn("postroom.log", said)
        self.assertNotIn("concatenate", said)
        self.assertEqual(plain_error(ImapError("Sign-in failed: no")), "Sign-in failed: no")
        self.assertEqual(plain_error(PermissionError(13, "Permission denied", "/x/a.pdf")),
                         "Permission denied (/x/a.pdf).")

    def test_failed_checks_are_said_once(self):
        from postroom.ui.main_window import MainWindow
        said = []
        win = Mock(_failing=set())
        win._error = lambda e: said.append(str(e))
        win.say = said.append
        acct = Account(name="Personal", email="me@example.com")
        for _ in range(3):
            MainWindow._quiet_error(win, acct, ImapError("Postroom can't find imap.example.com."))
        self.assertEqual(said, ["Postroom can't find imap.example.com."])
        MainWindow._check_worked(win, acct)
        MainWindow._check_worked(win, acct)
        self.assertEqual(said[1:], ["Personal can be reached again"])


if __name__ == "__main__":
    unittest.main()
