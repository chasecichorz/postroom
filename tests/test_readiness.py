"""Durability, partial delivery, safe IMAP mutations, history and search."""
import os
from pathlib import Path
import smtplib
import tempfile
import unittest
from unittest.mock import Mock, patch

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

os.environ['POSTROOM_PROFILE'] = tempfile.mkdtemp(prefix='postroom-readiness-')
os.environ['POSTROOM_NO_KEYRING'] = '1'

from postroom.config import Account
from postroom.drafts import DraftStore
from postroom import sending
from postroom.imap import ImapClient, ImapError
from postroom.mime import Attachment
from postroom.models import Message
from postroom.search import Query
from postroom.session import AccountSession
from postroom.store import Store
from tests.fake_imap import FakeClient, Mailbox, _raw


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'drafts.db'
        self.repo = DraftStore(self.path)
        self.addCleanup(self.repo.close)

    def test_restart_keeps_body_attachments_reply_identity_and_cursor(self):
        draft = sending.Draft(to='Ann <ann@example.com>', body='Unfinished text',
                              reply_source=('a', 'INBOX', 42), in_reply_to='<original@example.com>',
                              attachments=[Attachment('report.txt', 'text/plain', b'work')])
        self.repo.save('account', draft, 9)
        other = DraftStore(self.path)
        self.addCleanup(other.close)
        account, restored, cursor = other.load(draft.id)
        self.assertEqual((account, cursor), ('account', 9))
        self.assertEqual(restored, draft)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_replace_and_discard_are_atomic(self):
        draft = sending.Draft(body='first', attachments=[Attachment('one', 'text/plain', b'1')])
        self.repo.save('a', draft)
        draft.body = 'second'
        draft.attachments = [Attachment('two', 'text/plain', b'2')]
        self.repo.save('a', draft)
        self.assertEqual(self.repo.load(draft.id)[1].attachments[0].filename, 'two')
        self.repo.delete(draft.id)
        self.assertEqual(self.repo.list(), [])
        self.assertEqual(self.repo.db.execute('SELECT count(*) FROM attachments').fetchone()[0], 0)

    def test_delivery_record_removes_sent_draft_but_retains_copy(self):
        draft = sending.Draft(body='delivered', delivery_state='sent')
        self.repo.save('a', draft)
        self.repo.accepted('a', draft, b'raw accepted mail', ['ann@example.com'])
        self.assertEqual(self.repo.list(), [])
        self.assertEqual(self.repo.db.execute('SELECT raw FROM sent_copies').fetchone()[0], b'raw accepted mail')


