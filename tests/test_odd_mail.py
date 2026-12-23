"""Odd and hostile mail must always open, and nothing in it may go missing."""
import os
import tempfile
import unittest

os.environ.setdefault("POSTROOM_PROFILE", tempfile.mkdtemp())
os.environ["POSTROOM_NO_KEYRING"] = "1"

from postroom import imap, mime, sending  # noqa: E402
from postroom.config import Account  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def _b64(data: bytes) -> bytes:
    import base64
    return base64.encodebytes(data)


class OddMailTests(unittest.TestCase):
    def test_broken_address_header_still_opens(self):
        # Python's own header reader raises IndexError on this Cc.
        raw = (b"From: Ann <ann@example.com>\r\nCc: a, :=?utf-8?b?b@c()\r\n"
               b"Subject: Still readable\r\n\r\nThe text.\r\n")
        pm = mime.parse(raw)
        self.assertEqual(pm.text, "The text.")
        self.assertEqual(pm.subject, "Still readable")
        self.assertIn("a", pm.cc)

    def test_eight_bit_header_is_shown_not_dropped(self):
        pm = mime.parse(b"Subject: caf\xc3\xa9 \xe9\r\n\r\nx\r\n")
        self.assertTrue(pm.subject.startswith("café"))
        pm.subject.encode("utf-8")   # no surrogates: GTK could not show them

    def test_forwarded_as_attachment_is_read_and_offered(self):
        raw = (b"From: a@example.com\r\nSubject: Fwd: Original\r\n"
               b"Content-Type: multipart/mixed; boundary=X\r\n\r\n"
               b"--X\r\nContent-Type: text/plain\r\n\r\nSee the message below.\r\n"
               b"--X\r\nContent-Type: message/rfc822\r\n"
               b"Content-Disposition: attachment; filename=orig.eml\r\n\r\n"
               b"From: Cy <cy@example.com>\r\nSubject: Original\r\n"
               b"Content-Type: text/plain\r\n\r\nInner body text https://example.com/in\r\n--X--\r\n")
        pm = mime.parse(raw)
        self.assertIn("See the message below.", pm.text)
        self.assertIn("Attached message", pm.text)
        self.assertIn("Subject: Original", pm.text)
        self.assertIn("Inner body text", pm.text)
        self.assertIn("https://example.com/in", [link.url for link in pm.links])
        self.assertEqual([(a.filename, a.content_type) for a in pm.attachments],
                         [("orig.eml", "message/rfc822")])
        self.assertTrue(pm.attachments[0].data.startswith(b"From: Cy"))

    def test_whole_mail_that_is_one_message(self):
        raw = (b"From: a@example.com\r\nContent-Type: message/rfc822\r\n\r\n"
               b"From: c@example.com\r\nSubject: Inner\r\n\r\ninner body\r\n")
        pm = mime.parse(raw)
        self.assertIn("inner body", pm.text)
        self.assertEqual([a.filename for a in pm.attachments], ["Inner.eml"])

    def test_messages_nested_deeply_do_not_explode(self):
        raw = b"Subject: level 0\r\n\r\nbottom\r\n"
        for i in range(1, 30):
            raw = (b"Subject: level %d\r\nContent-Type: multipart/mixed; boundary=B%d\r\n\r\n"
                   b"--B%d\r\nContent-Type: message/rfc822\r\n\r\n" % (i, i, i)) + raw + b"\r\n--B%d--\r\n" % i
        pm = mime.parse(raw)
        self.assertIsInstance(pm.text, str)
        self.assertEqual(len(pm.attachments), 1)

    def test_single_picture_or_pdf_is_an_attachment_not_nonsense(self):
        for ctype, data, name in ((b"image/png", PNG, "attachment.png"),
                                  (b"application/pdf", b"%PDF-1.4\n\xe2\xe3\xcf\xd3\n", "attachment.pdf")):
            raw = (b"From: scanner@example.com\r\nContent-Type: " + ctype +
                   b"\r\nContent-Transfer-Encoding: base64\r\n\r\n" + _b64(data))
            pm = mime.parse(raw)
            self.assertEqual(pm.text, "", ctype)
            self.assertEqual([(a.filename, a.data) for a in pm.attachments], [(name, data)])

    def test_unnamed_file_inside_a_mail_is_offered(self):
        raw = (b"Content-Type: multipart/mixed; boundary=X\r\n\r\n"
               b"--X\r\nContent-Type: text/plain\r\n\r\nScan attached.\r\n"
               b"--X\r\nContent-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\n"
               + _b64(b"%PDF-1.4 x") + b"--X--\r\n")
        pm = mime.parse(raw)
        self.assertEqual(pm.text, "Scan attached.")
        self.assertEqual([a.filename for a in pm.attachments], ["attachment.pdf"])

    def test_text_picture_text_reads_both_texts(self):
        raw = (b"Content-Type: multipart/mixed; boundary=X\r\n\r\n"
               b"--X\r\nContent-Type: text/plain\r\n\r\nBefore the photo.\r\n"
               b"--X\r\nContent-Type: image/png; name=photo.png\r\nContent-Disposition: inline; filename=photo.png\r\n"
               b"Content-Transfer-Encoding: base64\r\n\r\n" + _b64(PNG) +
               b"--X\r\nContent-Type: text/plain\r\n\r\nAfter the photo.\r\n--X--\r\n")
        pm = mime.parse(raw)
        self.assertEqual(pm.text, "Before the photo.\n\nAfter the photo.")
        self.assertEqual([a.filename for a in pm.attachments], ["photo.png"])

    def test_pictures_of_the_html_are_not_attachments(self):
        raw = (b"Content-Type: multipart/related; boundary=R\r\n\r\n"
               b"--R\r\nContent-Type: text/html\r\n\r\n<p>Hi <img src=cid:a1 alt=Logo></p>\r\n"
               b"--R\r\nContent-Type: image/png\r\nContent-ID: <a1>\r\nContent-Transfer-Encoding: base64\r\n\r\n"
               + _b64(PNG) + b"--R--\r\n")
        pm = mime.parse(raw)
        self.assertEqual(pm.attachments, [])
        self.assertIn("a1", pm.inline_images)

    def test_text_sent_as_a_file_is_still_read(self):
        raw = b"Content-Type: application/octet-stream\r\n\r\nplain words\r\n"
        pm = mime.parse(raw)
        self.assertEqual(pm.text, "plain words")
        single_text_file = (b"Content-Type: text/plain; name=a.txt\r\n"
                            b"Content-Disposition: attachment; filename=a.txt\r\n\r\nnotes\r\n")
        pm = mime.parse(single_text_file)
        self.assertEqual(pm.text, "notes")
        self.assertEqual([a.filename for a in pm.attachments], ["a.txt"])

    def test_reply_to_your_own_sent_message_goes_to_its_recipients(self):
        acct = Account(name="P", email="me@example.com")
        raw = (b"From: Me <me@example.com>\r\nTo: Ann <ann@example.com>\r\n"
               b"Cc: Bo <bo@example.com>\r\nSubject: Plans\r\nMessage-ID: <s1@example.com>\r\n\r\nx\r\n")
        pm = mime.parse(raw)
        self.assertEqual(sending.reply(acct, pm, reply_all=False).to, "Ann <ann@example.com>")
        d = sending.reply(acct, pm, reply_all=True)
        self.assertEqual((d.to, d.cc), ("Ann <ann@example.com>", "Bo <bo@example.com>"))


