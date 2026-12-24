"""The background new-mail check's parts, against the in-memory fake server.

    python3 -m unittest tests.test_background

(tests/test_background_service.py runs the whole check, in a private session of its own.)
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["POSTROOM_PROFILE"] = tempfile.mkdtemp(prefix="postroom-bg-")
os.environ["POSTROOM_NO_KEYRING"] = "1"

from postroom import autostart, background, credentials, oauth2, passwords  # noqa: E402
from postroom.config import Account, Config, cache_dir, config_dir  # noqa: E402
from postroom.models import Message  # noqa: E402
from postroom.store import Store  # noqa: E402
from tests.fake_imap import FakeClient, Mailbox, _raw  # noqa: E402

background.ImapClient = FakeClient


class CheckerTest(unittest.TestCase):
    def setUp(self):
        FakeClient.mailbox = Mailbox()
        self.store = Store(cache_dir() / f"cache-{time.time_ns()}.db")
        self.acct = Account(name="Personal", email="me@gmail.com", notify_closed=True)
        passwords.store(self.acct.id, "x", "secret")
        self.checker = background.Checker(self.store)

    def add(self, uid, frm, subject, seen=False):
        return FakeClient.mailbox.add("INBOX", _raw(uid, frm, subject, "body", time.time(), f"t{uid}"),
                                      {"\\seen"} if seen else set(), f"t{uid}")

    def test_first_check_announces_nothing_then_only_new_unread(self):
        self.assertEqual(self.checker.check_account(self.acct), [])  # existing mail is old news
        self.add(900, "Zed Ray <zed@example.com>", "Hello")
        self.add(901, "Me <me@gmail.com>", "Already read", seen=True)
        new = self.checker.check_account(self.acct)
        self.assertEqual([m.subject for m in new], ["Hello"])
        self.assertEqual(self.checker.check_account(self.acct), [])  # not announced twice

    def test_starts_from_the_apps_cache(self):
        c = FakeClient(self.acct, "secret")
        _, uv = c.select("INBOX")
        top = max(FakeClient.mailbox.folders["INBOX"])
        self.store.reset_folder(self.acct.id, "INBOX", uv)
        self.store.upsert(c.fetch_headers("INBOX", f"{top}:{top}", by_uid=True))
        self.add(902, "Ann Lee <ann@example.com>", "New since the app closed")
        self.assertEqual([m.subject for m in self.checker.check_account(self.acct)],
                         ["New since the app closed"])

    def test_mail_the_window_already_had_is_not_told(self):
        self.checker.check_account(self.acct)
        uid = self.add(903, "Ann Lee <ann@example.com>", "Shown in the window")
        c = FakeClient(self.acct, "secret")
        _, uv = c.select("INBOX")
        self.store.reset_folder(self.acct.id, "INBOX", uv)
        self.store.upsert(c.fetch_headers("INBOX", f"{uid}:{uid}", by_uid=True))
        self.assertEqual(self.checker.check_account(self.acct), [])

    def test_the_inbox_by_its_own_name(self):
        from postroom.models import Folder
        self.assertEqual(self.checker.inbox(self.acct.id), "INBOX")
        self.store.save_folders(self.acct.id, [Folder("Inbox", "Inbox", "/", frozenset(), "inbox")])
        self.assertEqual(self.checker.inbox(self.acct.id), "Inbox")

    def test_a_new_uidvalidity_starts_again_quietly(self):
        self.checker.check_account(self.acct)
        FakeClient.mailbox.uidvalidity = 2
        self.add(904, "Zed Ray <zed@example.com>", "After the server renumbered")
        self.assertEqual(self.checker.check_account(self.acct), [])

    def test_removing_the_account_forgets_what_was_told(self):
        self.checker.check_account(self.acct)
        self.assertIsNotNone(self.store.meta(f"bg:{self.acct.id}"))
        self.store.forget_account(self.acct.id)
        self.assertIsNone(self.store.meta(f"bg:{self.acct.id}"))


class WordsTest(unittest.TestCase):
    m1 = Message(account_id="a", folder="INBOX", uid=1, subject="One", from_name="Ann", date_ts=1)
    m2 = Message(account_id="a", folder="INBOX", uid=2, subject="Two", from_name="Bob", date_ts=2)

    def test_message_text(self):
        self.assertEqual(background.message_text("Work", [self.m1, self.m2], True),
                         "In Work: 2 new messages, the latest from Bob")
        self.assertEqual(background.message_text("Work", [self.m1], False),
                         "New mail from Ann: One")

    def test_notification_words(self):
        self.assertEqual(background.note_text("Work", [self.m1], False, True),
                         ("New mail from Ann", "One"))
        self.assertEqual(background.note_text("Work", [self.m1, self.m2], True, True),
                         ("In Work: 2 new messages", "The latest from Bob: Two"))
        # "Say who new mail is from" off: only that there is mail.
        self.assertEqual(background.note_text("Work", [self.m1], False, False), ("New mail", ""))

    def test_kinds_of_failure(self):
        from postroom.imap import ImapError, SignInError
        self.assertEqual(background.failure_kind(SignInError("Sign-in failed: no")), "sign-in")
        self.assertEqual(background.failure_kind(ImapError("Postroom can't find x")), "network")
        self.assertEqual(background.failure_kind(OSError("reset")), "network")
        try:
            try:
                raise oauth2.OAuthUnreachable("Could not reach the sign-in server")
            except oauth2.OAuthError as e:
                raise credentials.CredentialError(str(e)) from e
        except credentials.CredentialError as e:
            self.assertEqual(background.failure_kind(e), "network",
                             "offline is not a refused sign-in")
        # No password found yet (a keyring that doesn't answer at login): tried again soon.
        self.assertEqual(background.failure_kind(credentials.CredentialError(
            "No password is saved for this account.")), "network")
        for kind, want in ((oauth2.OAuthRefused, "sign-in"), (oauth2.OAuthError, "network")):
            try:
                try:
                    raise kind("The provider refused: x")
                except oauth2.OAuthError as e:
                    raise credentials.CredentialError(str(e)) from e
            except credentials.CredentialError as e:
                self.assertEqual(background.failure_kind(e), want, kind.__name__)

    def test_a_connection_lost_while_signing_in_is_not_a_refused_password(self):
        import imaplib
        from postroom import imap

        class Conn:
            capabilities = ("IMAP4REV1",)

            def __init__(self, *a, **kw):
                pass

            def login(self, user, pw):
                raise imaplib.IMAP4.abort("socket error: EOF")

            def shutdown(self):
                pass
        acct = Account(name="P", email="me@example.com", imap_host="mail.example.com")
        with mock.patch.object(imap.imaplib, "IMAP4_SSL", Conn):
            with self.assertRaises(imap.ImapError) as caught:
                imap.ImapClient(acct, "pw").connect()
        self.assertNotIsInstance(caught.exception, imap.SignInError)
        self.assertEqual(background.failure_kind(caught.exception), "network")

    def test_news_kept_aside_by_imaplib_is_not_missed(self):
        from postroom import imap
        acct = Account(name="P", email="me@example.com")
        c = imap.ImapClient(acct, "pw")

        class Conn:
            untagged_responses = {"EXISTS": [b"5"]}

            def idle(self, duration=None):
                raise AssertionError("it should look at once, not wait")
        c.conn = Conn()
        self.assertTrue(c.wait_for_news(60))


class NetworkTest(unittest.TestCase):
    def test_down_twice_then_back_wakes_every_connection(self):
        service = background.Service(store=None, loop=None)
        kicked = []
        w = mock.Mock(failures=0)
        w.kick = lambda: kicked.append(1)
        service.watchers = {"a": w}
        service.online = True
        for available in (False, False, True):
            service._network(None, available)
        self.assertEqual(kicked, [1], "connections that looked fine may be dead after an outage")
        # The monitor only finding out at start (never down): only those waiting are woken.
        kicked.clear()
        service.online = False
        service._network(None, True)
        self.assertEqual(kicked, [])


class DoNotDisturbTest(unittest.TestCase):
    def test_sona_do_not_disturb(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d}):
            self.assertFalse(background.do_not_disturb())
            os.makedirs(f"{d}/sona")
            for text, quiet in (('{"quiet": true}', True), ('{"quiet": false}', False),
                                ("not json", False), ("[1]", False)):
                Path(f"{d}/sona/notifications.json").write_text(text)
                self.assertEqual(background.do_not_disturb(), quiet, text)


class SwitchSettingTest(unittest.TestCase):
    def test_accounts_from_before_are_undecided(self):
        path = config_dir() / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"accounts": [{"name": "Old", "email": "old@example.com"}]}))
        cfg = Config.load()
        self.assertIsNone(cfg.accounts[0].notify_closed)
        self.assertFalse(autostart.wanted(cfg))
        cfg.accounts[0].notify_closed = True
        cfg.save()
        self.assertIs(Config.load().accounts[0].notify_closed, True)
        self.assertTrue(autostart.wanted(Config.load()))

    def test_the_background_check_never_moves_a_damaged_settings_file(self):
        from postroom.config import DamagedConfig
        path = config_dir() / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{ damaged")
        with self.assertRaises(DamagedConfig):
            Config.load(keep_damaged=False)
        self.assertEqual(path.read_text(), "{ damaged", "left for the window to deal with")
        path.unlink()


class AutostartTest(unittest.TestCase):
    def setUp(self):
        autostart.remove_entry()
        self.started = []
        patcher = mock.patch.object(autostart, "start_now", lambda: self.started.append(1) or True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stopped = []
        patcher = mock.patch.object(autostart, "stop_running", lambda: self.stopped.append(1))
        patcher.start()
        self.addCleanup(patcher.stop)

    def cfg(self, *switches):
        return Config(accounts=[Account(name=f"A{i}", email=f"a{i}@example.com", id=f"a{i}",
                                        notify_closed=on) for i, on in enumerate(switches)])

    def test_a_test_profile_keeps_its_own_login_folder(self):
        self.assertEqual(autostart.autostart_dir(), Path(os.environ["POSTROOM_PROFILE"]) / "autostart")

    def test_on_writes_the_login_entry_and_starts_now(self):
        autostart.apply(self.cfg(None, True), set())
        self.assertTrue(autostart.entry_path().exists())
        self.assertEqual(self.started, [1])
        # A second switch turned on starts it again (it ends at once if already running).
        autostart.apply(self.cfg(True, True), {"a1"})
        self.assertEqual(self.started, [1, 1])
        # One of two turned off: it keeps running, for the other.
        autostart.apply(self.cfg(False, True), {"a0", "a1"})
        self.assertTrue(autostart.entry_path().exists())
        self.assertEqual((self.started, self.stopped), ([1, 1], []))

    def test_all_off_removes_the_login_entry_and_stops_it(self):
        autostart.apply(self.cfg(True), set())
        autostart.apply(self.cfg(False), {"a0"})
        self.assertFalse(autostart.entry_path().exists())
        self.assertEqual(self.stopped, [1])

    def test_nothing_turned_on_by_itself(self):
        autostart.apply(self.cfg(None, False), set())
        self.assertFalse(autostart.entry_path().exists())
        self.assertEqual(self.started, [])

    def test_an_entry_switched_off_in_startup_programs_stays_off(self):
        autostart.apply(self.cfg(True), set())
        path = autostart.entry_path()
        path.write_text(path.read_text() + "Hidden=true\n")   # what Sona Manager writes
        autostart.apply(self.cfg(True), {"a0"})                # saved again, nothing turned on
        self.assertIn("Hidden=true", path.read_text())

    def test_exec_line(self):
        with mock.patch.object(autostart.shutil, "which", lambda name: "/usr/bin/postroom"):
            self.assertEqual(autostart.exec_line(), ("postroom --background", "postroom"))
        with mock.patch.object(autostart.shutil, "which", lambda name: None):
            line, tryexec = autostart.exec_line()
        self.assertEqual(tryexec, "")
        self.assertTrue(line.endswith(" --background"), line)
        self.assertIn('"import runpy, sys;', line)
        self.assertEqual(autostart._exec_quote('a "b" $c'), '"a \\"b\\" \\$c"')
        self.assertEqual(autostart._exec_quote("100%"), '"100%%"')

    def test_no_pid_when_nothing_runs(self):
        self.assertIsNone(autostart.running_pid())


class OpenLinkTest(unittest.TestCase):
    def test_links_from_notifications(self):
        from postroom.app import message_link
        uri = background.open_uri("abc", "INBOX", 42, 7)
        self.assertEqual(message_link(uri), ("abc", "INBOX", 42, 7))
        # As GIO hands it over.
        self.assertEqual(message_link(uri.replace("postroom:", "postroom:///")), ("abc", "INBOX", 42, 7))
        self.assertEqual(message_link("postroom:open?account=a&uid=3"), ("a", "INBOX", 3, None))
        self.assertIsNone(message_link("mailto:ann@example.com"))
        self.assertIsNone(message_link("postroom:open?account=abc"))


class RotatedSignInTest(unittest.TestCase):
    """The window and the background check each keep the sign-in in memory. When the
    provider hands out a new refresh token to one, the other must use the saved one."""

    def test_the_newer_saved_sign_in_is_used(self):
        acct = Account(name="Outlook", email="me@outlook.com", auth="oauth2")
        credentials.save_oauth(acct, oauth2.Tokens("old"))
        # The other process renewed and saved a new refresh token meanwhile.
        passwords.store(credentials._key(acct.id), "x", oauth2.Tokens("new").dumps())
        used = []

        def post(url, form):
            used.append(form["refresh_token"])
            if form["refresh_token"] == "old":
                raise oauth2.OAuthError("The provider no longer accepts this sign-in. Sign in again.")
            return {"access_token": "token-2", "expires_in": 3600, "refresh_token": "newer"}
        with mock.patch.object(oauth2, "_post", post):
            self.assertEqual(credentials.secret(acct), "token-2")
        self.assertEqual(used, ["old", "new"])
        self.assertEqual(oauth2.Tokens.loads(passwords.lookup(credentials._key(acct.id))).refresh_token,
                         "newer")

    def test_offline_is_not_retried_with_the_saved_one(self):
        acct = Account(name="Outlook", email="me@outlook.com", auth="oauth2")
        credentials.save_oauth(acct, oauth2.Tokens("old"))

        def post(url, form):
            raise oauth2.OAuthUnreachable("Could not reach the sign-in server: offline")
        with mock.patch.object(oauth2, "_post", post), \
                self.assertRaises(credentials.CredentialError):
            credentials.secret(acct)


if __name__ == "__main__":
    unittest.main()
