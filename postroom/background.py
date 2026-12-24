"""Tell you about new mail while Postroom itself is closed: `postroom --background`.

Only accounts whose switch "Tell me about new mail when Postroom is closed" is on (File,
Edit Account) are watched, and the check runs only while at least one is on: it ends by
itself when the last one is turned off (autostart.py starts and stops it).

Each watched account's Inbox is opened read-only (IMAP EXAMINE); nothing on the server is
changed. Where the server and Python can (IMAP IDLE, Python 3.14 or later), the server tells
Postroom about new mail the moment it comes, and Postroom sleeps in between. Otherwise it
looks every few minutes (View, settings: check_minutes).

New mail is told with Postroom's chime, a desktop notification (activate it to open that
message in Postroom), and spoken words. Where the notification service speaks by itself (the
Sona desktop's), the words are its; otherwise they go to the screen reader (Sona's agent
speech socket) or to speech-dispatcher. Do not disturb is kept: then only the notification
is sent, and the notification service keeps it quietly. Nothing is said twice: not mail you
were told about before, nor mail the Postroom window already had.

While the Postroom window is open this stays quiet and holds no connection (the window tells
you itself), and carries on from the window's cache afterwards. A lost network, or the
computer sleeping, is waited out and checked again when it comes back. Only one copy runs.
"""
from __future__ import annotations

import fcntl
import imaplib
import json
import logging
import os
import shutil
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

from gi.repository import Gio, GLib

from . import autostart, credentials, oauth2, passwords, sounds
from .config import APP_ID, Account, Config, DamagedConfig, cache_dir, config_dir
from .imap import ImapClient, ImapError, SignInError
from .models import Message
from .store import Store

log = logging.getLogger("postroom.background")
INBOX = "INBOX"

#: One IDLE lasts this long, then Postroom ends it and starts the next (RFC 2177: under 29
#: minutes). In between, TCP keepalive (ImapClient.keep_alive) keeps the connection alive
#: for home routers and notices a dead one, without waking Postroom.
IDLE_SECONDS = 20 * 60
#: Waits after the server could not be reached, in seconds, longer each time. The network
#: coming back, or the computer waking, cuts a wait short.
RETRY = (15, 30, 60, 120, 300, 600, 900)
#: After the server refused the password: tried again only after this long, or as soon as
#: the account is changed in Postroom. Trying often can get an account locked.
SIGN_IN_RETRY = 30 * 60
#: A connection that worked this long before it was lost is tried again at once.
LASTED = 60

NOTIFICATIONS = "org.freedesktop.Notifications"
NOTIFICATIONS_PATH = "/org/freedesktop/Notifications"


# -- what to say ------------------------------------------------------------------------------
def latest(fresh: list[Message]) -> Message:
    return max(fresh, key=lambda m: (m.date_ts, m.uid))


def message_text(account_name: str, fresh: list[Message], several_accounts: bool) -> str:
    m = latest(fresh)
    who = m.from_name or m.from_addr or "unknown sender"
    where = f"In {account_name}: " if several_accounts else ""
    if len(fresh) == 1:
        return f"{where}New mail from {who}: {m.subject or 'no subject'}"
    return f"{where}{len(fresh)} new messages, the latest from {who}"


def note_text(account_name: str, fresh: list[Message], several_accounts: bool,
              say_who: bool) -> tuple[str, str]:
    """The notification's summary and body. Without "Say who new mail is from", only that
    there is new mail."""
    m = latest(fresh)
    who = m.from_name or m.from_addr or "unknown sender"
    where = f"In {account_name}: " if several_accounts else ""
    n = len(fresh)
    if not say_who:
        return where + ("New mail" if n == 1 else f"{n} new messages"), ""
    if n == 1:
        return f"{where}New mail from {who}", m.subject or "No subject"
    return f"{where}{n} new messages", f"The latest from {who}: {m.subject or 'no subject'}"


