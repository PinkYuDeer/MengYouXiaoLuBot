from __future__ import annotations

import copy
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from wechat_group_stats.linux_config import load_settings
from wechat_group_stats.login_watch import (
    _is_login_approval,
    check_once,
    clear_other_wechat_windows,
    mail_credentials,
    send_mail,
    valid_login_qr,
)


class LoginWatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.runtime = self.root / ".runtime/linux"
        self.runtime.mkdir(parents=True)
        self.secret = self.runtime / "login-mail.env"
        self.secret.write_text(
            "SMTP_HOST=smtp.example.com\nSMTP_PORT=465\nSMTP_SECURITY=SSL\n"
            "SMTP_USERNAME=bot@example.com\nSMTP_PASSWORD=test-secret\n"
            "SMTP_FROM=bot@example.com\nIMAP_HOST=imap.example.com\n"
            "IMAP_PORT=993\nIMAP_SECURITY=SSL\n",
            encoding="utf-8",
        )
        self.secret.chmod(0o600)
        self.settings = copy.deepcopy(load_settings())
        self.settings["login_email"]["enabled"] = True
        self.sender = Mock()
        self.uid_watermark = Mock(return_value=50)
        self.approval_reader = Mock(return_value=None)
        self.window_cleaner = Mock(return_value=0)

    def check(self, status, now, qr=None):
        probe = Mock(return_value={"status": status, **({"qr": str(qr)} if qr else {})})
        return check_once(
            self.root,
            self.settings,
            now=now,
            probe=probe,
            sender=self.sender,
            uid_watermark=self.uid_watermark,
            approval_reader=self.approval_reader,
            window_cleaner=self.window_cleaner,
        )

    def test_online_and_disabled_do_not_access_mail(self):
        self.assertEqual(self.check("online", 100), "online")
        self.settings["login_email"]["enabled"] = False
        self.secret.unlink()
        self.assertEqual(self.check("login_required", 200), "disabled")
        self.sender.assert_not_called()
        self.approval_reader.assert_not_called()

    def test_offline_alert_waits_for_explicit_approval_before_qr(self):
        qr = self.runtime / "login-qr.png"
        qr.write_bytes(b"png")
        self.assertEqual(self.check("login_required", 100, qr), "confirming_offline")
        self.assertEqual(self.check("login_required", 160, qr), "alert_sent")
        self.assertEqual(self.check("login_required", 220, qr), "awaiting_approval")
        self.sender.assert_called_once()
        self.assertEqual(self.sender.call_args.args[2:], ("offline_alert", None))
        self.window_cleaner.assert_not_called()

        self.approval_reader.return_value = 51
        self.assertEqual(self.check("login_required", 280, qr), "qr_sent")
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.sender.call_args.args[2:], ("login_qr", qr))
        self.window_cleaner.assert_called_once_with(self.root)
        self.approval_reader.assert_called_with(ANY, "356929932@qq.com", 50)

    def test_unknown_requires_new_consecutive_offline_checks(self):
        self.check("login_required", 100)
        self.check("unknown", 160)
        self.assertEqual(self.check("login_required", 220), "confirming_offline")
        self.sender.assert_not_called()

    def test_alert_failure_is_durable_and_redacted(self):
        self.check("client_absent", 100)
        self.sender.side_effect = RuntimeError("test-secret")
        with self.assertRaisesRegex(RuntimeError, "failed or uncertain") as caught:
            self.check("client_absent", 160)
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertEqual(self.check("client_absent", 220), "cooldown")
        self.sender.assert_called_once()

    def test_only_expected_fresh_qr_file_can_be_attached_after_approval(self):
        self.check("login_required", 100)
        self.check("login_required", 160)
        self.approval_reader.return_value = 51
        with self.assertRaisesRegex(ValueError, "unexpected QR"):
            self.check("login_required", 220, self.runtime / "chat.png")
        self.assertEqual(self.sender.call_count, 1)

    def test_only_wechat_login_urls_are_accepted(self):
        self.assertTrue(valid_login_qr("https://weixin.qq.com/x/test-code"))
        for url in [
            "https://evil.com/x/code",
            "https://weixin.qq.com/pay/code",
            "https://weixin.qq.com.evil.com/x/code",
        ]:
            self.assertFalse(valid_login_qr(url))

    def test_encrypted_smtp_contains_qr_and_no_secret(self):
        qr = self.runtime / "login-qr.png"
        qr.write_bytes(b"png")
        with patch("wechat_group_stats.login_watch.smtplib.SMTP_SSL") as smtp:
            client = smtp.return_value
            client.send_message.return_value = {}
            send_mail(
                mail_credentials(self.secret),
                "356929932@qq.com",
                "login_qr",
                qr,
            )
            message = client.send_message.call_args.args[0]
            self.assertEqual(len(list(message.iter_attachments())), 1)
            self.assertNotIn("test-secret", message.as_string())
            self.assertEqual(message["To"], "356929932@qq.com")
            client.login.assert_called_once_with("bot@example.com", "test-secret")

    def test_offline_alert_has_no_qr_and_requests_exact_reply(self):
        with patch("wechat_group_stats.login_watch.smtplib.SMTP_SSL") as smtp:
            client = smtp.return_value
            client.send_message.return_value = {}
            send_mail(
                mail_credentials(self.secret),
                "356929932@qq.com",
                "offline_alert",
                None,
            )
            message = client.send_message.call_args.args[0]
            self.assertEqual(list(message.iter_attachments()), [])
            self.assertIn("可以登录", message.get_content())

    def test_approval_requires_allowed_sender_and_exact_subject_or_first_line(self):
        message = EmailMessage()
        message["From"] = "值班 <356929932@qq.com>"
        message["Subject"] = "Re: 微信积分机器人已掉线"
        message.set_content("可以登录\n\n现在扫码。")
        self.assertTrue(_is_login_approval(message, "356929932@qq.com"))
        message.replace_header("From", "attacker@example.com")
        self.assertFalse(_is_login_approval(message, "356929932@qq.com"))
        message.replace_header("From", "356929932@qq.com")
        message.set_content("好的\n\n> 可以登录")
        self.assertFalse(_is_login_approval(message, "356929932@qq.com"))
        message.replace_header("Subject", "可以登录")
        self.assertTrue(_is_login_approval(message, "356929932@qq.com"))

    def test_window_cleanup_only_closes_non_login_wechat_windows(self):
        listing = (
            "0x01 0 0 0 280 380 wechat.WeChat host 登录\n"
            "0x02 0 10 10 900 700 wechat.WeChat host 微信\n"
            "0x03 0 20 20 400 300 other.App host 其他\n"
        )
        with patch(
            "wechat_group_stats.linux_service.session_environment",
            return_value={"DISPLAY": ":1"},
        ), patch(
            "wechat_group_stats.login_watch.subprocess.check_output",
            return_value=listing,
        ), patch("wechat_group_stats.login_watch.subprocess.run") as run:
            self.assertEqual(clear_other_wechat_windows(self.root), 1)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0], ["wmctrl", "-ic", "0x02"])
        self.assertEqual(commands[1], ["wmctrl", "-ia", "0x01"])

    def test_plaintext_mail_transports_are_rejected(self):
        self.secret.write_text(
            self.secret.read_text().replace("SMTP_SECURITY=SSL", "SMTP_SECURITY=NONE"),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "SSL or STARTTLS"):
            mail_credentials(self.secret)


if __name__ == "__main__":
    unittest.main()
