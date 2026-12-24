# Postroom

A keyboard-first Linux email client laid out like Kelly Ford's
[QuickMail](https://github.com/kellylford/QuickMail): accounts and folders on the left,
messages and the reading pane on the right, and everything reachable from the keyboard.
Built with GTK 4 and Python, and designed for Cthulhu and other AT-SPI screen readers.

## Running it

```sh
./bin/postroom
```

It needs Python 3, GTK 4, PyGObject and libsecret, which are all standard on Arch
(`gtk4 python-gobject libsecret`). To install it as a package, see Installing below.

The first time it starts, the Add Account window opens. The Account type combo box
offers Find from email address, Gmail, Outlook / Microsoft 365, Yahoo, AOL, Fastmail,
iCloud, and Other. Other lets you enter custom IMAP and SMTP servers. Provider
selection supplies server discovery defaults; it does not change the account’s
authentication method or create an OAuth registration. For Gmail:

1. Turn on two-step verification for your Google account if it isn't on already.
2. Create an app password at <https://myaccount.google.com/apppasswords>.
3. In Add Account, enter your Gmail address and that app password. Leave the server settings alone.

For iCloud (addresses ending in icloud.com, me.com or mac.com):

1. Turn on two-factor authentication for your Apple Account if it isn't on already.
2. Create an app-specific password at <https://account.apple.com>, under Sign-In and
   Security, App-Specific Passwords.
3. In Add Account, enter your iCloud address and that password, dashes included. Leave
   the server settings alone. Your normal Apple Account password will not work.

### Where your password is kept

If a keyring is running (GNOME Keyring, KWallet, KeePassXC), the app password is stored
there. If not, which is usual on i3, it goes in `~/.config/postroom/passwords.json`, which
only your user can read (permissions 600). To use a keyring instead, install
`gnome-keyring`, start it with your session, and add the account again.

## Adding an account

Type your email address. Postroom finds the server settings for you, the way Thunderbird
does: it asks your provider first, then Thunderbird's public provider database, then the
provider behind your domain's mail (MX) record, and last it tries the usual server names.
It uses HTTPS only and sends just your domain, never your address. You only need Server
settings if all of that fails.

Then either:

- **App password**: type or paste it. Postroom says how many characters the field holds,
  and Alt+W shows it if you want to check it.
- **Sign in with browser** (Alt+B): Postroom opens your provider's sign-in page in your web
  browser. You sign in there, the browser hands Postroom a one-time code on 127.0.0.1, and
  Postroom keeps a refresh token in place of a password. Available for providers whose registration supports Postroom’s local callback.
  Yahoo and AOL currently need app passwords.

Postroom uses Thunderbird's public registrations for Google, Microsoft and Fastmail, so the
sign-in page names Thunderbird. To use your own registrations instead, put the client IDs in
`~/.config/postroom/oauth-clients.json`:

```json
{"accounts.google.com": {"client_id": "….apps.googleusercontent.com", "client_secret": "…"},
 "login.microsoftonline.com": {"client_id": "…"}}
```

An entry there takes priority over the built-in IDs.

## New mail

Every couple of minutes Postroom checks the folder you're in and every account's Inbox.
New mail plays a short chime (Postroom's own sound, made by the app) and says who it is
from, like "New mail from Ann Lee: Lunch on Friday?". The View menu turns the sound
(Play a Sound for New Mail) and the announcement (Say Who New Mail Is From) on or off.

### When Postroom is closed

Each account has a switch in File, Edit Account (Alt+A there): **Tell me about new mail
when Postroom is closed**. While it is on, Postroom keeps watching that account's Inbox
after you close the window, from the moment you log in, and tells you about new mail
with its chime, the spoken words above and a desktop notification. Activate the
notification (Enter on it in the Sona desktop's list, Super+N, or a click elsewhere) and
Postroom opens with that message in the reading pane.

- New accounts have the switch on. Accounts you had before this came are not turned on
  by themselves: the first time the new Postroom starts, it asks you once for each of
  them ("New mail in Personal while Postroom is closed?"). Yes turns it on; No, Escape or
  closing the question leaves it off. Either way you can change it in Edit Account.
- Turning a switch on starts the check at once; it starts by itself at every login while
  any switch is on. Turn every switch off and it stops at once and no longer starts at
  login. How: Postroom writes a login entry,
  `~/.config/autostart/io.github.postroom.Postroom.Background.desktop`, which every desktop
  that starts programs at login reads (GNOME, KDE Plasma, MATE, Xfce, Cinnamon, LXQt, the
  Sona desktop), and removes it when all switches are off. Your desktop's list of startup
  programs shows it as "Postroom new mail check"; switched off there, it stays off until
  you turn a switch on again in Postroom.
- Mail comes at once where the server can say so (IMAP IDLE: Gmail, Outlook, iCloud,
  Fastmail and most others) and Python is 3.14 or later. Otherwise Postroom looks every
  few minutes. In between it sleeps: no checking, nothing for the processor to do.
- It stays quiet, and keeps no connection open, while the Postroom window is open: the
  window tells you itself. It never tells you about the same mail twice, nor about mail
  the window already showed you, nor about mail already read elsewhere.
- Do not disturb is kept: the Sona desktop's (Super+Control+N), GNOME's and Cinnamon's
  "notifications off", KDE Plasma's and Xfce's do not disturb. Then there is no sound and
  nothing is said; the notification is still sent, and your notification service keeps
  it quietly. On the Sona desktop the notification is read by your screen reader, so
  Postroom does not speak it as well. Elsewhere Postroom speaks through the Sona screen
  reader add-on when there is one, or speech-dispatcher (`spd-say`).
- A lost network, or the computer sleeping, is waited out: it looks again as soon as
  the network is back or the computer wakes. A browser sign-in is renewed as the window
  does it. A password the server refuses is not tried again and again (that can get an
  account locked): it waits half an hour, or until you save the account again.
- Its log is `~/.cache/postroom/background.log` (no subjects or senders are written there).

Window managers that don't start login entries by themselves (i3, sway) can run it from
their own startup, for example in `~/.config/i3/customizations`:

```
exec --no-startup-id postroom --background
```

It checks only the accounts whose switch is on, and ends by itself when none is.

## Address book

Postroom learns addresses from your mail: people who write to you, and especially people
you write to (it reads your Sent folder once to get started). Automated senders such as
no-reply are left out. For Gmail accounts that use Sign in with browser, your Google
contacts are brought in too, every few hours or right away with File, Update Contacts from
Google. Postroom only reads your contacts and never changes them.

In To and Cc, type two or more letters of a name or address. The best match is spoken,
like "Ann Lee, ann@example.com, 1 of 3". Down and Up step through the matches, Enter or Tab
adds one, and Escape dismisses the suggestions without closing the message.

## Layout

| Pane | Get there with |
|---|---|
| Accounts | Ctrl+1 |
| Folders | Ctrl+2 |
| Messages | Ctrl+3 |
| Reading pane | Enter on a message |
| Status bar | Ctrl+9 |

Tab and Shift+Tab move through the panes the way QuickMail does: Accounts, Folders,
Messages, then the reading pane (attachments, then the message), and wrap around. Arrow keys
move within a pane. The menu bar (F10 or Alt) and the status bar (Ctrl+9) are not Tab stops;
Escape on the menu bar returns to where you were. F6 and Shift+F6 move through all the panes,
including the status bar. F1 lists every shortcut.

The message list groups mail into conversations. Right expands a conversation, Left
collapses it or goes back to the conversation. Turn grouping off in the View menu. Type
letters to jump to a sender. Messages are marked read when you open them, not when you
arrow past them.

## Keyboard shortcuts

These match QuickMail's wherever QuickMail has the same command.

| Keys | Action |
|---|---|
| Ctrl+N | New message |
| Ctrl+R / Ctrl+Shift+R | Reply / Reply all |
| Ctrl+Shift+F | Forward |
| Delete | Delete (moves to Trash) |
| Ctrl+Shift+M | Archive |
| Ctrl+Q / Ctrl+U | Mark read / unread |
| K | Star or unstar |
| Alt+Down / Alt+Up | Next / previous unread |
| Alt+I | Go to the Inbox |
| Alt+A | Attachments of the open message |
| Ctrl+Shift+O | Links in the open message |
| Ctrl+Shift+H | Switch between the plain text and formatted versions |
| Ctrl+Shift+B | Open the message in your web browser |
| Enter on an account | Open that account's Inbox |
| F5 | Check for mail |
| Shift+F10 or Menu | Message actions |

In the compose window: Alt+T To, Alt+C Cc, Alt+U Subject, Alt+Y body, Alt+A attach,
Ctrl+S save draft, Ctrl+Enter or Alt+S send, and Escape save the draft and close.
The Discard button asks before deleting your saved draft.

## Drafts and sending

Postroom automatically saves unfinished messages on this computer after a short
pause in editing. To resume one, use File, Saved Drafts. The saved copy includes
attachments, From account, reply headers and the body cursor position. Ctrl+S
saves immediately; Escape saves and closes. Closing the main window saves open
composers; quitting waits for any send in progress, for up to 3 minutes. If the
mail server has not answered by then, the message window says so, keeps the message
as a draft whose delivery is uncertain, and may be closed (and Postroom quit); check
Sent before sending it again. Closing a message window while it is still sending
(Alt+F4, or the window's close button) asks first: Keep Waiting, or Close Anyway,
which keeps the message as a draft whose delivery is uncertain in the same way.
Discard explicitly removes a
draft after confirmation. Drafts currently stay local rather than synchronizing
to your provider's Drafts folder.

If the server accepts only some recipients, Postroom tells you which ones and
leaves only the rejected recipients in the draft for retry. If the connection
fails during sending, delivery may be uncertain: check Sent and the recipients
before choosing Send Again. Postroom never retries SMTP delivery automatically.

File, Local Sent Copies lets you read or save an .eml copy of messages accepted by
the sending server, including attachments. The copy identifies the accepted
recipients; acceptance does not guarantee final delivery to their inboxes. A
failure to file the server's Sent copy is reported separately from delivery. The
message window closes as soon as the mail is accepted; the copy in Sent is filed
afterwards, so a slow Sent folder never keeps the window open.

## Search and older mail

Ctrl+F or View, Find Messages opens a separate search window for the current
folder. Search sender, To/Cc recipients, subject, body, or headers and body together.
You can restrict it to unread or starred mail and supply dates as YYYY-MM-DD.
Since includes that day; Before excludes it. Server search covers the folder's
mail, including messages outside the cache. Downloaded-mail search uses cached
headers and bodies already opened on this computer; it cannot search bodies
that have not been downloaded.

Results appear in the existing message list. Escape in that list or View, Clear
Search restores the folder and its earlier selection. View, Load Older Messages
loads the next 500 earlier messages, or another page of search results. Deliberate
history loading increases the folder's cache allowance so routine refreshes keep
that larger history window. No extra controls are added to the main Tab order.

## Installing

`install.sh` builds a native package for your distribution and installs it. Run it as
your normal user; it asks for your sudo password when it installs.

```sh
sh install.sh               # Arch (makepkg), Debian/Ubuntu (.deb) or Fedora (.rpm)
sh install.sh --build-only  # only build the package
sh install.sh --generic     # other distributions: copy into /usr/local
sh install.sh --uninstall   # remove it again
```

You can also build each package by hand:

- Arch: `python3 packaging/make_source.py && makepkg -si`
- Debian or Ubuntu: `python3 packaging/build_deb.py`, then
  `sudo apt install ./dist/postroom_0.2.0-1_all.deb`
- Fedora: `sudo dnf install rpm-build`, `python3 packaging/make_source.py`, then
  `rpmbuild -bb --define "_sourcedir $PWD" packaging/postroom.spec`

Dependencies are pulled in by the package manager: Python 3.10 or later, PyGObject,
GTK 4 and libsecret. Speech Dispatcher and PipeWire are recommended for new mail
while Postroom is closed. The Debian and Fedora packages keep Postroom's modules in
/usr/share/postroom; the Arch package uses Python's site-packages.

The packages install /usr/bin/postroom and a desktop entry. If you keep a checkout
launcher at ~/.local/bin/postroom, your PATH may still choose it first; `type -a
postroom` shows both. Your settings in ~/.config/postroom are never touched.

Browser sign-in uses Thunderbird's public OAuth client IDs unless you add your own
in `~/.config/postroom/oauth-clients.json`.

## Tests

```sh
python3 -m unittest tests.test_core                                # mail, cache, threading
python3 -m unittest tests.test_accounts                            # finding servers, browser sign-in
python3 -m unittest tests.test_contacts                            # address book, Google contacts
python3 -m unittest tests.test_background                          # new mail while closed: the parts
python3 -m unittest tests.test_background_service                  # ...and all of it, in a private session
python3 -m unittest tests.test_readiness tests.test_ui_guards       # drafts, sending, search, history and guards
xvfb-run -a dbus-run-session -- python3 -m tests.completion_probe  # what To suggestions say
xvfb-run -a dbus-run-session -- python3 -m tests.ui_smoke          # the window, on a hidden screen
xvfb-run -a dbus-run-session -- python3 -m tests.menu_probe        # asserted real-key menu checks
xvfb-run -a dbus-run-session -- python3 -m tests.a11y_probe        # what a screen reader is told
xvfb-run -a dbus-run-session -- python3 -m tests.switch_probe      # the new-mail question and switch
python3 -m tests.fake_app                                          # try it with a pretend account
```

## Files

- `~/.config/postroom/config.json`: accounts and settings
- `~/.config/postroom/drafts.db`: private local drafts, attachments and accepted-mail copies
- `~/.cache/postroom/cache.db`: local headers (initially 500, normally up to 1000 per folder; expanded when you load older mail) and recently opened bodies
- `~/.cache/postroom/postroom.log`: log, useful when something goes wrong

## Licenses

Postroom is free software: you can redistribute it and/or modify it under the terms of
the GNU General Public License as published by the Free Software Foundation, either
version 3 of the License, or (at your option) any later version. See
[LICENSES/GPL-3.0-or-later.txt](LICENSES/GPL-3.0-or-later.txt).

`postroom/autoconfig.py` and `postroom/oauth2.py` are ported from Thunderbird's account
setup and OAuth code and stay under the [Mozilla Public License 2.0](https://mozilla.org/MPL/2.0/),
as that license requires. Thunderbird's source is at
<https://github.com/thunderbird/thunderbird-desktop>.