class SendingTests(unittest.TestCase):
    def setUp(self):
        self.account = Account(name='Test', email='me@example.com')
        self.draft = sending.Draft(to='Ann <ann@example.com>, Bob <bob@example.com>', subject='Test')
        self.server = Mock()
        self.server.send_message.return_value = {}

    def deliver(self):
        with patch.object(sending.smtplib, 'SMTP_SSL', return_value=self.server):
            return sending.send(self.account, 'not-a-real-password', sending.build(self.account, self.draft))

    def test_partial_delivery_reports_successes_and_failures(self):
        self.server.send_message.return_value = {'bob@example.com': (550, b'no such user')}
        result = self.deliver()
        self.assertEqual(result.accepted, ['ann@example.com'])
        self.assertEqual(result.refused, ['bob@example.com'])

    def test_lost_response_is_uncertain_not_automatically_retried(self):
        self.server.send_message.side_effect = smtplib.SMTPServerDisconnected('lost after DATA')
        with self.assertRaises(sending.DeliveryUncertain):
            self.deliver()
        self.assertEqual(self.server.send_message.call_count, 1)

    def test_all_recipients_rejected_is_a_definite_failure(self):
        self.server.send_message.side_effect = smtplib.SMTPRecipientsRefused({'ann@example.com': (550, b'no')})
        with self.assertRaises(sending.SendError) as caught:
            self.deliver()
        self.assertNotIsInstance(caught.exception, sending.DeliveryUncertain)

    def test_failed_cleanup_does_not_invalidate_accepted_mail(self):
        self.server.close.side_effect = OSError('closed')
        self.assertEqual(len(self.deliver().accepted), 2)

    def test_retry_envelope_only_contains_failed_recipients(self):
        with patch.object(sending.smtplib, 'SMTP_SSL', return_value=self.server):
            sending.send(self.account, 'fake', sending.build(self.account, self.draft), ['bob@example.com'])
        self.assertEqual(self.server.send_message.call_args.kwargs['to_addrs'], ['bob@example.com'])

    def test_message_id_is_stable_across_recovery_and_retry(self):
        first = sending.build(self.account, self.draft)['Message-ID']
        self.assertEqual(first, sending.build(self.account, self.draft)['Message-ID'])


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'cache.db')
        self.addCleanup(self.store.db.close)
        self.repo = DraftStore(Path(self.temp.name) / 'drafts.db')
        self.addCleanup(self.repo.close)
        self.account = Account(name='Test', email='me@gmail.com')
        self.session = AccountSession(self.account, self.store, self.repo)
        self.addCleanup(self.session.pool.shutdown, wait=True)
        self.session.client = Mock()

    def test_partial_send_persists_only_pending_recipients(self):
        draft = sending.Draft(to='ann@example.com', cc='bob@example.com', body='hi')
        self.repo.save(self.account.id, draft)
        with patch('postroom.session.credentials.secret', return_value='fake'), \
             patch('postroom.sending.send', return_value=sending.SendResult(['ann@example.com'], ['bob@example.com'])):
            self.session.send(draft)
        recovered = self.repo.load(draft.id)[1]
        self.assertEqual(recovered.delivery_state, 'partial')
        self.assertEqual((recovered.to, recovered.cc), ('', 'bob@example.com'))
        self.assertEqual(recovered.pending_recipients, ['bob@example.com'])

    def test_mutation_is_not_replayed_on_connection_loss(self):
        self.session.client.move.side_effect = OSError('lost after move')
        with self.assertRaises(ImapError):
            self.session.move('INBOX', [1], 'Trash')
        self.assertEqual(self.session.client.move.call_count, 1)

    def test_sent_copy_failure_is_warning_not_failed_delivery(self):
        self.account.imap_host = 'mail.example.com'
        self.session.folders = []
        with patch('postroom.session.credentials.secret', return_value='fake'), \
             patch('postroom.sending.send', return_value=sending.SendResult(['ann@example.com'])):
            draft = sending.Draft(to='ann@example.com')
            result = self.session.send(draft)
        self.assertEqual(result.warning, '')           # the mail itself was accepted
        self.assertTrue(result.raw)
        self.session.client.append.assert_not_called()  # Sent is filed afterwards, on its own
        warning = self.session.file_sent_copy(draft, result.raw)
        self.assertIn('no Sent folder', warning)
        self.assertEqual(self.repo.list(), [])

    def test_a_silent_sent_folder_cannot_hold_up_the_send(self):
        from postroom.models import Folder
        self.account.imap_host = 'mail.example.com'
        self.session.folders = [Folder(path='Sent', name='Sent', delimiter='/', special='sent')]
        self.session.client.append.side_effect = OSError('timed out')
        with patch('postroom.session.credentials.secret', return_value='fake'), \
             patch('postroom.sending.send', return_value=sending.SendResult(['ann@example.com'])):
            draft = sending.Draft(to='ann@example.com')
            result = self.session.send(draft)
        self.assertEqual(result.accepted, ['ann@example.com'])
        self.session.client.append.assert_not_called()
        warning = self.session.file_sent_copy(draft, result.raw)
        self.assertIn('could not be confirmed', warning)

    def test_send_from_an_unopened_account_still_finds_sent(self):
        from postroom.models import Folder
        self.account.imap_host = 'mail.example.com'
        self.session.folders = []   # this account was never selected in the window
        self.store.save_folders(self.account.id, [Folder(path='Sent', name='Sent', delimiter='/', special='sent')])
        with patch('postroom.session.credentials.secret', return_value='fake'), \
             patch('postroom.sending.send', return_value=sending.SendResult(['ann@example.com'])):
            draft = sending.Draft(to='ann@example.com')
            result = self.session.send(draft)
            warning = self.session.file_sent_copy(draft, result.raw)
        self.assertEqual(self.session.client.append.call_args[0][0], 'Sent')
        self.assertNotIn('no Sent folder', warning)

    def test_quitting_does_not_wait_for_a_stuck_read(self):
        import threading
        import time
        from postroom import session
        gate = threading.Event()
        self.addCleanup(gate.set)

        def sync_folder(path):
            gate.wait(20)
        self.session.submit(sync_folder, 'INBOX')
        self.session.shutdown()
        with patch.object(AccountSession, 'GOODBYE_TIME', 0.1), \
             patch.object(session, '_sessions', {self.session}):
            start = time.monotonic()
            session.finish_all()
        self.assertLess(time.monotonic() - start, 5)

    def test_quitting_waits_for_a_change_in_progress(self):
        import time
        from postroom import session
        done = []

        def move(path, uids, dest):
            time.sleep(0.5)
            done.append('move')
        self.session.submit(move, 'INBOX', [1], 'Trash')
        self.session.shutdown()
        with patch.object(session, '_sessions', {self.session}):
            session.finish_all()
        self.assertEqual(done, ['move'])

    def test_closing_keeps_queued_changes_and_drops_queued_reads(self):
        import threading
        gate, order = threading.Event(), []
        self.session.client.close = lambda: order.append('bye')

        def sync_folder(path):          # a read that is running when the window closes
            gate.wait(5)
            order.append('sync')

        def fetch_body(path, uid):      # a read still waiting its turn
            order.append('fetch')

        def move(path, uids, dest):     # a change you were already told had happened
            order.append('move')

        def set_flag(path, uids, flag, on):
            order.append('flag')
        self.session.submit(sync_folder, 'INBOX')
        self.session.submit(fetch_body, 'INBOX', 1)
        self.session.submit(move, 'INBOX', [1], 'Trash')
        self.session.submit(set_flag, 'INBOX', [2], '\\Seen', True)
        self.session.shutdown()
        gate.set()
        self.session.pool.shutdown(wait=True)
        self.assertEqual(order, ['sync', 'move', 'flag', 'bye'])

    def test_changes_are_dropped_once_closing_has_taken_too_long(self):
        done = []

        def move(path, uids, dest):
            done.append(uids)
        self.session.CLOSING_TIME = -1
        self.session.shutdown()
        with self.assertRaises(RuntimeError):   # the queue is closed to new work
            self.session.submit(move, 'INBOX', [1], 'Trash')
        self.assertEqual(done, [])

    def test_search_does_not_pollute_history_cache(self):
        recent = Message(self.account.id, 'INBOX', 100, subject='Recent')
        older = Message(self.account.id, 'INBOX', 2, subject='Found in search')
        self.store.reset_folder(self.account.id, 'INBOX', 1)
        self.store.upsert([recent])
        self.session.client.select.return_value = (100, 1)
        self.session.client.search_uids.return_value = [2]
        self.session.client.fetch_headers.return_value = [older]
        found, more = self.session.search('INBOX', Query('Found', 'subject'))
        self.assertEqual(found, [older])
        self.assertEqual(self.store.uids(self.account.id, 'INBOX'), [100])

    def test_server_search_invalidates_bodies_after_uid_validity_change(self):
        self.store.reset_folder(self.account.id, 'INBOX', 1)
        self.store.save_body(self.account.id, 'INBOX', 7, b'old message with reused UID')
        self.session.client.select.return_value = (1, 2)
        self.session.client.search_uids.return_value = []
        self.session.search('INBOX', Query())
        self.assertIsNone(self.store.body(self.account.id, 'INBOX', 7))
        self.assertEqual(self.store.uidvalidity(self.account.id, 'INBOX'), 2)

    def test_history_pages_uid_gaps_and_survives_normal_sync(self):
        FakeClient.mailbox = Mailbox()
        fake = FakeClient(self.account, 'secret')
        self.session.client = fake
        self.addCleanup(setattr, FakeClient, 'mailbox', None)
        for i in range(1010):
            fake.mb.add('INBOX', _raw(i + 100, 'old@example.com', f'Old {i}', 'body', i + 1, str(i)), {'\\seen'}, str(i))
        self.session.sync_folder('INBOX')
        self.assertEqual(len(self.store.uids(self.account.id, 'INBOX')), 500)
        count, more = self.session.load_older('INBOX')
        self.assertEqual((count, more), (500, True))
        count, more = self.session.load_older('INBOX')
        self.assertEqual(count, 15)
        self.assertFalse(more)
        self.session.sync_folder('INBOX')
        self.assertEqual(len(self.store.uids(self.account.id, 'INBOX')), 1015)


class SentCopyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = DraftStore(Path(self.temp.name) / 'drafts.db')
        self.addCleanup(self.repo.close)

    def _sent(self, account):
        draft = sending.Draft(to='ann@example.com')
        draft.delivery_state = 'sent'
        self.repo.accepted(account, draft, b'raw', ['ann@example.com'])

    def test_old_and_surplus_copies_are_cleared_out(self):
        self.repo.SENT_COPIES_KEPT = 3
        for _ in range(5):
            self._sent('a')
        self.assertEqual(len(self.repo.list_sent()), 3)
        with self.repo.lock, self.repo.db:
            self.repo.db.execute('UPDATE sent_copies SET created = created - 91 * 86400 '
                                 'WHERE id = (SELECT min(id) FROM sent_copies)')
        self._sent('a')
        self.assertEqual(len(self.repo.list_sent()), 3)   # the newest three, none too old

    def test_removing_an_account_removes_its_copies_only(self):
        self._sent('a')
        self._sent('b')
        self.repo.forget_account('a')
        self.assertEqual([row[1] for row in self.repo.list_sent()], ['b'])


class SearchTests(unittest.TestCase):
    def test_unicode_quotes_and_control_character_rejection(self):
        self.assertEqual(Query('Jörg "plan"', 'subject').criteria(), b'SUBJECT "J\xc3\xb6rg \\"plan\\""')
        with self.assertRaises(ValueError):
            Query('x\r\nALL').criteria()

    def test_dates_flags_and_invalid_range(self):
        self.assertEqual(Query(unread=True, starred=True, since='2026-11-01').criteria(),
                         b'UNSEEN FLAGGED SINCE 01-Nov-2026')
        with self.assertRaises(ValueError):
            Query(since='2026-11-02', before='2026-11-01').criteria()
        with self.assertRaises(ValueError):
            Query(before='tomorrow').criteria()

    def test_offline_search_in_downloaded_body_and_headers(self):
        msg = Message('a', 'INBOX', 7, subject='Lunch', from_name='Jörg', from_addr='j@example.com')
        self.assertTrue(Query('JÖRG', 'from').matches(msg))
        self.assertFalse(Query('buried', 'body').matches(msg))
        self.assertTrue(Query('buried', 'body').matches(msg, b'Subject: X\n\nA buried phrase'))


