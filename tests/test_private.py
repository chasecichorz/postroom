"""Mail and passwords stay private."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("POSTROOM_PROFILE", tempfile.mkdtemp())
os.environ["POSTROOM_NO_KEYRING"] = "1"

from postroom import mime, passwords  # noqa: E402
from postroom.store import Store  # noqa: E402


class PrivateTests(unittest.TestCase):
    def test_mail_cache_is_only_yours(self):
        with tempfile.TemporaryDirectory() as d:
            old = os.umask(0o022)
            try:
                store = Store(Path(d) / "cache" / "cache.db")
                store.save_body("a", "INBOX", 1, b"Subject: private\r\n\r\nbank details")
            finally:
                os.umask(old)
            for name in ("cache.db", "cache.db-wal"):
                path = Path(d) / "cache" / name
                if path.exists():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, name)
            store.db.close()

    def test_password_moved_to_the_keyring_leaves_no_copy_in_the_file(self):
        passwords.store("acct1", "x", "old-password")       # no keyring: the file
        self.assertIn("acct1", json.loads(passwords._file().read_text()))
        secret = Mock()
        with patch.object(passwords, "_keyring_available", return_value=True), \
                patch.object(passwords, "Secret", secret):
            passwords.store("acct1", "x", "new-password")
        secret.password_store_sync.assert_called_once()
        self.assertNotIn("acct1", json.loads(passwords._file().read_text()))
        self.assertNotIn("old-password", passwords._file().read_text())

    def test_browser_page_does_not_look_links_up_ahead(self):
        page = mime.browser_page(mime.parse(
            b"Content-Type: text/html\r\n\r\n<a href='https://tracker.example/x'>hi</a>"))
        head = page.split("</head>", 1)[0]
        self.assertIn('http-equiv="x-dns-prefetch-control" content="off"', head)
        self.assertIn('name="referrer" content="no-referrer"', head)
        self.assertLess(head.index("Content-Security-Policy"), head.index("x-dns-prefetch-control"))


if __name__ == "__main__":
    unittest.main()