# -- Do not disturb ---------------------------------------------------------------------------
def _sona_quiet() -> bool:
    """The Sona desktop's do not disturb (Super+Control+N, sona-notify quiet on)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    try:
        with open(os.path.join(base, "sona", "notifications.json"), encoding="utf-8") as f:
            return json.load(f).get("quiet") is True
    except (OSError, ValueError, AttributeError):
        return False


def _gsettings_off(schema_id: str, key: str) -> bool:
    """True when a desktop's own "show notifications" setting is off (GNOME, Cinnamon)."""
    source = Gio.SettingsSchemaSource.get_default()
    schema = source.lookup(schema_id, True) if source else None
    if schema is None or not schema.has_key(key):
        return False
    try:
        return not Gio.Settings.new_full(schema, None, None).get_boolean(key)
    except (GLib.Error, TypeError):
        return False


def _has_owner(bus, name: str) -> bool:
    try:
        reply = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                              "NameHasOwner", GLib.Variant("(s)", (name,)),
                              GLib.VariantType("(b)"), Gio.DBusCallFlags.NONE, 2000, None)
        return reply.unpack()[0]
    except GLib.Error:
        return False


def do_not_disturb(bus=None) -> bool:
    """Whether the person asked for quiet: the Sona desktop's do not disturb, GNOME's and
    Cinnamon's notifications off, KDE Plasma's do not disturb (the notification service's
    Inhibited property), or Xfce's do not disturb."""
    if _sona_quiet():
        return True
    if _gsettings_off("org.gnome.desktop.notifications", "show-banners") or \
            _gsettings_off("org.cinnamon.desktop.notifications", "display-notifications"):
        return True
    if bus is None:
        return False
    if _has_owner(bus, NOTIFICATIONS):
        try:
            reply = bus.call_sync(NOTIFICATIONS, NOTIFICATIONS_PATH, "org.freedesktop.DBus.Properties",
                                  "Get", GLib.Variant("(ss)", (NOTIFICATIONS, "Inhibited")),
                                  GLib.VariantType("(v)"), Gio.DBusCallFlags.NO_AUTO_START, 1000,
                                  None)
            if reply.unpack()[0] is True:
                return True
        except GLib.Error:
            pass
    if _has_owner(bus, "org.xfce.Xfconf"):
        try:
            reply = bus.call_sync("org.xfce.Xfconf", "/org/xfce/Xfconf", "org.xfce.Xfconf",
                                  "GetProperty", GLib.Variant("(ss)", ("xfce4-notifyd", "/do-not-disturb")),
                                  GLib.VariantType("(v)"), Gio.DBusCallFlags.NO_AUTO_START, 1000,
                                  None)
            if reply.unpack()[0] is True:
                return True
        except GLib.Error:
            pass
    return False


# -- speaking ---------------------------------------------------------------------------------
def _to_reader(text: str) -> bool:
    """Give the words to the screen reader, as Sona's own notices do (Linda's and Orca's
    Sona add-ons listen on this socket). False when no screen reader took them."""
    folder = os.environ.get("XDG_RUNTIME_DIR")
    if not folder:
        return False
    request = json.dumps({"kind": "alert", "text": text, "source": "Postroom",
                          "pids": []}).encode() + b"\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            s.connect(os.path.join(folder, "sona-agent-speech.sock"))
            s.sendall(request)
            return s.recv(16) == b"ok\n"
    except OSError:
        return False


