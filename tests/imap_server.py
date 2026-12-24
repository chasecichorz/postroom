"""A small IMAP server on 127.0.0.1 for the background check's tests.

It speaks just enough IMAP for Postroom's background check: LOGIN, AUTHENTICATE XOAUTH2,
CAPABILITY, EXAMINE/SELECT, FETCH and UID FETCH (headers), NOOP, IDLE and LOGOUT. With
TLS when given a certificate. Mail added while a client is in IDLE is told to it at once
("* N EXISTS"), as a real server does. It never touches anything but its own memory.
"""
from __future__ import annotations

import base64
import re
import socket
import ssl
import threading
import time
from email.message import EmailMessage


def make_message(frm: str, subject: str, body: str = "Hello", ts: float | None = None,
                 msgid: str = "") -> bytes:
    m = EmailMessage()
    m["From"] = frm
    m["To"] = "me@example.com"
    m["Subject"] = subject
    m["Date"] = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(ts or time.time()))
    m["Message-ID"] = msgid or f"<{time.time_ns()}@example.com>"
    m.set_content(body)
    return m.as_bytes()


class Server:
    def __init__(self, password="secret", idle=True, idle_after_login=False, cert=None,
                 oauth_token=None):
        self.password = password
        self.oauth_token = oauth_token      # the access token XOAUTH2 accepts, if any
        self.idle = idle                    # IDLE offered at all
        self.idle_after_login = idle_after_login   # only named after signing in (iCloud)
        self.uidvalidity = 7
        self.messages: list[tuple[int, bytes, set]] = []   # (uid, raw, flags), in order
        self.next_uid = 100
        self.lock = threading.RLock()
        self.clients: list["_Client"] = []
        self.logins: list[str] = []         # each successful sign-in, by login name
        self.refused = 0
        self.commands: list[str] = []       # every command name, in order
        self.offline = False                # new connections are cut straight away
        self.push_news = True               # False: forgets to tell those in IDLE
        self.ctx = None
        if cert:
            self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.ctx.load_cert_chain(*cert)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    # -- for the tests ----------------------------------------------------------------------
    def add(self, frm: str, subject: str, seen: bool = False, **kw) -> int:
        with self.lock:
            uid = self.next_uid
            self.next_uid += 1
            self.messages.append((uid, make_message(frm, subject, **kw), {"\\Seen"} if seen else set()))
            n = len(self.messages)
            # Told at once only to those in IDLE; the others see it at their next look.
            for c in list(self.clients):
                if c.selected and c.in_idle and self.push_news:
                    c.push(f"* {n} EXISTS\r\n".encode())
            return uid

    def drop_all(self) -> None:
        """Cut every connection, as a lost network or a sleeping computer does."""
        with self.lock:
            clients, self.clients = list(self.clients), []
        for c in clients:
            c.kill()

    def connected(self) -> int:
        with self.lock:
            return len(self.clients)

    def idling(self) -> int:
        with self.lock:
            return sum(1 for c in self.clients if c.in_idle)

    def close(self) -> None:
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass
        self.drop_all()

    # -- serving ----------------------------------------------------------------------------
    def _accept(self):
        while not self._stop:
            try:
                s, _ = self.sock.accept()
            except OSError:
                return
            if self.offline:
                s.close()
                continue
            if self.ctx is not None:
                try:
                    s.settimeout(10)
                    s = self.ctx.wrap_socket(s, server_side=True)
                    s.settimeout(None)
                except (OSError, ssl.SSLError):
                    s.close()
                    continue
            c = _Client(self, s)
            with self.lock:
                self.clients.append(c)
            threading.Thread(target=c.serve, daemon=True).start()


_SET = re.compile(r"^[0-9*:,]+$")


def _in_set(spec: str, n: int, top: int) -> bool:
    for part in spec.split(","):
        if ":" in part:
            a, b = part.split(":")
            lo = top if a == "*" else int(a)
            hi = top if b == "*" else int(b)
            lo, hi = sorted((lo, hi))
            if lo <= n <= hi:
                return True
        elif (top if part == "*" else int(part)) == n:
            return True
    return False


