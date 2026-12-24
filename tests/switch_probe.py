"""Real keys at the new-mail question and switch, and what a screen reader is told.

Run only on a hidden display of its own, with a private session bus:
    xvfb-run -a dbus-run-session -- python3 -m tests.switch_probe

An account from before the switch: Postroom asks once whether to tell about its new mail
while closed. Enter says yes. Then File, Edit Account: Tab must reach the switch right after
Sign in with browser, named, as a check box, checked; Space and Alt+A turn it off and on.
"""
import json
import os
import subprocess
import sys
import tempfile
import time

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib  # noqa: E402

SWITCH = "Tell me about new mail when Postroom is closed"
events = []


def describe(acc):
    try:
        states = acc.get_state_set()
        return {"role": acc.get_role_name(), "name": acc.get_name() or "",
                "description": acc.get_description() or "",
                "checked": states.contains(Atspi.StateType.CHECKED)}
    except GLib.Error:
        return {"role": "gone", "name": "", "description": "", "checked": False}


def window_title(acc):
    try:
        while acc is not None and acc.get_role_name() not in ("frame", "window", "dialog"):
            acc = acc.get_parent()
        return acc.get_name() if acc is not None else ""
    except GLib.Error:
        return ""


def on_focus(event):
    if event.detail1:
        d = describe(event.source)
        d["kind"], d["window"] = "focus", window_title(event.source)
        events.append(d)


def on_checked(event):
    d = describe(event.source)
    d["kind"], d["checked"] = "checked", bool(event.detail1)
    events.append(d)


def main():
    failures = []

    def check(label, ok, detail=""):
        print(("PASS " if ok else "FAIL ") + label + ("" if ok else f"  [{detail}]"), flush=True)
        if not ok:
            failures.append(label)

    Atspi.init()
    fl = Atspi.EventListener.new(on_focus)
    fl.register("object:state-changed:focused")
    cl = Atspi.EventListener.new(on_checked)
    cl.register("object:state-changed:checked")
    with tempfile.TemporaryDirectory(prefix="postroom-switch-") as profile:
        env = dict(os.environ, POSTROOM_PROFILE=profile, POSTROOM_NO_KEYRING="1", GTK_A11Y="atspi",
                   POSTROOM_FAKE_UNDECIDED="1")
        env.pop("NO_AT_BRIDGE", None)
        app = subprocess.Popen([sys.executable, "-m", "tests.fake_app"], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        loop = GLib.MainLoop()

        def spin(seconds):
            end = time.monotonic() + seconds
            ctx = GLib.MainContext.default()
            while time.monotonic() < end:
                ctx.iteration(False)
                time.sleep(0.01)

        def key(k, wait=0.7):
            events.append({"kind": "key", "key": k})
            subprocess.run(["xdotool", "key", "--clearmodifiers", k], check=False)
            spin(wait)

        def focused_after(k):
            n = len(events)
            key(k)
            return next((e for e in reversed(events[n:]) if e["kind"] == "focus"), None)

        try:
            spin(6)   # the window, then the question a few seconds later
            q = next((e for e in reversed(events) if e["kind"] == "focus"), None)
            check("the question is asked by itself, once", q is not None and
                  q["window"] == "New mail in Personal while Postroom is closed?", q)
            check("its Yes button has the focus", q and q["role"] in ("push button", "button") and
                  q["name"].replace("_", "") == "Yes, tell me", q)
            check("and explains, read with the button", q and "keep watching the Inbox of Personal"
                  in q["description"] and "File, Edit Account" in q["description"], q)
            key("Return", 1.5)
            cfg = json.load(open(os.path.join(profile, "config", "config.json")))
            check("Enter: yes, saved", cfg["accounts"][0]["notify_closed"] is True, cfg["accounts"])
            check("so it starts at login", os.path.exists(os.path.join(
                profile, "autostart", "io.github.postroom.Postroom.Background.desktop")))
            key("alt+f", 0.8)
            key("e", 1.5)          # Edit Account…
            seen = []
            switch = None
            for _ in range(10):
                f = focused_after("Tab")
                seen.append(f)
                if f and f["name"] == SWITCH:
                    switch = f
                    break
            names = [f["name"] if f else None for f in seen]
            check("Tab reaches the switch", switch is not None, names)
            check("right after Sign in with browser", len(seen) > 1 and seen[-2] and
                  seen[-2]["name"].replace("_", "") == "Sign in with browser", names)
            check("it is read as a check box", switch and switch["role"] == "check box", switch)
            check("checked, as the question's yes left it", switch and switch["checked"], switch)
            check("with what it does", switch and "keeps watching this account's Inbox"
                  in switch["description"], switch)
            n = len(events)
            key("space")
            change = [e for e in events[n:] if e["kind"] == "checked" and e["name"] == SWITCH]
            check("Space turns it off, and that is told", change and change[-1]["checked"] is False,
                  events[n:])
            n = len(events)
            key("alt+a")
            change = [e for e in events[n:] if e["kind"] == "checked" and e["name"] == SWITCH]
            check("Alt+A turns it on again", change and change[-1]["checked"] is True, events[n:])
            after = focused_after("Tab")
            check("Tab goes on to the server settings", after and after["name"].startswith("Server settings"),
                  after)
            key("Escape", 1.0)
            cfg = json.load(open(os.path.join(profile, "config", "config.json")))
            check("Escape changes nothing", cfg["accounts"][0]["notify_closed"] is True)
        finally:
            app.terminate()
            try:
                out = app.communicate(timeout=5)[0]
            except subprocess.TimeoutExpired:
                app.kill()
                out = ""
        check("no real background check was started from the test", "BACKGROUND: start" in out, out)
        loop.quit()
    print("\nALL PASSED" if not failures else f"\n{len(failures)} SWITCH CHECKS FAILED")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
