from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from wechat_group_stats.linux_keyring import _dbus, _unlock_request, keyring_unlocked, unlock_login_keyring


class KeyringTests(unittest.TestCase):
    def test_canonical_alias_and_strict_boolean(self):
        alias = "(objectpath '/org/freedesktop/secrets/collection/login',)"
        for value, expected in [("(<false>,)", True), ("(<true>,)", False), ("failed: false", False)]:
            with patch('wechat_group_stats.linux_keyring._dbus', side_effect=[alias, value]) as call:
                self.assertEqual(keyring_unlocked({}), expected)
                self.assertEqual(call.call_args.args[1], '/org/freedesktop/secrets/collection/login')
        with patch('wechat_group_stats.linux_keyring._dbus', return_value="(objectpath '/',)"):
            self.assertFalse(keyring_unlocked({}))
        with patch('wechat_group_stats.linux_keyring._dbus', side_effect=RuntimeError('offline')):
            self.assertFalse(keyring_unlocked({}))

    def test_dbus_error_suppresses_raw_output(self):
        with patch('wechat_group_stats.linux_keyring.subprocess.run', return_value=Mock(
                returncode=1, stdout='secret', stderr='secret')):
            with self.assertRaisesRegex(RuntimeError, '^Secret Service unavailable;') as error:
                _dbus({}, '/', 'test')
            self.assertNotIn('secret', str(error.exception))

    def test_dbus_never_auto_activates_another_daemon(self):
        with patch('wechat_group_stats.linux_keyring.subprocess.run', side_effect=[
                Mock(returncode=0, stdout="(':1.234',)"), Mock(returncode=0, stdout='(<false>,)')]) as run:
            self.assertEqual(_dbus({}, '/collection/login', 'Get', 'Locked'), '(<false>,)')
            self.assertIn('org.freedesktop.DBus.GetNameOwner', run.call_args_list[0].args[0])
            command = run.call_args_list[1].args[0]
            self.assertEqual(command[command.index('--dest') + 1], ':1.234')

    def test_protocol_utf8_password_and_partial_reply(self):
        connection = Mock()
        connection.recv.side_effect = [b'\x00', b'\x00\x00\x08', b'\x00\x00', b'\x00\x00']
        sent = []
        connection.sendall.side_effect = lambda value: sent.append(bytes(value))
        _unlock_request(connection, '测试password')
        encoded = '测试password'.encode()
        self.assertEqual(sent, [b'\x00', struct.pack('!III', 12 + len(encoded), 1, len(encoded)) + encoded])

    def test_denied_and_bad_reply_fail_closed(self):
        for reply, message in [([struct.pack('!I', 8), struct.pack('!I', 1)], 'rejected the password'),
                               ([struct.pack('!I', 8), struct.pack('!I', 2)], 'could not unlock'),
                               ([struct.pack('!I', 8192)], 'Invalid keyring'),
                               ([b''], 'closed before replying')]:
            connection = Mock()
            connection.recv.side_effect = reply
            with self.assertRaisesRegex(RuntimeError, message):
                _unlock_request(connection, 'dummy-password')
        for password in ['', 'x\x00y', 'x' * 8193]:
            connection = Mock()
            with self.assertRaises(ValueError):
                _unlock_request(connection, password)
            connection.sendall.assert_not_called()

    def test_no_password_sent_to_wrong_process(self):
        import stat
        directory = Mock(st_mode=stat.S_IFDIR | 0o700, st_uid=1000)
        endpoint = Mock(st_mode=stat.S_IFSOCK | 0o700, st_uid=1000)
        connection = Mock()
        connection.getsockopt.return_value = struct.pack('3i', 222, 1000, 1000)
        with patch('wechat_group_stats.linux_keyring.os.getuid', return_value=1000, create=True), \
                patch.object(Path, 'lstat', side_effect=[directory, endpoint]), \
                patch('wechat_group_stats.linux_keyring._dbus', return_value='(uint32 111,)'), \
                patch('wechat_group_stats.linux_keyring.socket.SO_PEERCRED', 17, create=True), \
                patch('wechat_group_stats.linux_keyring.socket.AF_UNIX', 1, create=True), \
                patch('wechat_group_stats.linux_keyring.socket.socket') as socket_factory:
            socket_factory.return_value.__enter__.return_value = connection
            with self.assertRaisesRegex(RuntimeError, 'Conflicting keyring daemons'):
                unlock_login_keyring({'GNOME_KEYRING_CONTROL': '/test'}, 'dummy-password')
            connection.sendall.assert_not_called()


