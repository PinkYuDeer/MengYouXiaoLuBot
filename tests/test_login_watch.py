from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from wechat_group_stats.linux_config import load_settings
from wechat_group_stats.login_watch import check_once, mail_credentials, send_mail, valid_login_qr


class LoginWatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.runtime = self.root / '.runtime/linux'
        self.runtime.mkdir(parents=True)
        self.secret = self.runtime / 'login-mail.env'
        self.secret.write_text('SMTP_HOST=smtp.example.com\nSMTP_PORT=465\nSMTP_SECURITY=SSL\n'
                               'SMTP_USERNAME=bot@example.com\nSMTP_PASSWORD=test-secret\nSMTP_FROM=bot@example.com\n')
        self.secret.chmod(0o600)
        self.settings = copy.deepcopy(load_settings())
        self.settings['login_email']['enabled'] = True
        self.sender = Mock()

    def check(self, status, now, qr=None):
        probe = Mock(return_value={'status': status, **({'qr': str(qr)} if qr else {})})
        return check_once(self.root, self.settings, now=now, probe=probe, sender=self.sender)

    def test_online_and_disabled_do_not_send_or_capture(self):
        self.assertEqual(self.check('online', 100), 'online')
        self.settings['login_email']['enabled'] = False
        self.secret.unlink()
        self.assertEqual(self.check('login_required', 200), 'disabled')
        self.sender.assert_not_called()

    def test_confirm_offline_and_limit_retries(self):
        qr = self.runtime / 'login-qr.png'
        qr.write_bytes(b'png')
        self.assertEqual(self.check('login_required', 100, qr), 'confirming_offline')
        self.assertEqual(self.check('login_required', 110, qr), 'too_soon')
        self.assertEqual(self.check('login_required', 160, qr), 'sent_with_qr')
        self.assertEqual(self.check('login_required', 220, qr), 'cooldown')
        self.sender.assert_called_once()
        self.assertEqual(self.sender.call_args.args[1], '356929932@qq.com')

    def test_unknown_requires_new_consecutive_offline_checks(self):
        self.check('login_required', 100)
        self.check('unknown', 160)
        self.assertEqual(self.check('login_required', 220), 'confirming_offline')
        self.sender.assert_not_called()

    def test_smtp_failure_is_durable_and_redacted(self):
        self.check('client_absent', 100)
        self.sender.side_effect = RuntimeError('test-secret')
        with self.assertRaisesRegex(RuntimeError, 'failed or uncertain') as caught:
            self.check('client_absent', 160)
        self.assertNotIn('test-secret', str(caught.exception))
        self.assertEqual(self.check('client_absent', 220), 'cooldown')
        self.sender.assert_called_once()

    def test_only_expected_fresh_qr_file_can_be_attached(self):
        self.check('login_required', 100)
        with self.assertRaisesRegex(ValueError, 'unexpected QR'):
            self.check('login_required', 160, self.runtime / 'chat.png')
        self.sender.assert_not_called()

    def test_only_wechat_login_urls_are_accepted(self):
        self.assertTrue(valid_login_qr('https://weixin.qq.com/x/test-code'))
        for url in ['https://evil.com/x/code', 'https://weixin.qq.com/pay/code', 'https://weixin.qq.com.evil.com/x/code']:
            self.assertFalse(valid_login_qr(url))

    def test_encrypted_smtp_contains_qr_and_no_secret(self):
        qr = self.runtime / 'login-qr.png'
        qr.write_bytes(b'png')
        with patch('wechat_group_stats.login_watch.smtplib.SMTP_SSL') as smtp:
            client = smtp.return_value
            client.send_message.return_value = {}
            send_mail(mail_credentials(self.secret), '356929932@qq.com', 'login_required', qr)
            message = client.send_message.call_args.args[0]
            self.assertEqual(len(list(message.iter_attachments())), 1)
            self.assertNotIn('test-secret', message.as_string())
            self.assertEqual(message['To'], '356929932@qq.com')
            client.login.assert_called_once_with('bot@example.com', 'test-secret')

    def test_plaintext_smtp_is_rejected(self):
        self.secret.write_text(self.secret.read_text().replace('SMTP_SECURITY=SSL', 'SMTP_SECURITY=NONE'))
        with self.assertRaisesRegex(ValueError, 'SSL or STARTTLS'):
            mail_credentials(self.secret)


if __name__ == '__main__':
    unittest.main()