def say(text: str) -> None:
    if _to_reader(text):
        return
    if shutil.which("spd-say"):
        # "--": words that start with a dash are words, not an option.
        subprocess.Popen(["spd-say", "-P", "message", "--", text], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def open_in_postroom(uri: str, token: str | None) -> None:
    """Open Postroom's window at a message (app.py handles postroom:open links). The token,
    from the notification service, lets the window come to the front."""
    env = dict(os.environ)
    if token:
        env["XDG_ACTIVATION_TOKEN"] = token
        env["DESKTOP_STARTUP_ID"] = token
    autostart.spawn(autostart.command(uri), env)


def open_uri(account_id: str, folder: str, uid: int, uidvalidity: int) -> str:
    return "postroom:open?" + urllib.parse.urlencode(
        {"account": account_id, "folder": folder, "uid": uid, "uidvalidity": uidvalidity})


# -- what is new ------------------------------------------------------------------------------
class Checker:
    """What is new in an Inbox: newer than what was last told about here, and newer than
    what the Postroom window already has in its cache. Both live in cache.db."""

    def __init__(self, store: Store):
        self.store = store

    def inbox(self, acct_id: str) -> str:
        folders = self.store.load_folders(acct_id) or []
        return next((f.path for f in folders if f.special == "inbox"), INBOX)

    def _baseline(self, acct_id: str, inbox: str, uidvalidity: int) -> int | None:
        """The highest Inbox UID already known, from our own record or the app's cache."""
        mine = self.store.meta(f"bg:{acct_id}")
        last = None
        if mine:
            try:
                uv, uid = (int(x) for x in mine.split(":"))
            except ValueError:
                uv, uid = None, None
            if uv == uidvalidity:
                last = uid
        if self.store.uidvalidity(acct_id, inbox) == uidvalidity:
            cached = self.store.uids(acct_id, inbox)
            if cached:
                last = max(last or 0, cached[-1])
        return last

    def check(self, c: ImapClient, acct: Account, inbox: str, exists: int,
              uidvalidity: int) -> list[Message]:
        """New unread mail since last time, on an open connection with `inbox` selected.
        The very first check only notes where things are, and tells nothing."""
        last = self._baseline(acct.id, inbox, uidvalidity)
        key = f"bg:{acct.id}"
        if exists == 0:
            self.store.set_meta(key, f"{uidvalidity}:{last or 0}")
            return []
        if last is None:  # first run: start from the newest message, announce nothing
            newest = c.fetch_headers(inbox, f"{exists}:{exists}", by_uid=False)
            top = max((m.uid for m in newest), default=0)
            self.store.set_meta(key, f"{uidvalidity}:{top}")
            return []
        new = [m for m in c.fetch_headers(inbox, f"{last + 1}:*", by_uid=True) if m.uid > last]
        if new:
            self.store.set_meta(key, f"{uidvalidity}:{max(m.uid for m in new)}")
        return [m for m in new if not m.seen]

    def check_account(self, acct: Account) -> list[Message]:
        """Connect, check once, and leave (for one look, and for the tests)."""
        c = ImapClient(acct, lambda: credentials.secret(acct))
        try:
            c.connect()
            inbox = self.inbox(acct.id)
            exists, uidvalidity = c.select(inbox, readonly=True)
            return self.check(c, acct, inbox, exists, uidvalidity)
        finally:
            c.close()


def failure_kind(e: BaseException) -> str:
    """"sign-in" only when the mail server or the provider said no to the password or the
    sign-in. Anything else ("network") is tried again soon, waiting longer each time: a lost
    connection, a provider's server error, and no password found yet (at login the keyring
    may not answer at first)."""
    chain, seen = [], e
    while seen is not None and len(chain) < 8:
        chain.append(seen)
        seen = seen.__cause__ or seen.__context__
    if any(isinstance(x, (SignInError, oauth2.OAuthRefused)) for x in chain):
        return "sign-in"
    return "network"


def stored_secret(acct: Account) -> str:
    """A fingerprint of the saved password or browser sign-in, to tell when it changed.
    (Only the fingerprint is kept, never the password.)"""
    import hashlib
    key = acct.id + (":oauth2" if acct.auth == "oauth2" else "")
    try:
        saved = passwords.lookup(key) or ""
    except Exception:  # noqa: BLE001 - a keyring that doesn't answer: unknown
        saved = ""
    return hashlib.sha256(saved.encode()).hexdigest() if saved else ""


CONNECTION_FIELDS = ("email", "username", "imap_host", "imap_port", "imap_security", "auth")
ERRORS = (ImapError, credentials.CredentialError, OSError, ssl.SSLError, EOFError,
          imaplib.IMAP4.error)


# -- one account ------------------------------------------------------------------------------
class Watcher(threading.Thread):
    """Watches one account's Inbox, on a thread of its own: imaplib waits for the server."""

    def __init__(self, service: "Service", account: Account):
        super().__init__(name=f"watch-{account.id[:8]}", daemon=True)
        self.service = service
        self.account = account
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._client: ImapClient | None = None
        self.stopping = False
        self.paused = service.paused
        self.kicked = False
        self.failures = 0
        self.worked_at = 0.0      # when the connection now in use was checked first
        self.refused = False      # the last try was a refused sign-in
        self.refused_secret = ""  # a fingerprint of what was refused (stored_secret)
        self.retry_at = 0.0       # after a refusal: not before this (time.monotonic)
        self.idling = False       # for the tests: waiting in IMAP IDLE right now

    # -- from the main thread ---------------------------------------------------------------
    def stop(self) -> None:
        self.stopping = True
        self._interrupt()

    def pause(self, on: bool) -> None:
        if on != self.paused:
            self.paused = on
            self._interrupt()

    def kick(self, signed_in_changed: bool = False) -> None:
        """Look again now: the network came back, or the computer woke. After a refused
        sign-in only when its password or sign-in was really changed in Postroom."""
        if self.refused and not signed_in_changed:
            return
        if self.refused:
            self.retry_at = 0.0
        self.kicked = True
        self.failures = 0
        self._interrupt()

    def secret_changed(self) -> bool:
        """Whether the saved password or sign-in differs from the one refused."""
        return self.refused and stored_secret(self.account) != self.refused_secret

    def _interrupt(self) -> None:
        self._wake.set()
        with self._lock:
            c = self._client
        if c is not None:
            c.interrupt()

    # -- on its own thread ------------------------------------------------------------------
    def _ending(self) -> bool:
        return self.stopping or self.paused or self.kicked

    def _wait(self, seconds: float | None) -> None:
        self._wake.wait(seconds)
        self._wake.clear()

    def run(self) -> None:
        while not self.stopping:
            if self.paused:
                self._wait(None)
                continue
            # After a refused password: not again before the time is up (waking the computer
            # or closing the window doesn't count), unless it was changed meanwhile.
            left = self.retry_at - time.monotonic() if self.refused else 0
            if left > 0:
                self._wait(left)
                continue
            self.kicked = False
            self.worked_at = 0.0
            delay: float = 2
            try:
                polling = self._watch()
                self.failures = 0
                if polling:
                    delay = self.service.poll_seconds()
            except ERRORS as e:
                if self._ending():
                    delay = 0
                elif failure_kind(e) == "sign-in":
                    if not self.refused and not self.failures:
                        log.warning("%s: %s", self.account.name, e)
                    if self.account.auth == "oauth2" and not self.failures and not self.refused:
                        # A browser sign-in's token is fetched afresh next time: one more
                        # try soon, before taking it as refused.
                        self.failures = 1
                        delay = RETRY[0]
                    else:
                        self.refused = True
                        self.refused_secret = stored_secret(self.account)
                        self.retry_at = time.monotonic() + SIGN_IN_RETRY
                        delay = 0
                else:
                    # A connection that had worked for a while was lost: try again soon.
                    # One that keeps failing waits longer each time.
                    lasted = self.worked_at and time.monotonic() - self.worked_at > LASTED
                    if lasted:
                        self.failures = 0
                    if not self.failures:
                        log.warning("%s: %s", self.account.name, e)
                    delay = 2 if lasted else RETRY[min(self.failures, len(RETRY) - 1)]
                    self.failures += 1
            except Exception:  # noqa: BLE001 - a mistake in Postroom: keep going, slowly
                log.exception("%s: checking failed", self.account.name)
                delay = RETRY[-1]
            finally:
                self.idling = False
                with self._lock:
                    c, self._client = self._client, None
                if c is not None:
                    c.close()
            if not self._ending() and delay:
                self._wait(delay)

    def _watch(self) -> bool:
        """Connect, check, then wait for news (IDLE) until told to stop. Returns True when
        the server can't wait for news, so this has to look again later."""
        acct = self.account
        c = ImapClient(acct, lambda: credentials.secret(acct))
        with self._lock:
            self._client = c
        c.connect()
        if self._ending():
            return False
        c.learn_capabilities()
        idle = c.can_idle
        if idle:
            c.keep_alive()
        inbox = self.service.checker.inbox(acct.id)
        exists, uidvalidity = c.select(inbox, readonly=True)
        self._check(c, inbox, exists, uidvalidity)
        if self.failures or self.refused:
            log.info("%s: checking works again", acct.name)
        self.refused = False
        self.worked_at = time.monotonic()
        if not idle:
            return True
        while not self._ending():
            self.idling = True
            c.wait_for_news(IDLE_SECONDS)
            self.idling = False
            # Looked at also when the IDLE simply ran out (every 20 minutes): one small
            # question, so that nothing the server forgot to tell waits for the next mail.
            if not self._ending():
                exists, uidvalidity = c.select(inbox, readonly=True)
                self._check(c, inbox, exists, uidvalidity)
        return False

    def _check(self, c: ImapClient, inbox: str, exists: int, uidvalidity: int) -> None:
        fresh = self.service.checker.check(c, self.account, inbox, exists, uidvalidity)
        if fresh:
            acct = self.account
            GLib.idle_add(lambda: self.service.tell(acct, inbox, uidvalidity, fresh) and False)


# -- the whole service ------------------------------------------------------------------------
class Service:
    def __init__(self, store: Store, loop: GLib.MainLoop):
        self.store = store
        self.checker = Checker(store)
        self.loop = loop
        self.cfg = Config()
        self.watchers: dict[str, Watcher] = {}
        self.app_open = False
        self.asleep = False
        self.online = True
        self.went_down = False
        self.bus = None
        self.system_bus = None
        #: notification number -> (account id, folder, uid, uidvalidity, sender)
        self.notes: dict[int, tuple] = {}
        self.tokens: dict[int, str] = {}
        self._reload_timer = 0
        self._keep = []   # objects that must live as long as the service

    @property
    def paused(self) -> bool:
        return self.app_open or self.asleep

    def poll_seconds(self) -> int:
        return max(1, int(self.cfg.settings.check_minutes or 2)) * 60

    # -- starting and stopping --------------------------------------------------------------
    def start(self) -> None:
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as e:
            log.warning("no session bus, so no notifications: %s", e.message)
        if self.bus is not None:
            self.app_open = _has_owner(self.bus, APP_ID)
            self._keep.append(Gio.bus_watch_name_on_connection(
                self.bus, APP_ID, Gio.BusNameWatcherFlags.NONE,
                lambda *_: self._app(True), lambda *_: self._app(False)))
            self.bus.signal_subscribe(None, NOTIFICATIONS, None, NOTIFICATIONS_PATH, None,
                                      Gio.DBusSignalFlags.NONE, self._note_signal)
        try:
            self.system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            self.system_bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager",
                                             "PrepareForSleep", "/org/freedesktop/login1", None,
                                             Gio.DBusSignalFlags.NONE, self._sleep_signal)
        except GLib.Error:
            self.system_bus = None   # no logind: a dead connection is found by keepalive
        monitor = Gio.NetworkMonitor.get_default()
        self.online = monitor.get_network_available()
        monitor.connect("network-changed", self._network)
        self._keep.append(monitor)
        folder = config_dir()
        folder.mkdir(parents=True, exist_ok=True)
        dir_monitor = Gio.File.new_for_path(str(folder)).monitor_directory(
            Gio.FileMonitorFlags.WATCH_MOVES, None)
        dir_monitor.connect("changed", self._config_changed)
        self._keep.append(dir_monitor)
        self.reload()

    def stop(self) -> None:
        for w in self.watchers.values():
            w.stop()
        deadline = time.monotonic() + 5
        for w in self.watchers.values():
            w.join(max(0.0, deadline - time.monotonic()))
        self.watchers.clear()

    def reload(self) -> None:
        """Read the settings again: follow the switches."""
        self._reload_timer = 0
        try:
            cfg = Config.load(keep_damaged=False)
        except DamagedConfig as e:
            log.warning("the settings file could not be read (%s); carrying on as before", e)
            return GLib.SOURCE_REMOVE
        self.cfg = cfg
        wanted = {a.id: a for a in cfg.accounts if a.notify_closed is True}
        if not wanted:
            log.info("no account has \"Tell me about new mail when Postroom is closed\" on: stopping")
            self.loop.quit()
            return GLib.SOURCE_REMOVE
        for acct_id, w in list(self.watchers.items()):
            new = wanted.get(acct_id)
            if new is None or any(getattr(new, f) != getattr(w.account, f) for f in CONNECTION_FIELDS):
                w.stop()
                del self.watchers[acct_id]
            else:
                w.account = new
                if w.secret_changed():
                    # A new password or sign-in was saved in Postroom: try it now.
                    w.kick(signed_in_changed=True)
        for acct_id, a in wanted.items():
            if acct_id not in self.watchers:
                w = self.watchers[acct_id] = Watcher(self, a)
                w.start()
        log.info("watching %d account%s", len(self.watchers), "s" if len(self.watchers) != 1 else "")
        return GLib.SOURCE_REMOVE

    def _config_changed(self, _monitor, file, other, _event) -> None:
        names = {f.get_basename() for f in (file, other) if f is not None}
        if "config.json" not in names:
            return
        if self._reload_timer:
            GLib.source_remove(self._reload_timer)
        self._reload_timer = GLib.timeout_add(300, self.reload)

    def _update_pause(self) -> None:
        for w in self.watchers.values():
            w.pause(self.paused)

    def _app(self, is_open: bool) -> None:
        if is_open != self.app_open:
            log.info("the Postroom window %s", "opened: quiet until it closes" if is_open else "closed")
        self.app_open = is_open
        self._update_pause()

    def _sleep_signal(self, _c, _sender, _path, _iface, _signal, params) -> None:
        if params.unpack()[0]:
            # Going to sleep: let go of the connections, which won't survive it.
            self.asleep = True
            self._update_pause()
            return
        self.asleep = False
        log.info("the computer woke up: checking again")
        for w in self.watchers.values():
            if w.paused and not self.app_open:
                w.failures = 0
                w.pause(False)
            elif not w.paused:
                w.kick()

    def _network(self, _monitor, available: bool) -> None:
        if not available:
            # (It may say so more than once while the network is gone.)
            self.went_down = self.went_down or self.online
            self.online = False
            return
        came_back = not self.online
        self.online = True
        if not came_back:
            return
        # Back after it was really gone: every connection may be dead, look again. (The
        # monitor may also only now have found out at start; then only those waiting to
        # try again are woken.)
        down, self.went_down = self.went_down, False
        waiting = [w for w in self.watchers.values() if w.failures or down]
        if waiting:
            log.info("the network is back: checking again")
        for w in waiting:
            w.kick()

    # -- telling ----------------------------------------------------------------------------
    def _server(self):
        """(owner, name, capabilities) of the notification service, or None."""
        if self.bus is None:
            return None
        try:
            owner = self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                       "org.freedesktop.DBus", "GetNameOwner",
                                       GLib.Variant("(s)", (NOTIFICATIONS,)), GLib.VariantType("(s)"),
                                       Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
            name = self.bus.call_sync(owner, NOTIFICATIONS_PATH, NOTIFICATIONS, "GetServerInformation",
                                      None, GLib.VariantType("(ssss)"), Gio.DBusCallFlags.NONE,
                                      2000, None).unpack()[0]
            caps = self.bus.call_sync(owner, NOTIFICATIONS_PATH, NOTIFICATIONS, "GetCapabilities",
                                      None, GLib.VariantType("(as)"), Gio.DBusCallFlags.NONE,
                                      2000, None).unpack()[0]
        except GLib.Error:
            return None
        return owner, name, set(caps)

    def tell(self, acct: Account, inbox: str, uidvalidity: int, fresh: list[Message]) -> None:
        w = self.watchers.get(acct.id)
        if w is None or w.stopping:
            return   # its switch was turned off a moment ago
        s = self.cfg.settings
        several = len(self.cfg.accounts) > 1
        quiet = do_not_disturb(self.bus)
        server = self._server()
        log.info("%s: %d new%s", acct.name, len(fresh), " (do not disturb)" if quiet else "")
        speaks_itself = False
        if server is not None:
            owner, name, caps = server
            # Sona's notifications are read by the screen reader as they come.
            speaks_itself = name == "sona-notify"
            summary, body = note_text(acct.name, fresh, several, s.new_mail_announce)
            if "body-markup" in caps:
                body = GLib.markup_escape_text(body)
            actions = ["default", "Open the message"] if "actions" in caps else []
            hints = {"desktop-entry": GLib.Variant("s", APP_ID),
                     "category": GLib.Variant("s", "email.arrived"),
                     # Postroom plays its own chime (or none, as you chose).
                     "suppress-sound": GLib.Variant("b", True),
                     "urgency": GLib.Variant("y", 1)}
            try:
                nid = self.bus.call_sync(owner, NOTIFICATIONS_PATH, NOTIFICATIONS, "Notify",
                                         GLib.Variant("(susssasa{sv}i)", ("Postroom", 0, "mail-unread",
                                                                          summary, body, actions,
                                                                          hints, -1)),
                                         GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000,
                                         None).unpack()[0]
                if actions:
                    if len(self.notes) > 200:
                        self.notes.pop(next(iter(self.notes)))
                    self.notes[nid] = (acct.id, inbox, latest(fresh).uid, uidvalidity, owner)
            except GLib.Error as e:
                log.warning("the notification could not be sent: %s", e.message)
                speaks_itself = False
        if quiet:
            return
        if s.new_mail_sound:
            sounds.play_new_mail()
        if s.new_mail_announce and not speaks_itself:
            say(message_text(acct.name, fresh, several))

    def _note_signal(self, _c, sender, _path, _iface, signal_name, params) -> None:
        if signal_name == "ActivationToken":
            nid, token = params.unpack()
            if nid in self.notes:
                self.tokens[nid] = token
        elif signal_name == "ActionInvoked":
            nid, key = params.unpack()
            note = self.notes.get(nid)
            if note is None or note[4] != sender or key != "default":
                return
            acct_id, folder, uid, uidvalidity, _owner = note
            log.info("opening a message in Postroom")
            try:
                open_in_postroom(open_uri(acct_id, folder, uid, uidvalidity), self.tokens.get(nid))
            except OSError as e:
                log.warning("Postroom could not be started: %s", e)
        elif signal_name == "NotificationClosed":
            nid = params.unpack()[0]
            self.notes.pop(nid, None)
            self.tokens.pop(nid, None)


