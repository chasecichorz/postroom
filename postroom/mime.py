"""Turn a raw RFC 822 message into readable text, links and attachments."""
from __future__ import annotations

import base64
import email
import email.header
import html as html_lib
import mimetypes
import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from html.parser import HTMLParser

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


@dataclass
class Attachment:
    filename: str
    content_type: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass
class Link:
    text: str
    url: str


@dataclass
class ParsedMessage:
    subject: str = ""
    from_: str = ""
    to: str = ""
    cc: str = ""
    reply_to: str = ""
    date: str = ""
    message_id: str = ""
    references: str = ""
    text: str = ""
    links: list[Link] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    has_html: bool = False
    has_plain: bool = False
    #: The HTML body as it was sent, for opening in a web browser.
    html: str = ""
    #: Pictures sent inside the message, by Content-ID: (content type, bytes).
    inline_images: dict[str, tuple[str, bytes]] = field(default_factory=dict)


_BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "table",
          "tr", "ul", "ol", "dl", "dt", "dd", "blockquote", "pre", "form", "fieldset", "figure",
          "h1", "h2", "h3", "h4", "h5", "h6", "hr", "address", "center"}
_SKIP = {"script", "style", "head", "title", "noscript", "template", "svg"}


class _HtmlToText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.links: list[Link] = []
        self.skip = 0
        self.pre = 0
        self.href: str | None = None
        self.link_text: list[str] = []
        self.quote = 0
        # How many newlines the output ends with, and whether it holds anything yet. Kept as
        # it grows: joining everything to look would make a long message take minutes.
        self._tail = 0
        self._any = False

    def _add(self, s: str):
        if not s:
            return
        self.out.append(s)
        kept = len(s.rstrip("\n"))
        self._tail = len(s) - kept + (0 if kept else self._tail)
        self._any = True

    def _nl(self, n=1):
        if self._any and self._tail < n:
            self._add("\n" * (n - self._tail))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in _SKIP:
            self.skip += 1
        elif self.skip:
            return
        elif tag == "br":
            self._add("\n")
        elif tag == "li":
            self._nl()
            self._add("• ")
        elif tag in ("td", "th"):
            self._add("  ")
        elif tag == "pre":
            self.pre += 1
            self._nl()
        elif tag == "blockquote":
            self.quote += 1
            self._nl(2)
        elif tag in _BLOCK:
            self._nl(2 if tag in ("p", "h1", "h2", "h3", "table", "ul", "ol") else 1)
        elif tag == "a":
            self.href = (a.get("href") or "").strip()
            self.link_text = []
        elif tag == "img":
            alt = (a.get("alt") or "").strip()
            if alt and len(alt) < 80:
                self._add(f" {alt} ")

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
        elif self.skip:
            return
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self._nl()
        elif tag == "blockquote":
            self.quote = max(0, self.quote - 1)
            self._nl(2)
        elif tag == "a":
            if self.href and re.match(r"(https?|mailto):", self.href, re.I):
                text = " ".join("".join(self.link_text).split()) or self.href
                self.links.append(Link(text, self.href))
            self.href = None
        elif tag in _BLOCK:
            self._nl(2 if tag in ("p", "h1", "h2", "h3", "table", "ul", "ol") else 1)

    def handle_data(self, data):
        if self.skip:
            return
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
        if self.href is not None:
            self.link_text.append(data)
        self._add(data)

    def text(self) -> str:
        lines = [ln.strip() if not self.pre else ln.rstrip() for ln in "".join(self.out).split("\n")]
        text = "\n".join(lines)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def html_to_text(html: str) -> tuple[str, list[Link]]:
    p = _HtmlToText()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - never fail on bad markup
        pass
    return p.text(), p.links


def _content(part) -> str:
    """A part's text, always as a str. get_content() gives bytes for a part
    that is not text (a mail sent as application/octet-stream, for
    example) and a message for message/rfc822; both used to crash
    opening the mail (December 23, 2026)."""
    try:
        content = part.get_content()
    except (LookupError, ValueError, AssertionError, KeyError):
        content = part.get_payload(decode=True) or b""
    if isinstance(content, bytes):
        charset = part.get_content_charset() or "utf-8"
        try:
            return content.decode(charset, "replace")
        except LookupError:
            return content.decode("utf-8", "replace")
    if not isinstance(content, str):
        return str(content)
    return content


def _links_in_text(text: str) -> list[Link]:
    seen, out = set(), []
    for u in _URL_RE.findall(text):
        u = u.rstrip(".,;:")
        if u not in seen:
            seen.add(u)
            out.append(Link(u, u))
    return out


