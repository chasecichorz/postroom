"""Starting and stopping the background new-mail check (`postroom --background`).

Each account has a switch, "Tell me about new mail when Postroom is closed". While any
switch is on, the check starts when you log in, from an XDG autostart entry that Postroom
writes in ~/.config/autostart. Every desktop that starts programs at login reads that folder
(GNOME, KDE Plasma, MATE, Xfce, Cinnamon, LXQt and the Sona desktop), on any Linux, with
or without systemd. When all switches are off, Postroom removes the entry, and the running
check sees that in Postroom's settings file and ends by itself.

Nothing here imports GTK, so the background check stays small.
"""
from __future__ import annotations

import fcntl
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .config import APP_ID, Config, cache_dir

log = logging.getLogger(__name__)

ENTRY_NAME = f"{APP_ID}.Background.desktop"


def wanted(cfg: Config) -> bool:
    """Whether any account has the switch on."""
    return any(a.notify_closed is True for a in cfg.accounts)


def autostart_dir() -> Path:
    # A test profile (POSTROOM_PROFILE) keeps its own, so a test never reaches the real
    # folder of the person running it.
    override = os.environ.get("POSTROOM_PROFILE")
    if override:
        return Path(override) / "autostart"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "autostart"


def entry_path() -> Path:
    return autostart_dir() / ENTRY_NAME


def lock_path() -> Path:
    return cache_dir() / "background.lock"


# -- how to run Postroom again ----------------------------------------------------------------
def package_parent() -> str:
    """The folder that holds the postroom package: site-packages on Arch, /usr/share/postroom
    on Debian and Fedora, the Nix store on Sona, or a checkout."""
    return str(Path(__file__).resolve().parent.parent)


def command(*args: str) -> list[str]:
    """Postroom, run as this one is (same Python, same modules), with `args`."""
    py = [sys.executable] + (["-I"] if sys.flags.isolated else [])
    code = ("import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); sys.argv[0] = 'postroom'; "
            "runpy.run_module('postroom', run_name='__main__')")
    return py + ["-c", code, package_parent(), *args]


def _exec_quote(word: str) -> str:
    """Quote one word for a desktop entry's Exec line (Desktop Entry Specification)."""
    if word and not any(c in word for c in ' \t\n"\'\\><~|&;$*?#()`%='):
        return word
    for c in '\\"`$':
        word = word.replace(c, "\\" + c)
    return '"' + word.replace("%", "%%") + '"'


def exec_line() -> tuple[str, str]:
    """(Exec, TryExec) for the login entry. By name when `postroom` is on the PATH, as it is
    when Postroom is installed: a name still works after an update moves the program (on
    Sona every update does). Otherwise this very Postroom, by its full path."""
    if shutil.which("postroom"):
        return "postroom --background", "postroom"
    line = " ".join(_exec_quote(w) for w in command("--background"))
    # A desktop entry's values have their own escapes, read before the quotes above.
    return line.replace("\\", "\\\\"), ""


ENTRY = """[Desktop Entry]
Type=Application
Name=Postroom new mail check
Comment=Tells you about new mail while Postroom is closed. Turn it off in Postroom: File, Edit Account.
Exec={exec}
{tryexec}Icon=mail-unread
Terminal=false
X-GNOME-Autostart-enabled=true
"""


def write_entry() -> Path:
    path = entry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    exe, tryexec = exec_line()
    text = ENTRY.format(exec=exe, tryexec=f"TryExec={tryexec}\n" if tryexec else "")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)
    return path


def remove_entry() -> None:
    try:
        entry_path().unlink()
    except FileNotFoundError:
        pass


# -- the running check ------------------------------------------------------------------------
def running_pid() -> int | None:
    """The process number of the running background check, or None. It holds a lock on
    background.lock and has written its number there."""
    try:
        f = open(lock_path(), "r+")
    except OSError:
        return None
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                return int(f.read().strip() or 0) or None
            except ValueError:
                return None
        fcntl.flock(f, fcntl.LOCK_UN)
        return None


def spawn(cmd: list[str], env: dict | None = None) -> None:
    """Start a program on its own, and collect it when it ends (no zombie left behind)."""
    proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()


def start_now() -> bool:
    """Start the background check (it ends again by itself if one is running already)."""
    try:
        spawn(command("--background"))
        return True
    except OSError as e:
        log.warning("starting the background check failed: %s", e)
        return False


def stop_running() -> None:
    """End the running background check. It also ends by itself when it sees every switch
    off; this makes sure. Only the process that holds Postroom's lock and says it is
    Postroom's background check is told to stop."""
    pid = running_pid()
    if not pid or pid == os.getpid():
        return
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        cmdline = []
    if cmdline and b"--background" not in cmdline:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def apply(cfg: Config, was_on: set[str]) -> None:
    """Make starting at login follow the switches, after they were saved in `cfg`.
    `was_on` is the ids of the accounts whose switch was on before. A switch just turned on
    starts the check at once; all of them off removes the login entry and stops it."""
    now_on = {a.id for a in cfg.accounts if a.notify_closed is True}
    if not now_on:
        if was_on or entry_path().exists():
            remove_entry()
        stop_running()
        return
    if now_on - was_on:
        # Written again only when a switch is turned on, so an entry you switched off in
        # your desktop's list of startup programs stays off until you turn a switch on.
        write_entry()
        start_now()
