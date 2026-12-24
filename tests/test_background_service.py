"""The background new-mail check as it really runs, in a private world of its own.

    python3 -m unittest tests.test_background_service

Each test gets its own folders (HOME, XDG_RUNTIME_DIR, XDG_CONFIG_HOME, XDG_CACHE_HOME),
its own D-Bus session bus and system bus (dbus-daemon with no services to start), a
stand-in notification service (tests/fake_notifications.py), stand-ins for spd-say and the
sound players that only write down what they were asked, and the test IMAP server
(tests/imap_server.py) on 127.0.0.1, with TLS when openssl can make a certificate. Nothing
reaches a real account, keyring, display, sound or screen reader.
"""
import imaplib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gi.repository import Gio, GLib

from postroom.config import APP_ID
from tests.imap_server import Server, make_cert

ROOT = Path(__file__).resolve().parent.parent
HAS_IDLE = hasattr(imaplib.IMAP4, "idle")   # Python 3.14 and later
BUS_CONF = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path={path}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""
# Start a desktop entry the way GNOME, MATE and the Sona desktop start the ones in
# ~/.config/autostart at login (GLib's desktop entry launcher). In a process of its own:
# that launcher joins the session bus, and GLib ends a process whose session bus goes away.
LOGIN = """
import sys
from gi.repository import Gio
try:
    import gi
    gi.require_version("GioUnix", "2.0")
    from gi.repository import GioUnix
    DesktopAppInfo = GioUnix.DesktopAppInfo
except (ImportError, ValueError):
    DesktopAppInfo = Gio.DesktopAppInfo
info = DesktopAppInfo.new_from_filename(sys.argv[1])
if info is None:
    sys.exit("not a valid desktop entry")
info.launch([], None)
"""
STAND_IN = """#!/bin/sh
printf '%s\\n' "$(basename "$0") $*" >> "{log}"
"""