@unittest.skipUnless(sys.platform == 'linux' and os.environ.get('WECHAT_TEST_KEYRING') == '1',
                     'opt-in isolated Linux keyring integration')
class RealKeyringTests(unittest.TestCase):
    def test_first_create_wrong_password_and_reunlock_same_daemon(self):
        if not all(shutil.which(tool) for tool in ('dbus-run-session', 'gnome-keyring-daemon', 'gdbus')):
            self.skipTest('native keyring tools required')
        if not os.environ.get('WECHAT_TEST_KEYRING_CHILD'):
            # A separate bus and home prevent touching real credentials or services.
            with tempfile.TemporaryDirectory(prefix='wechat-keyring-test-') as directory:
                env = {**os.environ, 'HOME': directory, 'XDG_DATA_HOME': directory + '/data',
                       'XDG_CONFIG_HOME': directory + '/config', 'XDG_RUNTIME_DIR': directory,
                       'GNOME_KEYRING_CONTROL': directory + '/control', 'WECHAT_TEST_KEYRING_CHILD': '1'}
                env.pop('DBUS_SESSION_BUS_ADDRESS', None)
                result = subprocess.run(['dbus-run-session', '--', sys.executable, __file__,
                                         'RealKeyringTests'], env=env, capture_output=True, text=True, timeout=45)
                # The child suppresses daemon/D-Bus output; stderr is our unittest report.
                self.assertEqual(result.returncode, 0, result.stderr)
            return
        env = os.environ.copy()
        control = Path(env['GNOME_KEYRING_CONTROL'])
        control.mkdir(mode=0o700)
        def start_daemon():
            process = subprocess.Popen(['gnome-keyring-daemon', '--foreground', '--components=secrets',
                                        '--control-directory=' + str(control)], env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if (control / 'control').exists():
                    try:
                        _dbus(env, '/org/freedesktop/secrets', 'org.freedesktop.Secret.Service.ReadAlias', 'login')
                        break
                    except RuntimeError:
                        pass
                time.sleep(0.1)
            return process

        daemon = start_daemon()
        try:
            self.assertFalse(keyring_unlocked(env))
            unlock_login_keyring(env, 'isolated-测试-password')
            self.assertTrue((Path(env['XDG_DATA_HOME']) / 'keyrings/login.keyring').is_file())
            if not keyring_unlocked(env):
                # GNOME 3.28 does not export collections first created via control
                # after D-Bus startup. This is the documented one-time service restart.
                daemon.terminate()
                daemon.wait(timeout=5)
                daemon = start_daemon()
                self.assertFalse(keyring_unlocked(env))
                unlock_login_keyring(env, 'isolated-测试-password')
            self.assertTrue(keyring_unlocked(env))
            _dbus(env, '/org/freedesktop/secrets', 'org.freedesktop.Secret.Service.Lock',
                  "['/org/freedesktop/secrets/collection/login']")
            self.assertFalse(keyring_unlocked(env))
            with self.assertRaisesRegex(RuntimeError, 'rejected the password'):
                unlock_login_keyring(env, 'wrong-dummy-password')
            self.assertFalse(keyring_unlocked(env))
            unlock_login_keyring(env, 'isolated-测试-password')
            self.assertTrue(keyring_unlocked(env))
            self.assertIsNone(daemon.poll())
            # Peer PID is validated on every unlock; a second instance cannot pass.
        finally:
            daemon.terminate()
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait()


if __name__ == '__main__':
    unittest.main()