class ImapSafetyTests(unittest.TestCase):
    def test_no_unrestricted_expunge_or_copy_when_server_lacks_safe_capability(self):
        client = ImapClient(Account(name='Test', email='me@example.com'), 'fake')
        client.conn = Mock()
        client.selected = 'INBOX'
        with self.assertRaises(ImapError):
            client.move('INBOX', [1], 'Trash')
        with self.assertRaises(ImapError):
            client.delete_forever('INBOX', [1])
        client.conn.uid.assert_not_called()
        client.conn.expunge.assert_not_called()


class ProviderTests(unittest.TestCase):
    def test_explicit_provider_lookup_uses_provider_domain(self):
        from types import SimpleNamespace
        from postroom.ui.account_dialog import AccountDialog
        dialog = SimpleNamespace(_servers_edited=False, _selected_type='fastmail')
        with patch('postroom.ui.account_dialog.autoconfig.find_config') as lookup:
            AccountDialog._find_servers(dialog, 'me@custom.example')
        lookup.assert_called_once_with('setup@fastmail.com')

    def test_custom_servers_skip_lookup(self):
        from types import SimpleNamespace
        from postroom.ui.account_dialog import AccountDialog
        dialog = SimpleNamespace(_servers_edited=True, _selected_type='other')
        with patch('postroom.ui.account_dialog.autoconfig.find_config') as lookup:
            self.assertIsNone(AccountDialog._find_servers(dialog, 'me@example.com'))
        lookup.assert_not_called()

    def test_icloud_servers_are_built_in(self):
        from types import SimpleNamespace
        from postroom.ui.account_dialog import AccountDialog, ICLOUD
        with patch('postroom.ui.account_dialog.autoconfig.find_config') as lookup:
            # Chosen as the type, with a custom domain's address, and found from the address.
            for kind, email in (('icloud', 'me@custom.example'), ('auto', 'me@icloud.com'),
                                ('auto', 'Me@ME.com'), ('auto', 'me@mac.com')):
                dialog = SimpleNamespace(_servers_edited=False, _selected_type=kind)
                self.assertIs(AccountDialog._find_servers(dialog, email), ICLOUD)
        lookup.assert_not_called()
        self.assertEqual((ICLOUD.incoming.hostname, ICLOUD.incoming.port, ICLOUD.incoming.security),
                         ('imap.mail.me.com', 993, 'ssl'))
        self.assertEqual((ICLOUD.outgoing.hostname, ICLOUD.outgoing.port, ICLOUD.outgoing.security),
                         ('smtp.mail.me.com', 587, 'starttls'))

    def test_icloud_account_sends_with_starttls(self):
        account = Account(name='i', email='me@icloud.com', imap_host='imap.mail.me.com',
                          smtp_host='smtp.mail.me.com', smtp_port=587)
        self.assertTrue(account.is_icloud)
        self.assertFalse(account.is_gmail)
        self.assertFalse(account.smtp_uses_ssl)
        self.assertFalse(Account(name='g', email='g@gmail.com').is_icloud)

    def test_icloud_password_keeps_its_dashes_and_help_names_apple(self):
        from types import SimpleNamespace
        from postroom.ui.account_dialog import AccountDialog, ICLOUD_HELP, GMAIL_HELP
        def dialog(kind, email):
            d = SimpleNamespace(_selected_type=kind, account=None,
                                email=SimpleNamespace(get_text=lambda: email),
                                _password_text=lambda: ' abcd-efgh-ijkl-mnop\n')
            d._is_icloud = lambda: AccountDialog._is_icloud(d)
            return d
        d = dialog('auto', 'me@icloud.com')
        self.assertEqual(AccountDialog._password_for_save(d), 'abcd-efgh-ijkl-mnop')
        self.assertEqual(AccountDialog._help_text(d), ICLOUD_HELP)
        self.assertEqual(AccountDialog._help_text(dialog('icloud', '')), ICLOUD_HELP)
        self.assertEqual(AccountDialog._help_text(dialog('auto', 'me@gmail.com')), GMAIL_HELP)

    def test_editing_type_does_not_change_existing_oauth_registration_or_identity(self):
        from types import SimpleNamespace
        from postroom.ui.account_dialog import AccountDialog
        def field(value):
            return SimpleNamespace(get_text=lambda: value)
        original = Account(name='Existing', email='me@gmail.com', auth='oauth2', id='preserved')
        dialog = SimpleNamespace(account=original, _selected_type='gmail',
                                 name=field('Existing'), full_name=field('Name'),
                                 imap_host=field('imap.gmail.com'), imap_port=field('993'),
                                 smtp_host=field('smtp.gmail.com'), smtp_port=field('465'),
                                 notify_closed=SimpleNamespace(get_active=lambda: False),
                                 _notify_touched=False)
        dialog._notify_choice = lambda: AccountDialog._notify_choice(dialog)
        saved = AccountDialog._account_from_fields(dialog, original.email, original.auth)
        self.assertEqual((saved.id, saved.auth, saved.account_type), ('preserved', 'oauth2', 'gmail'))
        # Saved without touching the switch: None, "keep what it is" (the window keeps an
        # account from before the switch undecided, so Postroom still asks, and does not
        # take "off" as the answer).
        self.assertIsNone(saved.notify_closed)
        dialog._notify_touched = True
        self.assertIs(AccountDialog._account_from_fields(dialog, original.email, original.auth)
                      .notify_closed, False)


    def test_servers_found_by_dns_alone_must_be_confirmed(self):
        from postroom import autoconfig
        from postroom.ui.account_dialog import GMAIL
        server = autoconfig.Server('imap.example.com', 993, autoconfig.SSL)
        for source, ask in (('isp', False), ('db', False), ('mx', True), ('guess', True), ('', True)):
            cfg = autoconfig.ServerConfig(server, server, 'x', source)
            self.assertEqual(autoconfig.needs_confirmation(cfg), ask, source)
        self.assertFalse(autoconfig.needs_confirmation(GMAIL))


