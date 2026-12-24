"""A small synchronous IMAP client on top of imaplib. Run it from a worker thread."""
from __future__ import annotations

import email
import imaplib
import logging
import re
import socket
import ssl
import time
from email import policy
from email.utils import getaddresses, parsedate_to_datetime

from . import utf7
from .config import Account
from .mime import header_text
from .models import Folder, Message

log = logging.getLogger(__name__)

HEADER_FIELDS = ("FROM TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES CONTENT-TYPE")

_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<delim>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.*)$')
_UID_RE = re.compile(rb"\bUID (\d+)")
_FLAGS_RE = re.compile(rb"\bFLAGS \(([^)]*)\)")
_THRID_RE = re.compile(rb"\bX-GM-THRID (\d+)")
_SIZE_RE = re.compile(rb"\bRFC822\.SIZE (\d+)")
_STATUS_RE = re.compile(rb"\((.*)\)\s*$")

NETWORK_ERRORS = (imaplib.IMAP4.abort, OSError, ssl.SSLError, socket.timeout, EOFError)

_SPECIAL_FLAGS = {
    "\\inbox": "inbox", "\\sent": "sent", "\\drafts": "drafts", "\\trash": "trash",
    "\\junk": "junk", "\\all": "all", "\\archive": "archive", "\\flagged": "flagged",
    "\\important": "important",
}
_SPECIAL_NAMES = {
    "sent": "sent", "sent mail": "sent", "sent items": "sent", "sent messages": "sent",
    "drafts": "drafts",
    "trash": "trash", "deleted items": "trash", "deleted messages": "trash", "junk": "junk",
    "spam": "junk", "junk e-mail": "junk", "archive": "archive",
}


class ImapError(Exception):
    pass


class SignInError(ImapError):
    """The server refused the password or sign-in. Trying again at once won't help, and
    many tries in a row can get an account locked."""


def network_problem(host: str, e: BaseException) -> str:
    """Say in plain words why a mail server could not be reached or stopped answering."""
    if isinstance(e, ssl.SSLCertVerificationError):
        reason = getattr(e, "verify_message", "") or str(e)
        return (f"The security certificate of {host} could not be checked ({reason}), so "
                "Postroom did not connect. Check the server name in Edit Account.")
    if isinstance(e, socket.gaierror):
        return f"Postroom can't find {host}. Check that this computer is online."
    if isinstance(e, (socket.timeout, TimeoutError)):
        return f"{host} didn't answer in time. Postroom will try again."
    if isinstance(e, ConnectionRefusedError):
        return (f"{host} refused the connection. Check the server name and port in "
                "Edit Account.")
    if isinstance(e, (ConnectionError, EOFError, imaplib.IMAP4.abort)):
        return f"The connection to {host} was lost. Postroom will try again."
    return f"Could not reach {host}: {e}"


class MessageGone(ImapError):
    """The message was moved or deleted on the server (for example Gmail emptying Spam)."""


def quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(b: bytes) -> str:
    s = b.decode("utf-8", "replace").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = re.sub(r'\\(.)', r'\1', s[1:-1])
    return s


def parse_list_line(line) -> Folder | None:
    if isinstance(line, tuple):  # name sent as a literal
        meta, name_b = line
        m = _LIST_RE.match(meta.rstrip() + b" X")
        if not m:
            return None
        raw_name = name_b.decode("utf-8", "replace")
    else:
        if not line:
            return None
        m = _LIST_RE.match(line)
        if not m:
            return None
        raw_name = _unquote(m.group("name"))
    flags = frozenset(f.lower() for f in m.group("flags").decode().split())
    d = m.group("delim")
    delim = None if d == b"NIL" else _unquote(d)
    leaf = raw_name.rsplit(delim, 1)[-1] if delim else raw_name
    special = None
    if raw_name.upper() == "INBOX":
        special = "inbox"
    else:
        for f in flags:
            if f in _SPECIAL_FLAGS:
                special = _SPECIAL_FLAGS[f]
                break
        parent = raw_name.rsplit(delim, 1)[0] if delim and delim in raw_name else ""
        if special is None and parent.upper() in ("", "INBOX"):
            special = _SPECIAL_NAMES.get(utf7.decode(leaf).lower())
    name = "Inbox" if special == "inbox" else utf7.decode(leaf)
    return Folder(path=raw_name, name=name, delimiter=delim, flags=flags, special=special)