def safe_filename(name: str | None, fallback: str = "attachment") -> str:
    """A sender chooses an attachment's name, so it is cut down to a plain file name before
    it is shown or offered in a Save box: no folders (either kind of slash), no leading dots
    or "~", no control characters. Otherwise a name like ../../.bashrc could save the file
    somewhere other than the folder you chose."""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable())
    name = name.strip().lstrip(".~ ").strip()
    if len(name) > 150:
        stem, dot, ext = name.rpartition(".")
        name = stem[:150 - len(ext) - 1] + dot + ext if dot and len(ext) <= 10 else name[:150]
    return name or fallback


def _looks_like_text(data: bytes) -> bool:
    """Whether a part sent as "some file" (application/octet-stream) is really text."""
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _is_file(part, top: bool) -> bool:
    """Whether a part is a file to offer in Attachments rather than text to read.
    Besides parts that say so, a picture or other file sent without a name is one
    too (a PDF from a scanner, say): it used to be left out, or shown as a screen
    of nonsense characters when it was the whole message."""
    disp = part.get_content_disposition()
    filename = part.get_filename()
    maintype = part.get_content_maintype()
    if disp == "attachment" or (filename and disp != "inline") or \
            (filename and maintype not in ("text", "image")):
        return True
    if maintype == "image":
        # A picture with a Content-ID belongs to the HTML (see _inline_images).
        return not part.get("Content-ID")
    if maintype in ("text", "multipart", "message"):
        return False
    if top and part.get_content_type() == "application/octet-stream":
        return not _looks_like_text(part.get_payload(decode=True) or b"")
    return True


def _file_name(part) -> str:
    fallback = "attachment" + (mimetypes.guess_extension(part.get_content_type()) or "")
    return safe_filename(part.get_filename(), fallback)


def _attached_messages(msg: EmailMessage):
    """Messages sent inside this one (message/rfc822): a mail forwarded as an
    attachment, or the returned message in a bounce. Not the ones inside those:
    they are read out with the message they came in."""
    if msg.get_content_type() == "message/rfc822":   # the whole mail is one message
        inner = msg.get_payload()
        inner = inner[0] if isinstance(inner, list) and inner else inner
        if isinstance(inner, EmailMessage):
            yield msg, inner
        return
    for part in (msg.iter_parts() if msg.is_multipart() else ()):
        if part.get_content_type() == "message/rfc822":
            inner = part.get_payload()
            inner = inner[0] if isinstance(inner, list) and inner else inner
            if isinstance(inner, EmailMessage):
                yield part, inner
        elif part.get_content_maintype() == "multipart":
            yield from _attached_messages(part)


def _attachments(msg: EmailMessage) -> list[Attachment]:
    out = []
    for part, inner in _attached_messages(msg):
        name = header_text(inner, "Subject") or "attached message"
        name = safe_filename(part.get_filename() or name, "attached message")
        if not name.lower().endswith(".eml"):
            name += ".eml"
        try:
            data = inner.as_bytes()
        except Exception:  # noqa: BLE001 - a broken inner message is still offered
            data = part.get_payload(decode=False) if isinstance(part.get_payload(), str) else b""
            data = data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data
        out.append(Attachment(name, "message/rfc822", data))
    for part in msg.walk():
        if part.is_multipart():
            continue
        if _is_file(part, part is msg):
            data = part.get_payload(decode=True) or b""
            out.append(Attachment(_file_name(part), part.get_content_type(), data))
    return out


def header_text(msg, name: str) -> str:
    """A header as one line of text. Python's own reader fails on some broken
    headers (an address list such as "a, :=?utf-8?b?x()" raises IndexError),
    and that stopped the message from opening at all: such a header is read the
    simple way instead."""
    try:
        text = str(msg.get(name, "") or "")
    except Exception:  # noqa: BLE001 - hostile or broken header
        raw = next((v for k, v in msg.raw_items() if k.lower() == name.lower()), "")
        try:
            text = str(email.header.make_header(email.header.decode_header(str(raw))))
        except Exception:  # noqa: BLE001
            text = str(raw)
    # Bytes that aren't UTF-8 come through as surrogates, which GTK refuses to show.
    text = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return " ".join(text.split())


def _mixed_text_parts(msg: EmailMessage, plain) -> list:
    """A message can come as text, a picture, then more text (Apple Mail does this).
    All the text parts at the top are read, in order, not only the first."""
    if msg.get_content_type() != "multipart/mixed":
        return [plain]
    parts = [p for p in msg.iter_parts()
             if p.get_content_type() == "text/plain" and not _is_file(p, False)]
    return parts if plain in parts else [plain]


#: How deep messages inside messages are read out. Deeper ones are still attachments.
_NESTED_DEPTH = 3


