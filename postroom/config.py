"""Accounts and settings, stored as JSON under the XDG config directory."""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_ID = "io.github.postroom.Postroom"
APP_NAME = "Postroom"


def _xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / default)


def config_dir() -> Path:
    override = os.environ.get("POSTROOM_PROFILE")
    if override:
        return Path(override) / "config"
    return _xdg("XDG_CONFIG_HOME", ".config") / "postroom"


def cache_dir() -> Path:
    override = os.environ.get("POSTROOM_PROFILE")
    if override:
        return Path(override) / "cache"
    return _xdg("XDG_CACHE_HOME", ".cache") / "postroom"


class DamagedConfig(Exception):
    """The settings file could not be read (only from Config.load(keep_damaged=False))."""


@dataclass
class Account:
    name: str                      # what the account list shows, e.g. "Personal"
    email: str
    full_name: str = ""            # shown to recipients in From
    username: str = ""             # login; defaults to email
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    imap_security: str = "ssl"     # "ssl" (TLS from the start) or "starttls"
    smtp_security: str = ""        # "ssl" or "starttls"; empty means by port (465 is ssl)
    auth: str = "password"         # "password" (app password) or "oauth2" (browser sign-in)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    account_type: str = "auto"
    #: "Tell me about new mail when Postroom is closed": True or False once you chose, None
    #: for an account from before there was a choice (Postroom asks you once).
    notify_closed: bool | None = None

    @property
    def login(self) -> str:
        return self.username or self.email

    @property
    def smtp_uses_ssl(self) -> bool:
        return self.smtp_security == "ssl" if self.smtp_security else self.smtp_port == 465

    @property
    def is_gmail(self) -> bool:
        return self.imap_host.lower().endswith(("gmail.com", "googlemail.com"))

    @property
    def is_icloud(self) -> bool:
        return self.imap_host.lower().endswith(".mail.me.com")


@dataclass
class Settings:
    conversations: bool = True       # group the message list into conversations
    prefer_html: bool = False        # read the HTML part (as text) instead of the plain part
    mark_read_on_open: bool = True   # mark a message read when you open it (Enter / reading pane)
    check_minutes: int = 2           # how often to check for new mail
    new_mail_sound: bool = True      # play the chime when new mail arrives
    new_mail_announce: bool = True   # say who it is from
    window_width: int = 1200
    window_height: int = 800


@dataclass
class Config:
    accounts: list[Account] = field(default_factory=list)
    settings: Settings = field(default_factory=Settings)
    #: Set by load() when the settings file could not be read properly: what to tell you.
    problem: str = field(default="", compare=False)

    @property
    def path(self) -> Path:
        return config_dir() / "config.json"

    @classmethod
    def load(cls, keep_damaged: bool = True) -> "Config":
        """Read the settings. A damaged file is put aside (see _damaged) unless
        `keep_damaged` is False, as for the background check, which only reads: then
        DamagedConfig is raised and the file is left for the window to deal with."""
        cfg = cls()
        try:
            text = cfg.path.read_text()
        except FileNotFoundError:
            return cfg
        except (OSError, ValueError) as e:   # ValueError: not text at all
            if not keep_damaged:
                raise DamagedConfig(str(e)) from e
            return cfg._damaged(f"it couldn't be read ({e})")
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("not a settings file")
        except ValueError as e:
            if not keep_damaged:
                raise DamagedConfig("it was damaged") from e
            return cfg._damaged("it was damaged")
        known_a = {f.name for f in fields(Account)}
        known_s = {f.name for f in fields(Settings)}
        skipped = 0
        accounts = data.get("accounts", [])
        for a in accounts if isinstance(accounts, list) else []:
            try:
                cfg.accounts.append(Account(**{k: v for k, v in a.items() if k in known_a}))
            except (TypeError, AttributeError):   # an entry without a name or address
                skipped += 1
        try:
            cfg.settings = Settings(**{k: v for k, v in data.get("settings", {}).items()
                                       if k in known_s})
        except (TypeError, AttributeError):
            pass
        if skipped and keep_damaged:
            cfg._damaged(f"{skipped} account{'s' if skipped != 1 else ''} in it couldn't be read")
        return cfg

    def _damaged(self, why: str) -> "Config":
        """The settings file is no good. Keep it under another name instead of saving an
        empty one over it when Postroom closes, so the accounts in it are not lost for good."""
        kept = self.path.with_name("config.damaged.json")
        try:
            self.path.replace(kept)
            where = f" The old file was kept as {kept}."
        except OSError:
            where = ""
        self.problem = f"Postroom's settings file couldn't be used: {why}.{where}"
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            f.write(json.dumps({
                "accounts": [asdict(a) for a in self.accounts],
                "settings": asdict(self.settings),
            }, indent=2))
            # On the disk before it replaces the old file, so a power cut can't leave an
            # empty settings file behind.
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.path)

    def account(self, account_id: str) -> Account | None:
        return next((a for a in self.accounts if a.id == account_id), None)