def iter_fetch(data):
    """Yield (metadata bytes, literal bytes or None) for each message in a FETCH response.

    imaplib returns [(prefix, literal), b' FLAGS (...))', ...]; items after the literal land
    in the following bytes element, so it is joined onto the metadata.
    """
    i = 0
    while i < len(data):
        item = data[i]
        if isinstance(item, tuple):
            meta, lit = item[0], item[1]
            if i + 1 < len(data) and isinstance(data[i + 1], bytes):
                meta += data[i + 1]
                i += 1
            yield meta, lit
        elif isinstance(item, bytes) and item.strip() not in (b"", b")"):
            yield item, None
        i += 1


def _flags(meta: bytes) -> set[str] | None:
    m = _FLAGS_RE.search(meta)
    if not m:
        return None
    return {f.lower() for f in m.group(1).decode("utf-8", "replace").split()}


def _addr_list(value: str) -> list[tuple[str, str]]:
    try:
        return [(n, a) for n, a in getaddresses([value]) if n or a]
    except Exception:  # noqa: BLE001 - malformed header
        return []


#: Dates outside 1970 to 2100 are taken as nonsense (a sender can write any date at all) and
#: the day the server received the message is used instead.
_LATEST_DATE = 4102444800.0


def parse_header_block(account_id: str, folder: str, meta: bytes, header: bytes) -> Message | None:
    m = _UID_RE.search(meta)
    if not m:
        return None
    # Header by header, each with its own fallback (see mime.header_text): one broken
    # header in one message used to stop the whole folder from updating.
    h = email.message_from_bytes(header or b"", policy=policy.default)
    subject, frm, to, cc = (header_text(h, k) for k in ("Subject", "From", "To", "Cc"))
    date_hdr, ctype = header_text(h, "Date"), header_text(h, "Content-Type").lower()
    msgid, irt, refs = (header_text(h, k) for k in ("Message-ID", "In-Reply-To", "References"))
    senders = _addr_list(frm)
    from_name, from_addr = senders[0] if senders else ("", frm)
    ts = 0.0
    try:
        ts = parsedate_to_datetime(date_hdr).timestamp() if date_hdr else 0.0
    except (TypeError, ValueError, IndexError, OverflowError):
        ts = 0.0
    if not 0 < ts < _LATEST_DATE:
        ts = 0.0
    if not ts:
        it = imaplib.Internaldate2tuple(meta)
        ts = time.mktime(it) if it else 0.0
    size = _SIZE_RE.search(meta)
    thr = _THRID_RE.search(meta)
    return Message(
        account_id=account_id, folder=folder, uid=int(m.group(1)),
        subject=" ".join(subject.split()), from_name=from_name.strip(), from_addr=from_addr.strip(),
        to=to, cc=cc, date_ts=ts, flags=_flags(meta) or set(),
        size=int(size.group(1)) if size else 0,
        has_attachment=ctype.startswith("multipart/mixed") or "name=" in ctype,
        message_id=msgid.strip(), in_reply_to=irt.strip(), references=" ".join(refs.split()),
        thread_id=thr.group(1).decode() if thr else "",
    )