def wait_for(what, timeout=10.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = what()
        if value:
            return value
        time.sleep(step)
    return what()


class Rig:
    """The private world one test runs in."""

    def __init__(self, notifier="test-notify", **server_args):
        base = tempfile.gettempdir()
        self.dir = Path(tempfile.mkdtemp(prefix="pr-bg-", dir=base if len(base) < 40 else "/tmp"))
        d = self.dir
        for sub in ("home", "run", "config", "cache", "data", "stand"):
            (d / sub).mkdir(mode=0o700)
        self.procs = []
        self.cert = make_cert(str(d))
        self.server = Server(cert=self.cert, **server_args)
        self.said = d / "said.log"
        self.notes = d / "notes.log"
        self.opened = d / "opened.log"
        for name in ("spd-say", "pw-play", "paplay", "aplay"):
            p = d / "stand" / name
            p.write_text(STAND_IN.format(log=self.said))
            p.chmod(0o755)
        # "postroom" by name, as an installed Postroom is (the login entry uses the name).
        p = d / "stand" / "postroom"
        p.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m postroom "$@"\n')
        p.chmod(0o755)
        self.session = self._bus("s")
        self.system = self._bus("y")
        env = {
            "HOME": str(d / "home"), "XDG_RUNTIME_DIR": str(d / "run"),
            "XDG_CONFIG_HOME": str(d / "config"), "XDG_CACHE_HOME": str(d / "cache"),
            "XDG_DATA_HOME": str(d / "data"),
            "PATH": f"{d / 'stand'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "DBUS_SESSION_BUS_ADDRESS": self.session, "DBUS_SYSTEM_BUS_ADDRESS": self.system,
            "PYTHONPATH": str(ROOT), "POSTROOM_NO_KEYRING": "1", "GSETTINGS_BACKEND": "memory",
            "NO_AT_BRIDGE": "1", "GTK_A11Y": "none", "PULSE_SERVER": "unix:/nonexistent",
            "POSTROOM_TEST_OPENED": str(self.opened), "POSTROOM_TEST_FAST": "3",
            "LANG": "C.UTF-8",
        }
        for keep in ("GI_TYPELIB_PATH", "XDG_DATA_DIRS", "LD_LIBRARY_PATH", "GIO_EXTRA_MODULES",
                     "TMPDIR"):
            if os.environ.get(keep):
                env[keep] = os.environ[keep]
        if self.cert:
            env["SSL_CERT_FILE"] = env["NIX_SSL_CERT_FILE"] = self.cert[0]
        self.env = env
        # Before anything starts: only the stand-ins can be reached, and no real display.
        for name in ("spd-say", "pw-play", "postroom"):
            found = shutil.which(name, path=env["PATH"])
            assert found == str(d / "stand" / name), f"{name} is not the stand-in: {found}"
        assert "DISPLAY" not in env and "WAYLAND_DISPLAY" not in env
        self.bus = Gio.DBusConnection.new_for_address_sync(
            self.session, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
            Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self.sysbus = Gio.DBusConnection.new_for_address_sync(
            self.system, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
            Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self._own(self.sysbus, "org.freedesktop.login1")
        if notifier:
            self.start_notifier(notifier)
        self.background = None
        self.accounts = []

    # -- the pieces -------------------------------------------------------------------------
    def _bus(self, name):
        conf = self.dir / f"{name}.conf"
        sock = self.dir / name
        conf.write_text(BUS_CONF.format(path=sock))
        p = subprocess.Popen(["dbus-daemon", f"--config-file={conf}", "--nofork",
                              "--print-address=1"], stdout=subprocess.PIPE, text=True,
                             env={"PATH": os.environ.get("PATH", "")})
        self.procs.append(p)
        return p.stdout.readline().strip()

    def _own(self, conn, name):
        conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                       "RequestName", GLib.Variant("(su)", (name, 4)), GLib.VariantType("(u)"),
                       Gio.DBusCallFlags.NONE, 2000, None)

    def _release(self, conn, name):
        conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                       "ReleaseName", GLib.Variant("(s)", (name,)), GLib.VariantType("(u)"),
                       Gio.DBusCallFlags.NONE, 2000, None)

    def start_notifier(self, name):
        p = subprocess.Popen([sys.executable, "-m", "tests.fake_notifications", str(self.notes), name],
                             cwd=ROOT, env=self.env, stdout=subprocess.PIPE, text=True)
        self.procs.append(p)
        assert p.stdout.readline().strip() == "ready"
        self.notifier = p

    def set_inhibited(self, on):
        self.bus.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                           "org.postroom.TestNotifications", "SetInhibited", GLib.Variant("(b)", (on,)),
                           None, Gio.DBusCallFlags.NONE, 2000, None)

    def invoke(self, nid):
        return self.bus.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                                  "org.postroom.TestNotifications", "Invoke", GLib.Variant("(u)", (nid,)),
                                  GLib.VariantType("(b)"), Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]

    def app_opens(self):
        self._own(self.bus, APP_ID)

    def app_closes(self):
        self._release(self.bus, APP_ID)

    def sleep(self, going):
        self.sysbus.emit_signal(None, "/org/freedesktop/login1", "org.freedesktop.login1.Manager",
                                "PrepareForSleep", GLib.Variant("(b)", (going,)))
        self.sysbus.flush_sync(None)

    # -- settings ---------------------------------------------------------------------------
    def config_dir(self):
        return self.dir / "config" / "postroom"

    def account(self, name, login, notify=True, password="secret", **extra):
        acct = {"name": name, "email": extra.pop("email", f"{login}@example.com"),
                "username": login, "imap_host": "127.0.0.1", "imap_port": self.server.port,
                "imap_security": "ssl", "id": f"id-{login}", "notify_closed": notify, **extra}
        self.accounts.append(acct)
        self.passwords({acct["id"]: password})
        return acct

    def passwords(self, entries):
        folder = self.config_dir()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = folder / "passwords.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        data.update(entries)
        path.write_text(json.dumps(data))
        path.chmod(0o600)

    def save(self, **settings):
        folder = self.config_dir()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = folder / "config.tmp"
        tmp.write_text(json.dumps({"accounts": self.accounts, "settings": settings}))
        tmp.replace(folder / "config.json")

    def sona_quiet(self, on):
        folder = self.dir / "config" / "sona"
        folder.mkdir(exist_ok=True)
        (folder / "notifications.json").write_text(json.dumps({"quiet": on}))

    # -- running ----------------------------------------------------------------------------
    def start(self, extra_env=None):
        env = dict(self.env, **(extra_env or {}))
        self.background = subprocess.Popen([sys.executable, "-m", "tests.bg_runner"], cwd=ROOT,
                                           env=env, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, text=True)
        self.procs.append(self.background)
        return self.background

    def ready(self, logins=1):
        """Wait until the check is connected and waiting (in IDLE where it can)."""
        if HAS_IDLE and self.server.idle:
            return wait_for(lambda: self.server.idling() >= logins)
        # Checking every few minutes: until that many looks have finished.
        return wait_for(lambda: self.server.commands.count("LOGOUT") >= logins)

    def stop(self):
        p = self.background
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()

    def notifications(self):
        if not self.notes.exists():
            return []
        return [json.loads(x) for x in self.notes.read_text().splitlines() if x.strip()]

    def said_lines(self):
        return self.said.read_text().splitlines() if self.said.exists() else []

    def spoken(self):
        return [x for x in self.said_lines() if x.startswith("spd-say ")]

    def chimes(self):
        return [x for x in self.said_lines() if x.split(" ")[0] in ("pw-play", "paplay", "aplay")]

    def log(self):
        p = self.dir / "cache" / "postroom" / "background.log"
        return p.read_text() if p.exists() else ""

    def close(self):
        self.stop()
        # A check started by a login entry is not one of ours by Popen: the one holding
        # this rig's lock, in this rig's folders, is.
        lock = self.dir / "cache" / "postroom" / "background.lock"
        try:
            pid = int(lock.read_text().strip() or 0)
            environ = Path(f"/proc/{pid}/environ").read_bytes()
        except (OSError, ValueError):
            pid, environ = 0, b""
        if pid and f"XDG_CACHE_HOME={self.dir / 'cache'}".encode() in environ.split(b"\0"):
            os.kill(pid, signal.SIGTERM)
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
            for stream in (p.stdout, p.stderr):
                if stream:
                    stream.close()
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@unittest.skipUnless(shutil.which("dbus-daemon"), "needs dbus-daemon for a private session bus")
class BackgroundServiceTest(unittest.TestCase):
    def rig(self, *args, **kw):
        rig = Rig(*args, **kw)
        self.addCleanup(rig.close)
        if rig.cert is None:
            self.skipTest("needs openssl to make the test server's certificate")
        return rig

    def login(self, entry, env):
        """Start a login entry. Its output goes to a file: the program it starts keeps
        running, and would hold a pipe open."""
        with tempfile.TemporaryFile("w+") as err:
            r = subprocess.run([sys.executable, "-c", LOGIN, str(entry)], env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                               timeout=30)
            err.seek(0)
            r.stderr = err.read()
        return r

    def assertTold(self, rig, count, timeout=8):
        got = wait_for(lambda: len(rig.notifications()) >= count, timeout)
        self.assertTrue(got, f"no notification; log:\n{rig.log()}")
        self.assertEqual(len(rig.notifications()), count, rig.notifications())

    def test_new_mail_is_told_once_and_opens_in_postroom(self):
        rig = self.rig()
        rig.server.add("Ann Lee <ann@example.com>", "Old news", seen=True)
        rig.server.add("Bob <bob@example.com>", "Older news")
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        time.sleep(0.5)
        self.assertEqual(rig.notifications(), [], "mail from before must not be told")
        started = time.monotonic()
        uid = rig.server.add("Zed Ray <zed@example.com>", "Fish & chips")
        self.assertTold(rig, 1)
        took = time.monotonic() - started
        note = rig.notifications()[0]
        self.assertEqual(note["app"], "Postroom")
        self.assertEqual(note["summary"], "New mail from Zed Ray")
        self.assertEqual(note["body"], "Fish &amp; chips")   # the service reads markup
        self.assertEqual(note["actions"], ["default", "Open the message"])
        self.assertEqual(note["hints"].get("suppress-sound"), True)
        self.assertEqual(note["hints"].get("desktop-entry"), APP_ID)
        self.assertTrue(wait_for(lambda: rig.spoken()), rig.said_lines())
        self.assertEqual(rig.spoken(), ["spd-say -P message -- New mail from Zed Ray: Fish & chips"])
        self.assertEqual(len(rig.chimes()), 1, rig.said_lines())
        if HAS_IDLE:
            self.assertLess(took, 3, "with IDLE, new mail is told at once")
            self.assertEqual(len(rig.server.logins), 1, "IDLE keeps one connection")
            self.assertIn("IDLE", rig.server.commands)
            # The IDLE is ended and started again from time to time (3 s here), on the
            # same connection.
            n = rig.server.commands.count("IDLE")
            self.assertTrue(wait_for(lambda: rig.server.commands.count("IDLE") > n, 8))
            self.assertEqual(len(rig.server.logins), 1)
        # Never twice, and never mail that was read already.
        rig.server.add("Me <me@example.com>", "Read elsewhere", seen=True)
        time.sleep(4)
        self.assertEqual(len(rig.notifications()), 1)
        # Activating the notification opens that message in Postroom, at the front.
        self.assertTrue(rig.invoke(note["id"]))
        self.assertTrue(wait_for(lambda: rig.opened.exists()), rig.log())
        opened = json.loads(rig.opened.read_text().splitlines()[0])
        self.assertEqual(opened["token"], "test-token")
        self.assertTrue(opened["uri"].startswith("postroom:open?"), opened)
        self.assertIn("account=id-me", opened["uri"])
        self.assertIn("folder=INBOX", opened["uri"])
        self.assertIn(f"uid={uid}", opened["uri"])
        # Started again (the next login): still nothing twice.
        rig.stop()
        rig.start()
        self.assertTrue(rig.ready(2 if not HAS_IDLE else 1), rig.log())
        time.sleep(1)
        self.assertEqual(len(rig.notifications()), 1)
        rig.server.add("Yve <yve@example.com>", "Second")
        self.assertTold(rig, 2)

    def test_without_idle_it_checks_every_few_minutes(self):
        rig = self.rig(idle=False)
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        rig.server.add("Zed Ray <zed@example.com>", "Hello")
        self.assertTold(rig, 1, timeout=10)
        self.assertNotIn("IDLE", rig.server.commands)
        self.assertGreaterEqual(len(rig.server.logins), 2, "it looked again")

    @unittest.skipUnless(HAS_IDLE, "IDLE needs Python 3.14's imaplib")
    def test_idle_named_only_after_signing_in(self):
        rig = self.rig(idle_after_login=True)
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        self.assertIn("IDLE", rig.server.commands)

    def test_sona_notifications_speak_and_do_not_disturb(self):
        rig = self.rig(notifier="sona-notify")
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        rig.server.add("Zed Ray <zed@example.com>", "Hello")
        self.assertTold(rig, 1)
        time.sleep(0.5)
        # The Sona desktop's notifications are spoken by the screen reader: not twice.
        self.assertEqual(rig.spoken(), [])
        self.assertEqual(len(rig.chimes()), 1)
        rig.sona_quiet(True)
        rig.server.add("Yve <yve@example.com>", "During do not disturb")
        self.assertTold(rig, 2)
        time.sleep(0.5)
        self.assertEqual(len(rig.chimes()), 1, "no sound while do not disturb is on")
        self.assertEqual(rig.spoken(), [])

    def test_do_not_disturb_of_other_desktops(self):
        rig = self.rig()
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        rig.set_inhibited(True)       # KDE Plasma's do not disturb
        rig.server.add("Zed Ray <zed@example.com>", "Quietly")
        self.assertTold(rig, 1)
        time.sleep(0.5)
        self.assertEqual((rig.spoken(), rig.chimes()), ([], []))
        rig.set_inhibited(False)
        rig.server.add("Yve <yve@example.com>", "Out loud")
        self.assertTold(rig, 2)
        self.assertTrue(wait_for(lambda: rig.spoken()))
        self.assertEqual(rig.spoken(), ["spd-say -P message -- New mail from Yve: Out loud"])
        self.assertEqual(len(rig.chimes()), 1)

    def test_quiet_while_the_window_is_open(self):
        from postroom.store import Store
        from tests.imap_server import make_message
        rig = self.rig()
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        rig.app_opens()
        self.assertTrue(wait_for(lambda: rig.server.connected() == 0), "it let go of the server")
        seen_in_app = rig.server.add("Ann <ann@example.com>", "Seen in the window")
        # The window had it in its cache, as it does when it shows the Inbox.
        from postroom.imap import parse_header_block
        store = Store(rig.dir / "cache" / "postroom" / "cache.db")
        store.reset_folder("id-me", "INBOX", rig.server.uidvalidity)
        raw = make_message("Ann <ann@example.com>", "Seen in the window")
        store.upsert([parse_header_block("id-me", "INBOX",
                                         f"1 (UID {seen_in_app} FLAGS ())".encode(),
                                         raw.split(b"\n\n")[0] + b"\n\n")])
        rig.server.add("Bob <bob@example.com>", "Came after the window last looked")
        time.sleep(2)
        self.assertEqual(rig.notifications(), [], "nothing while the window is open")
        self.assertEqual(rig.server.connected(), 0)
        rig.app_closes()
        self.assertTold(rig, 1)
        self.assertEqual(rig.notifications()[0]["summary"], "New mail from Bob")

    def test_switches_choose_the_accounts_and_off_stops_it(self):
        rig = self.rig()
        rig.account("Personal", "me")
        rig.account("Work", "work")
        rig.account("Old", "old", notify=None)   # not asked yet: not watched
        rig.save()
        p = rig.start()
        self.assertTrue(rig.ready(2), rig.log())
        time.sleep(1)
        self.assertEqual(sorted(set(rig.server.logins)), ["me", "work"])
        rig.accounts[1]["notify_closed"] = False
        rig.save()
        if HAS_IDLE:
            self.assertTrue(wait_for(lambda: rig.server.connected() == 1), rig.log())
        rig.server.add("Zed <zed@example.com>", "One account")
        self.assertTold(rig, 1)
        self.assertEqual(rig.notifications()[0]["summary"], "In Personal: New mail from Zed")
        rig.accounts[0]["notify_closed"] = False
        rig.save()
        self.assertTrue(wait_for(lambda: p.poll() is not None, 8), "it ends when all are off")
        self.assertEqual(rig.server.connected(), 0)
        # Started with every switch off, it ends at once.
        p = rig.start()
        self.assertEqual(p.wait(15), 0)

    def test_starts_at_login_and_at_once_and_stops_when_all_are_off(self):
        from postroom import autostart
        from postroom.config import Account, Config
        rig = self.rig()
        env = dict(rig.env)
        for k in ("POSTROOM_TEST_OPENED", "POSTROOM_TEST_FAST"):
            env.pop(k)
        with mock.patch.dict(os.environ, env, clear=True):
            entry = autostart.entry_path()
            self.assertEqual(entry, rig.dir / "config" / "autostart" /
                             "io.github.postroom.Postroom.Background.desktop")
            rig.account("Personal", "me", notify=False)
            rig.save()
            cfg = Config.load()
            autostart.apply(cfg, set())
            self.assertFalse(entry.exists(), "nothing at login while every switch is off")
            time.sleep(1)
            self.assertIsNone(autostart.running_pid())
            # Turned on: starts now, and at login from now on.
            cfg.accounts[0].notify_closed = True
            cfg.save()
            autostart.apply(cfg, set())
            text = entry.read_text()
            self.assertIn("Exec=postroom --background\n", text)
            self.assertIn("TryExec=postroom\n", text)
            self.assertIn("Name=Postroom new mail check\n", text)
            self.assertTrue(wait_for(autostart.running_pid, 10), rig.log())
            self.assertTrue(rig.ready(), rig.log())
            # The next login: the desktop starts the entry the way GNOME and MATE do.
            pid = autostart.running_pid()
            os.kill(pid, signal.SIGTERM)    # the check this test started
            self.assertTrue(wait_for(lambda: autostart.running_pid() is None, 10))
            logins = len(rig.server.logins)
            login = self.login(entry, env)
            self.assertEqual(login.returncode, 0, login.stderr)
            self.assertTrue(wait_for(lambda: len(rig.server.logins) > logins, 10), rig.log())
            self.assertTrue(wait_for(autostart.running_pid, 5))
            # All off: no longer at login, and stopped now.
            was = {a.id for a in cfg.accounts}
            cfg.accounts[0].notify_closed = False
            cfg.save()
            autostart.apply(cfg, was)
            self.assertFalse(entry.exists())
            self.assertTrue(wait_for(lambda: autostart.running_pid() is None, 10),
                            "it stopped: " + rig.log())
            self.assertTrue(wait_for(lambda: rig.server.connected() == 0, 5))
            # Without Postroom on the PATH, the entry names this Postroom in full.
            stand = str(rig.dir / "stand")
            os.environ["PATH"] = ":".join(x for x in env["PATH"].split(":") if x != stand)
            if shutil.which("postroom"):
                return   # an installed Postroom is on this computer's PATH
            path = autostart.write_entry()
            self.assertNotIn("TryExec", path.read_text())
            logins = len(rig.server.logins)
            cfg.accounts[0].notify_closed = True
            cfg.save()
            login = self.login(path, dict(env, PATH=os.environ["PATH"]))
            self.assertEqual(login.returncode, 0, login.stderr + path.read_text())
            self.assertTrue(wait_for(lambda: len(rig.server.logins) > logins, 10), rig.log())
            pid = wait_for(autostart.running_pid, 5)
            os.kill(pid, signal.SIGTERM)
            self.assertTrue(wait_for(lambda: autostart.running_pid() is None, 10))
            self.assertEqual(Account, type(cfg.accounts[0]))

    def test_survives_a_lost_network_and_sleep(self):
        rig = self.rig()
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        rig.server.offline = True
        rig.server.drop_all()
        rig.server.add("Zed <zed@example.com>", "Sent while offline")
        time.sleep(3)
        self.assertEqual(rig.notifications(), [])
        rig.server.offline = False
        self.assertTold(rig, 1, timeout=10)
        self.assertEqual(rig.log().count("WARNING"), 1, "a lost network is logged once: " + rig.log())
        # Going to sleep lets go of the connection; waking checks again.
        self.assertTrue(rig.ready(), rig.log())
        rig.sleep(True)
        self.assertTrue(wait_for(lambda: rig.server.connected() == 0, 5), rig.log())
        rig.server.add("Yve <yve@example.com>", "Sent while asleep")
        time.sleep(1.5)
        self.assertEqual(rig.server.connected(), 0)
        self.assertEqual(len(rig.notifications()), 1)
        rig.sleep(False)
        self.assertTold(rig, 2)
        self.assertEqual(rig.notifications()[1]["summary"], "New mail from Yve")

    def test_browser_sign_in_is_renewed(self):
        rig = self.rig(oauth_token="tok-1")
        token_file = rig.dir / "token"
        token_file.write_text("tok-1")
        acct = rig.account("Outlook", "me", email="me@outlook.com", auth="oauth2")
        rig.passwords({acct["id"] + ":oauth2": json.dumps({"refresh_token": "r1", "scope": ""})})
        rig.save()
        rig.start({"POSTROOM_TEST_OAUTH": str(token_file)})
        self.assertTrue(rig.ready(), rig.log())
        # The provider's token runs out, and the server ends the session (Microsoft does).
        rig.server.oauth_token = "tok-2"
        token_file.write_text("tok-2")
        rig.server.drop_all()
        self.assertTrue(wait_for(lambda: len(rig.server.logins) >= 2, 10), rig.log())
        self.assertGreaterEqual(len(Path(str(token_file) + ".count").read_text().split()), 2)
        rig.server.add("Zed <zed@example.com>", "After a new token")
        self.assertTold(rig, 1)

    def test_a_refused_password_is_not_tried_again_and_again(self):
        rig = self.rig()
        rig.account("Personal", "me", password="wrong")
        rig.save()
        rig.start({"POSTROOM_TEST_SIGN_IN_RETRY": "30"})
        self.assertTrue(wait_for(lambda: rig.server.refused >= 1), rig.log())
        # Not again: not after a while, nor when the window opens and closes, nor after
        # sleep, nor when the settings are saved for something else.
        time.sleep(1)
        rig.app_opens()
        time.sleep(1)
        rig.app_closes()
        time.sleep(1)
        rig.sleep(True)
        time.sleep(0.5)
        rig.sleep(False)
        time.sleep(1)
        rig.save(conversations=False)
        time.sleep(1.5)
        self.assertEqual(rig.server.refused, 1, "a refused password is not tried at once again")
        self.assertEqual(rig.server.logins, [])
        # A new password saved in Postroom is tried straight away.
        rig.passwords({"id-me": "secret"})
        rig.save()
        self.assertTrue(rig.ready(), rig.log())
        self.assertEqual(rig.server.refused, 1)

    @unittest.skipUnless(HAS_IDLE, "IDLE needs Python 3.14's imaplib")
    def test_a_server_that_forgets_to_tell_is_still_heard(self):
        rig = self.rig()
        rig.server.push_news = False
        rig.account("Personal", "me")
        rig.save()
        rig.start()
        self.assertTrue(rig.ready(), rig.log())
        rig.server.add("Zed <zed@example.com>", "Not announced by the server")
        # Seen at the end of the next IDLE (3 s here, 20 minutes for real), on the same connection.
        self.assertTold(rig, 1, timeout=10)
        self.assertEqual(len(rig.server.logins), 1)


if __name__ == "__main__":
    unittest.main()