class OddHeaderListTests(unittest.TestCase):
    """The message list reads only the headers. One bad message must not stop the
    whole folder from updating."""
    META = b"1 (UID 7 FLAGS (\\Seen) RFC822.SIZE 9)"

    def test_header_that_broke_the_old_fallback(self):
        # Found by fuzzing: Python's reader fails on this Cc, and the old fallback
        # then raised UnicodeDecodeError, so the folder could not be updated at all.
        header = b"Cc: a, :=?utf-8?q?=FF?= ()\r\nSubject: Hello \xff\r\n\r\n"
        m = imap.parse_header_block("a", "INBOX", self.META, header)
        self.assertEqual(m.uid, 7)
        self.assertTrue(m.subject.startswith("Hello"))
        m.subject.encode("utf-8")

    def test_one_unreadable_message_does_not_hide_the_folder(self):
        class Conn:
            def uid(self, *args):
                return "OK", [(b"1 (UID 7 FLAGS (\\Seen) BODY[HEADER.FIELDS (FROM)] {12}", b"Subject: a\r\n\r\n"), b")",
                              (b"2 (UID 8 FLAGS () BODY[HEADER.FIELDS (FROM)] {12}", b"Subject: b\r\n\r\n"), b")"]
        client = imap.ImapClient(Account(name="P", email="me@example.com"), "pw")
        client.conn, client.selected = Conn(), "INBOX"
        real = imap.parse_header_block

        def flaky(account_id, folder, meta, header):
            if b"UID 7" in meta:
                raise IndexError("broken")
            return real(account_id, folder, meta, header)
        imap.parse_header_block = flaky
        try:
            with self.assertLogs("postroom.imap", "ERROR"):
                got = client.fetch_headers("INBOX", "1:*", by_uid=True)
        finally:
            imap.parse_header_block = real
        self.assertEqual([m.uid for m in got], [7, 8])
        self.assertIn("couldn't read", got[0].subject)
        self.assertTrue(got[0].seen)


if __name__ == "__main__":
    unittest.main()