# -- the program ------------------------------------------------------------------------------
def _take_lock(wait: float = 20.0):
    """The one-copy lock, with our process number in it. A copy still ending (a switch was
    turned off and on again quickly) is waited for a little."""
    lock = open(autostart.lock_path(), "a+")
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() > deadline:
                lock.close()
                return None
            time.sleep(0.5)
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()
    return lock


def run() -> int:
    for d in (config_dir(), cache_dir()):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    lock = _take_lock()
    if lock is None:
        print("Postroom's background check is already running.")
        return 0
    logging.getLogger().handlers.clear()
    logging.basicConfig(filename=cache_dir() / "background.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        on = autostart.wanted(Config.load(keep_damaged=False))
    except DamagedConfig:
        on = False
    if not on:
        log.info("no account has \"Tell me about new mail when Postroom is closed\" on: "
                 "nothing to do")
        print("No account has \"Tell me about new mail when Postroom is closed\" on, "
              "so there is nothing to check. Turn it on in Postroom: File, Edit Account.")
        return 0
    log.info("started")
    loop = GLib.MainLoop()
    service = Service(Store(cache_dir() / "cache.db"), loop)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda *_: loop.quit() or False)
    GLib.idle_add(lambda: service.start() or False)
    loop.run()
    service.stop()
    log.info("stopped")
    lock.close()
    return 0


def main() -> int:
    return run()