class _Client:
    def __init__(self, server: Server, sock):
        self.server = server
        self.sock = sock
        self.wlock = threading.Lock()
        self.selected = None
        self.in_idle = None    # the IDLE command's tag while idling
        self.authed = False
        self.buf = b""

    def push(self, data: bytes) -> None:
        with self.wlock:
            try:
                self.sock.sendall(data)
            except OSError:
                pass

    def kill(self) -> None:
        try:
            socket.socket.shutdown(self.sock, socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def _line(self) -> bytes | None:
        while b"\r\n" not in self.buf:
            try:
                chunk = self.sock.recv(4096)
            except OSError:
                return None
            if not chunk:
                return None
            self.buf += chunk
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def caps(self) -> str:
        words = ["IMAP4rev1", "UIDPLUS", "AUTH=PLAIN", "AUTH=XOAUTH2"]
        if self.server.idle and (self.authed or not self.server.idle_after_login):
            words.append("IDLE")
        return " ".join(words)

    def serve(self):
        self.push(b"* OK fake IMAP ready\r\n")
        try:
            while True:
                line = self._line()
                if line is None:
                    return
                text = line.decode("utf-8", "replace")
                if self.in_idle:
                    if text.strip().upper() == "DONE":
                        tag, self.in_idle = self.in_idle, None
                        self.push(f"{tag} OK IDLE terminated\r\n".encode())
                    continue
                parts = text.split(" ", 2)
                if len(parts) < 2:
                    continue
                tag, cmd = parts[0], parts[1].upper()
                rest = parts[2] if len(parts) > 2 else ""
                if cmd == "UID":
                    sub, _, rest = rest.partition(" ")
                    cmd = "UID " + sub.upper()
                self.server.commands.append(cmd)
                if not self.handle(tag, cmd, rest):
                    return
        finally:
            with self.server.lock:
                if self in self.server.clients:
                    self.server.clients.remove(self)
            self.kill()

    def handle(self, tag: str, cmd: str, rest: str) -> bool:
        s = self.server
        if cmd == "CAPABILITY":
            self.push(f"* CAPABILITY {self.caps()}\r\n{tag} OK done\r\n".encode())
        elif cmd == "LOGIN":
            user, _, pw = rest.partition(" ")
            user, pw = user.strip('"'), pw.strip().strip('"')
            if pw == s.password:
                self.authed = True
                s.logins.append(user)
                self.push(f"{tag} OK LOGIN completed\r\n".encode())
            else:
                s.refused += 1
                self.push(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n".encode())
        elif cmd == "AUTHENTICATE":
            self.push(b"+ \r\n")
            answer = self._line()
            if answer is None:
                return False
            try:
                text = base64.b64decode(answer).decode()
            except ValueError:
                text = ""
            m = re.match(r"user=([^\x01]*)\x01auth=Bearer ([^\x01]*)\x01\x01", text)
            if m and s.oauth_token is not None and m.group(2) == s.oauth_token:
                self.authed = True
                s.logins.append(m.group(1))
                self.push(f"{tag} OK AUTHENTICATE completed\r\n".encode())
            else:
                s.refused += 1
                self.push(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n".encode())
        elif cmd in ("SELECT", "EXAMINE"):
            with s.lock:
                n = len(s.messages)
                nxt = s.next_uid
            self.selected = rest.strip('"')
            ro = "READ-ONLY" if cmd == "EXAMINE" else "READ-WRITE"
            self.push((f"* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)\r\n* {n} EXISTS\r\n"
                       f"* 0 RECENT\r\n* OK [UIDVALIDITY {s.uidvalidity}] UIDs valid\r\n"
                       f"* OK [UIDNEXT {nxt}] next\r\n{tag} OK [{ro}] {cmd} completed\r\n").encode())
        elif cmd in ("FETCH", "UID FETCH"):
            spec = rest.split(" ", 1)[0]
            with s.lock:
                msgs = list(s.messages)
            out = []
            top_seq = len(msgs)
            top_uid = msgs[-1][0] if msgs else 0
            for seq, (uid, raw, flags) in enumerate(msgs, 1):
                hit = _in_set(spec, uid, top_uid) if cmd == "UID FETCH" else _in_set(spec, seq, top_seq)
                if not hit:
                    continue
                header = raw.split(b"\n\n", 1)[0].replace(b"\n", b"\r\n") + b"\r\n\r\n"
                date = time.strftime("%d-%b-%Y %H:%M:%S +0000", time.gmtime())
                out.append(f'* {seq} FETCH (UID {uid} FLAGS ({" ".join(sorted(flags))}) '
                           f'INTERNALDATE "{date}" RFC822.SIZE {len(raw)} '
                           f'BODY[HEADER.FIELDS (FROM SUBJECT)] {{{len(header)}}}\r\n'.encode()
                           + header + b")\r\n")
            self.push(b"".join(out) + f"{tag} OK FETCH completed\r\n".encode())
        elif cmd == "NOOP":
            self.push(f"{tag} OK NOOP completed\r\n".encode())
        elif cmd == "IDLE":
            self.in_idle = tag
            self.push(b"+ idling\r\n")
        elif cmd == "LOGOUT":
            self.push(f"* BYE logging out\r\n{tag} OK LOGOUT completed\r\n".encode())
            return False
        else:
            self.push(f"{tag} BAD unknown command\r\n".encode())
        return True


def make_cert(folder: str):
    """A certificate for 127.0.0.1 made with openssl, or None when openssl is missing."""
    import os
    import shutil
    import subprocess
    if not shutil.which("openssl"):
        return None
    cert, key = os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")
    r = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], capture_output=True)
    return (cert, key) if r.returncode == 0 else None