class ImapClient:
    def __init__(self, account: Account, secret):
        """`secret` is the password or access token, or a function returning it (so a
        reconnect an hour later gets a fresh browser sign-in token)."""
        self.account = account
        self._secret = secret if callable(secret) else (lambda: secret)
        self.conn: imaplib.IMAP4_SSL | None = None
        self.caps: set[str] = set()
        self.selected: str | None = None
        self.last_used = 0.0

    # -- connection -------------------------------------------------------------------------
    def connect(self) -> None:
        try:
            ctx = ssl.create_default_context()
            if self.account.imap_security == "starttls":
                conn = imaplib.IMAP4(self.account.imap_host, self.account.imap_port, timeout=30)
                try:
                    conn.starttls(ssl_context=ctx)
                except Exception:
                    # Don't leave the unencrypted connection open behind us.
                    try:
                        conn.shutdown()
                    except Exception:  # noqa: BLE001
                        pass
                    raise
            else:
                conn = imaplib.IMAP4_SSL(self.account.imap_host, self.account.imap_port,
                                         ssl_context=ctx, timeout=30)
        except (OSError, ssl.SSLError, imaplib.IMAP4.error) as e:
            raise ImapError(network_problem(self.account.imap_host, e)) from e
        try:
            from .credentials import CredentialError
            try:
                secret = self._secret()
            except CredentialError as e:
                conn.logout()
                raise ImapError(str(e)) from e
            if self.account.auth == "oauth2":
                from .oauth2 import xoauth2
                conn.authenticate("XOAUTH2", lambda _: xoauth2(self.account.login, secret).encode())
            else:
                conn.login(self.account.login, secret)
        except imaplib.IMAP4.abort as e:
            # The connection was lost while signing in: the network, not the password.
            # (abort is a kind of IMAP4.error, so it is caught first.)
            try:
                conn.shutdown()
            except Exception:  # noqa: BLE001
                pass
            raise ImapError(network_problem(self.account.imap_host, e)) from e
        except imaplib.IMAP4.error as e:
            if self.account.auth == "oauth2":
                from .credentials import invalidate
                invalidate(self.account)
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
            msg = e.args[0].decode() if e.args and isinstance(e.args[0], bytes) else str(e)
            raise SignInError(f"Sign-in failed: {msg}") from e
        self.conn = conn
        self.caps = {c.upper() for c in conn.capabilities}
        self.selected = None

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.logout()
            except Exception:  # noqa: BLE001
                pass
        self.conn = None
        self.selected = None

    def _c(self) -> imaplib.IMAP4_SSL:
        if self.conn is None:
            self.connect()
        self.last_used = time.monotonic()
        return self.conn

    #: A connection unused for this long is checked before something is changed on the
    #: server: servers and home routers drop quiet connections without a word.
    QUIET_TIME = 30

    def check_alive(self) -> None:
        """Make sure the connection still works, reconnecting if it was dropped. Used
        before a change (move, delete) that can't simply be tried twice."""
        if self.conn is None or time.monotonic() - self.last_used < self.QUIET_TIME:
            return
        try:
            self.conn.noop()
            self.last_used = time.monotonic()
        except NETWORK_ERRORS:
            self.close()

    @staticmethod
    def _ok(res, what: str):
        typ, data = res
        if typ != "OK":
            detail = data[0].decode("utf-8", "replace") if data and isinstance(data[0], bytes) else ""
            raise ImapError(f"{what} failed: {detail}")
        return data

    @property
    def is_gmail(self) -> bool:
        return "X-GM-EXT-1" in self.caps

    # -- waiting for news (IMAP IDLE, RFC 2177) ---------------------------------------------
    @property
    def can_idle(self) -> bool:
        """Whether the server can tell us about new mail as it comes. Needs Python 3.14's
        imaplib (IMAP4.idle); older Pythons check every few minutes instead."""
        return "IDLE" in self.caps and hasattr(imaplib.IMAP4, "idle")

    def learn_capabilities(self) -> None:
        """Ask again what the server can do. Some servers (iCloud's, for one) name IDLE only
        after signing in, and imaplib keeps only the list from before."""
        c = self._c()
        if "IDLE" in self.caps:
            return
        typ, data = c.capability()
        if typ == "OK" and data and isinstance(data[-1], bytes):
            words = data[-1].decode("ascii", "replace").upper().split()
            c.capabilities = tuple(words)
            self.caps = set(words)

    def keep_alive(self, idle: int = 120, interval: int = 30, count: int = 4) -> None:
        """Let the system, not Postroom, check a quiet connection now and then (TCP
        keepalive). Home routers forget connections that say nothing for a while, and after
        sleep or a network change a dead one is noticed within a few minutes. Postroom itself
        sleeps meanwhile."""
        sock = self._c().socket()
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for name, value in (("TCP_KEEPIDLE", idle), ("TCP_KEEPINTVL", interval),
                                ("TCP_KEEPCNT", count)):
                if hasattr(socket, name):
                    sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
        except OSError:
            pass

    def wait_for_news(self, seconds: float) -> bool:
        """IDLE on the selected folder for up to `seconds`. True as soon as the server says
        the folder changed (new mail, most likely), False when the time is up. A connection
        that is lost, or that the server ends, raises imaplib's abort or OSError."""
        conn = self._c()
        # News that came while something else was asked (it arrives as "* N EXISTS" during
        # the last FETCH, and imaplib keeps it aside): look now instead of waiting.
        if conn.untagged_responses.pop("EXISTS", None):
            return True
        with conn.idle(duration=seconds) as idler:
            for typ, _data in idler:
                if typ in ("EXISTS", "RECENT"):
                    return True
                if typ == "BYE":
                    raise imaplib.IMAP4.abort("the server ended the connection")
        self.last_used = time.monotonic()
        return False

    def interrupt(self) -> None:
        """From another thread: end whatever this connection is waiting for, at once. The
        thread using it then gets an error and leaves it."""
        conn = self.conn
        sock = conn.socket() if conn is not None else None
        if sock is None:
            return
        try:
            # The plain socket's shutdown, under any TLS: it wakes a thread blocked reading.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass

    # -- folders ----------------------------------------------------------------------------
    def list_folders(self) -> list[Folder]:
        data = self._ok(self._c().list(), "Listing folders")
        return [f for f in (parse_list_line(x) for x in data) if f]

    def status(self, path: str) -> tuple[int, int]:
        data = self._ok(self._c().status(quote(path), "(MESSAGES UNSEEN)"), "Status")
        m = _STATUS_RE.search(data[0] if isinstance(data[0], bytes) else data[0][0])
        vals = m.group(1).decode().split() if m else []
        d = dict(zip(vals[::2], vals[1::2]))
        return int(d.get("MESSAGES", 0)), int(d.get("UNSEEN", 0))

    def select(self, path: str, readonly: bool = False) -> tuple[int, int]:
        """Open a folder; `readonly` uses EXAMINE, so nothing in it can change."""
        c = self._c()
        data = self._ok(c.select(quote(path), readonly=readonly), f"Opening {path}")
        self.selected = path
        exists = int(data[0] or 0)
        # imaplib leaves the count it just gave us in its list: taken out, so that only news
        # that comes later is found there (wait_for_news).
        c.untagged_responses.pop("EXISTS", None)
        uv = c.untagged_responses.pop("UIDVALIDITY", [b"0"])[-1]
        return exists, int(uv)

    def ensure_selected(self, path: str) -> None:
        if self.selected != path:
            self.select(path)

    # -- messages ---------------------------------------------------------------------------
    def _fetch_items(self) -> str:
        extra = " X-GM-THRID" if self.is_gmail else ""
        return f"(UID FLAGS INTERNALDATE RFC822.SIZE{extra} BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])"

    def fetch_headers(self, folder: str, msg_set: str, by_uid: bool) -> list[Message]:
        c = self._c()
        self.ensure_selected(folder)
        if by_uid:
            data = self._ok(c.uid("FETCH", msg_set, self._fetch_items()), "Fetching headers")
        else:
            data = self._ok(c.fetch(msg_set, self._fetch_items()), "Fetching headers")
        out = []
        for meta, lit in iter_fetch(data):
            if lit is None:
                continue
            try:
                msg = parse_header_block(self.account.id, folder, meta, lit)
            except Exception:  # noqa: BLE001 - one bad message must not hide the folder
                log.exception("reading the headers of a message in %s failed", folder)
                uid = _UID_RE.search(meta)
                msg = Message(account_id=self.account.id, folder=folder, uid=int(uid.group(1)),
                              subject="(Postroom couldn't read this message's headers)",
                              flags=_flags(meta) or set()) if uid else None
            if msg:
                out.append(msg)
        return out

    def search_uids(self, folder: str, criteria: bytes = b"ALL") -> list[int]:
        c = self._c()
        self.ensure_selected(folder)
        # Bytes let imaplib transmit UTF-8 search text without ASCII re-encoding.
        charset = ("CHARSET", "UTF-8") if not criteria.isascii() else ()
        data = self._ok(c.uid("SEARCH", *charset, criteria), "Searching messages")
        return sorted({int(u) for line in data if isinstance(line, bytes) for u in line.split()})

    def fetch_flags(self, folder: str, uid_set: str) -> dict[int, set[str]]:
        c = self._c()
        self.ensure_selected(folder)
        data = self._ok(c.uid("FETCH", uid_set, "(UID FLAGS)"), "Fetching flags")
        out = {}
        for meta, _ in iter_fetch(data):
            u, f = _UID_RE.search(meta), _flags(meta)
            if u and f is not None:
                out[int(u.group(1))] = f
        return out

    def fetch_body(self, folder: str, uid: int) -> bytes:
        c = self._c()
        self.ensure_selected(folder)
        data = self._ok(c.uid("FETCH", str(uid), "(BODY.PEEK[])"), "Fetching message")
        for _meta, lit in iter_fetch(data):
            if lit is not None:
                return lit
        raise MessageGone("The message is no longer on the server.")

    def set_flags(self, folder: str, uids: list[int], flags: str, add: bool) -> None:
        c = self._c()
        self.ensure_selected(folder)
        self._ok(c.uid("STORE", uid_set(uids), "+FLAGS.SILENT" if add else "-FLAGS.SILENT",
                       f"({flags})"), "Changing flags")

    def move(self, folder: str, uids: list[int], dest: str) -> None:
        c = self._c()
        self.ensure_selected(folder)
        s = uid_set(uids)
        if "MOVE" in self.caps:
            self._ok(c.uid("MOVE", s, quote(dest)), "Moving")
        else:
            if "UIDPLUS" not in self.caps:
                raise ImapError("This server cannot safely move individual messages. "
                                "MOVE or UIDPLUS support is required.")
            self._ok(c.uid("COPY", s, quote(dest)), "Copying")
            self._ok(c.uid("STORE", s, "+FLAGS.SILENT", "(\\Deleted)"), "Deleting")
            self._expunge(s)

    def delete_forever(self, folder: str, uids: list[int]) -> None:
        c = self._c()
        self.ensure_selected(folder)
        s = uid_set(uids)
        if "UIDPLUS" not in self.caps:
            raise ImapError("This server cannot safely delete individual messages permanently. "
                            "UIDPLUS support is required.")
        self._ok(c.uid("STORE", s, "+FLAGS.SILENT", "(\\Deleted)"), "Deleting")
        self._expunge(s)

    def _expunge(self, s: str) -> None:
        c = self._c()
        if "UIDPLUS" in self.caps:
            self._ok(c.uid("EXPUNGE", s), "Expunging")
        else:
            raise ImapError("Refusing to expunge unrelated messages without UIDPLUS.")

    def append(self, folder: str, raw: bytes, flags: str = "(\\Seen)") -> None:
        self._ok(self._c().append(quote(folder), flags, imaplib.Time2Internaldate(time.time()), raw),
                 "Saving copy")


def uid_set(uids) -> str:
    """Compress [1,2,3,7] into '1:3,7'."""
    uids = sorted(set(int(u) for u in uids))
    parts, start, prev = [], None, None
    for u in uids:
        if start is None:
            start = prev = u
        elif u == prev + 1:
            prev = u
        else:
            parts.append(f"{start}:{prev}" if start != prev else str(start))
            start = prev = u
    if start is not None:
        parts.append(f"{start}:{prev}" if start != prev else str(start))
    return ",".join(parts)
