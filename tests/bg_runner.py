"""Run `postroom --background` for the tests, with three things made test-sized.

    python3 -m tests.bg_runner

- Opening a message from a notification writes the link to $POSTROOM_TEST_OPENED instead
  of starting Postroom's window (the window's side is tested in ui_smoke).
- Waits are seconds, not minutes ($POSTROOM_TEST_FAST): the retries after a lost
  connection, the IDLE length, and the check of servers without IDLE.
- A browser sign-in is renewed by a stand-in for the provider ($POSTROOM_TEST_OAUTH: the
  access token it hands out), never on the internet.

Everything else is the real background check, run in the test's private environment.
"""
import json
import os
import sys
import time

from postroom import background, oauth2


def opened(uri, token):
    with open(os.environ["POSTROOM_TEST_OPENED"], "a") as f:
        f.write(json.dumps({"uri": uri, "token": token}) + "\n")


if os.environ.get("POSTROOM_TEST_OPENED"):
    background.open_in_postroom = opened

if os.environ.get("POSTROOM_TEST_FAST"):
    background.RETRY = (1, 1, 2)
    background.SIGN_IN_RETRY = float(os.environ.get("POSTROOM_TEST_SIGN_IN_RETRY", "3"))
    background.IDLE_SECONDS = float(os.environ["POSTROOM_TEST_FAST"])
    background.Service.poll_seconds = lambda self: 2

if os.environ.get("POSTROOM_TEST_OAUTH"):
    count_file = os.environ["POSTROOM_TEST_OAUTH"] + ".count"

    def refresh(issuer, client, tokens):
        with open(os.environ["POSTROOM_TEST_OAUTH"]) as f:
            token = f.read().strip()
        with open(count_file, "a") as f:
            f.write("refresh\n")
        tokens.access_token = token
        tokens.expires = time.time() + 3600
        return tokens
    oauth2.refresh = refresh

sys.exit(background.main())