def parse(raw: bytes, prefer_html: bool = False, _depth: int = 0) -> ParsedMessage:
    msg = email.message_from_bytes(raw, policy=policy.default)
    h = lambda k: header_text(msg, k)  # noqa: E731
    pm = ParsedMessage(subject=h("Subject"), from_=h("From"), to=h("To"), cc=h("Cc"),
                       reply_to=h("Reply-To"), date=h("Date"), message_id=h("Message-ID"),
                       references=h("References"))
    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    pm.has_plain, pm.has_html = plain is not None, html is not None
    if html is not None:
        pm.html = _content(html)
        pm.inline_images = _inline_images(msg)
    if html is not None and (prefer_html or plain is None):
        pm.text, pm.links = html_to_text(_content(html))
    elif plain is not None:
        pm.text = "\n\n".join(t for t in (_content(p).replace("\r\n", "\n").strip()
                                           for p in _mixed_text_parts(msg, plain)) if t)
        pm.links = _links_in_text(pm.text)
        if html is not None and not pm.links:
            pm.links = html_to_text(_content(html))[1]
    elif not msg.is_multipart() and (msg.get_content_maintype() == "text" or not _is_file(msg, True)):
        pm.text = _content(msg).strip()
    if _depth < _NESTED_DEPTH:
        for _part, inner in _attached_messages(msg):
            try:
                sub = parse(inner.as_bytes(), prefer_html, _depth + 1)
            except Exception:  # noqa: BLE001 - it is still offered as an attachment
                continue
            lines = ["---------- Attached message ----------"]
            lines += [f"{k}: {v}" for k, v in (("From", sub.from_), ("Date", sub.date),
                                               ("Subject", sub.subject), ("To", sub.to)) if v]
            pm.text = "\n\n".join(t for t in (pm.text, "\n".join(lines) + "\n\n" + sub.text) if t)
            pm.links += [link for link in sub.links if link.url not in {x.url for x in pm.links}]
    pm.attachments = _attachments(msg)
    return pm


def _inline_images(msg: EmailMessage) -> dict[str, tuple[str, bytes]]:
    out = {}
    for part in msg.walk():
        cid = str(part.get("Content-ID", "") or "").strip().strip("<>")
        if cid and not part.is_multipart() and part.get_content_maintype() == "image":
            out[cid] = (part.get_content_type(), part.get_payload(decode=True) or b"")
    return out


#: What a web browser is allowed to do with a message opened in it: nothing is fetched from the
#: internet (so a sender can't tell that the message was opened, which is what hidden pictures
#: are for), no script runs and no form is sent. Pictures inside the message itself are shown.
BROWSER_POLICY = ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; "
                  "form-action 'none'; base-uri 'none'")

#: Tags the policy above does not stop. A "refresh" meta tag sends the browser to another
#: address by itself, link can look an address up ahead of time, and base changes where every
#: link in the message goes. None of them is needed to read a message, so they are removed.
_PAGE_TAGS = re.compile(r"<\s*/?\s*(?:meta|link|base)\b[^>]*>?", re.I)


def _without_page_tags(html: str) -> str:
    # Again and again, until nothing is left: removing one tag can join the pieces of another
    # ("<me<meta>ta ...>").
    while True:
        cleaned = _PAGE_TAGS.sub("", html)
        if cleaned == html:
            return cleaned
        html = cleaned


def browser_page(pm: ParsedMessage) -> str:
    """A web page of a message, for reading in a browser: the sender's HTML if there is any,
    otherwise the plain text, under a heading with the subject and who it is from. The
    sender's HTML cannot take the browser anywhere by itself: see BROWSER_POLICY and
    _PAGE_TAGS. Links you follow yourself still work."""
    esc = html_lib.escape
    if pm.html:
        def inline(match):
            image = pm.inline_images.get(match.group(1))
            if image is None:
                return match.group(0)
            return f"data:{image[0]};base64,{base64.b64encode(image[1]).decode('ascii')}"
        body = re.sub(r"cid:([^\s\"'>)]+)", inline, _without_page_tags(pm.html))
    else:
        body = f'<pre style="white-space: pre-wrap; font: inherit">{esc(pm.text)}</pre>'
    subject = pm.subject or "(no subject)"
    lines = [("From", pm.from_), ("To", pm.to), ("Cc", pm.cc), ("Date", pm.date)]
    header = "".join(f"<p><b>{name}:</b> {esc(value)}</p>" for name, value in lines if value)
    # x-dns-prefetch-control: browsers look up the address of every link on a page ahead
    # of time, which tells a sender's name server that the message was opened.
    return ("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">"
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"{BROWSER_POLICY}\">"
            "<meta http-equiv=\"x-dns-prefetch-control\" content=\"off\">"
            "<meta name=\"referrer\" content=\"no-referrer\">"
            f"<title>{esc(subject)}</title></head><body>"
            f"<h1>{esc(subject)}</h1>{header}<hr>\n{body}\n</body></html>\n")


def human_size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.0f} {unit}" if n >= 10 else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} bytes"