class PasswordInputTests(unittest.TestCase):
    def test_other_provider_password_preserves_spaces(self):
        from types import SimpleNamespace
        from postroom.ui.account_dialog import AccountDialog
        dialog = SimpleNamespace(_password_text=lambda: ' pass word ', _selected_type='other')
        self.assertEqual(AccountDialog._password_for_save(dialog), ' pass word ')

    def test_gmail_formatted_app_password_ignores_spaces(self):
        from types import SimpleNamespace
        from postroom.ui.account_dialog import AccountDialog
        dialog = SimpleNamespace(_password_text=lambda: ' app pass ', _selected_type='gmail')
        self.assertEqual(AccountDialog._password_for_save(dialog), 'apppass')


class AccountSaveTests(unittest.TestCase):
    def test_edit_replaces_old_config_record(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from postroom.ui.main_window import MainWindow
        original = Account(name='Before', email='me@gmail.com', auth='oauth2', notify_closed=True)
        # The dialog's switch untouched: None, "keep what it is".
        changed = replace(original, name='After', account_type='gmail', notify_closed=None)
        cfg = SimpleNamespace(accounts=[original], save=Mock())
        cfg.account = lambda account_id: next((a for a in cfg.accounts if a.id == account_id), None)
        window = SimpleNamespace(cfg=cfg, sessions={}, _sending_for=lambda _: False,
                                 _reload_accounts=Mock(), say=Mock(),
                                 _background_on=lambda: {'was'}, _follow_switches=Mock())
        MainWindow._account_saved(window, changed, False)
        self.assertIs(cfg.accounts[0], changed)
        self.assertEqual(cfg.accounts[0].auth, 'oauth2')
        self.assertIs(cfg.accounts[0].notify_closed, True, "an untouched switch keeps its value")
        cfg.save.assert_called_once()
        # Starting and stopping the background check follows the saved switches.
        window._follow_switches.assert_called_once_with({'was'})


class QuitGuardTests(unittest.TestCase):
    def test_quit_saves_all_composers_before_destroying_them(self):
        from types import SimpleNamespace
        from postroom.ui.main_window import MainWindow
        calls = []
        def composer(name):
            return SimpleNamespace(send_btn=SimpleNamespace(get_sensitive=lambda: True),
                                   save_draft=lambda **_: calls.append('save ' + name) or True,
                                   destroy=lambda: calls.append('destroy ' + name))
        window = SimpleNamespace(composers={'a': composer('a'), 'b': composer('b')})
        self.assertTrue(MainWindow.prepare_close(window))
        self.assertEqual(calls, ['save a', 'save b', 'destroy a', 'destroy b'])

    def test_failed_draft_save_blocks_quit(self):
        from types import SimpleNamespace
        from postroom.ui.main_window import MainWindow
        composer = SimpleNamespace(send_btn=SimpleNamespace(get_sensitive=lambda: True),
                                   save_draft=lambda **_: False, present=Mock(), destroy=Mock())
        self.assertFalse(MainWindow.prepare_close(SimpleNamespace(composers={'a': composer})))
        composer.destroy.assert_not_called()


if __name__ == '__main__':
    unittest.main()
