"""Run Postroom against the in-memory fake Gmail account (for manual and screen reader testing).

    python3 -m tests.fake_app
"""
import os
import sys
import tempfile

os.environ.setdefault("POSTROOM_PROFILE", tempfile.mkdtemp(prefix="postroom-fake-"))
os.environ["POSTROOM_NO_KEYRING"] = "1"

from postroom import autostart, passwords, sending, session  # noqa: E402
from postroom.config import Account, Config  # noqa: E402
from tests.fake_imap import FakeClient  # noqa: E402

session.ImapClient = FakeClient
sending.send = lambda account, pw, msg, **kwargs: print("SENT:", msg["To"], "|", msg["Subject"], flush=True)
# The pretend account must never be checked for real: the background check is only named.
autostart.start_now = lambda: print("BACKGROUND: start", flush=True) or True
autostart.stop_running = lambda: print("BACKGROUND: stop", flush=True)

cfg = Config.load()
if not cfg.accounts:
    # Undecided about new mail while closed (as an account from before the switch) only
    # when asked: then Postroom asks about it once, a few seconds after it starts.
    acct = Account(name="Personal", email="me@gmail.com", full_name="Me",
                   notify_closed=None if os.environ.get("POSTROOM_FAKE_UNDECIDED") else False)
    cfg.accounts.append(acct)
    cfg.save()
    passwords.store(acct.id, "x", "secret")

from postroom.app import main  # noqa: E402

sys.exit(main([sys.argv[0]]))
