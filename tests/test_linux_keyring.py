from __future__ import annotations

import os
import errno
import io
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wechat_group_stats import linux_keyring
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


class ManagedKeyringTests(unittest.TestCase):
    secret = 'managed-test-key_' * 4

    @contextmanager
    def managed_file(self, value=None, *, mode=stat.S_IFREG | 0o600, uid=1000,
                     size=None, open_error=None):
        # Model a Linux descriptor on Windows without touching real credentials.
        path = Path('/private-test/keyring-unlock.secret')
        value = self.secret.encode('ascii') + b'\n' if value is None else value
        metadata = SimpleNamespace(st_mode=mode, st_uid=uid,
                                   st_size=len(value) if size is None else size)
        with (
            patch.object(linux_keyring.os, 'name', 'posix'),
            patch.object(linux_keyring.os, 'getuid', return_value=1000, create=True),
            patch.object(linux_keyring.os, 'O_NOFOLLOW', 0x20000, create=True),
            patch.object(linux_keyring.os, 'open', return_value=27,
                         side_effect=open_error) as opened,
            patch.object(linux_keyring.os, 'fstat', return_value=metadata) as inspected,
            patch.object(linux_keyring.os, 'read', return_value=value) as read,
            patch.object(linux_keyring.os, 'close') as closed,
        ):
            yield path, opened, inspected, read, closed

    def test_managed_secret_missing_is_normal_and_never_read(self):
        with self.managed_file(open_error=FileNotFoundError()) as (path, opened, inspected, read, closed):
            self.assertIsNone(linux_keyring.load_managed_unlock_secret(path))
            opened.assert_called_once_with(path, os.O_RDONLY | os.O_NOFOLLOW)
            inspected.assert_not_called()
            read.assert_not_called()
            closed.assert_not_called()

    def test_managed_secret_requires_posix_without_opening_file(self):
        path = Path('/private-test/keyring-unlock.secret')
        with patch.object(linux_keyring.os, 'name', 'nt'), patch.object(linux_keyring.os, 'open') as opened:
            with self.assertRaisesRegex(RuntimeError, 'native Linux'):
                linux_keyring.load_managed_unlock_secret(path)
            opened.assert_not_called()

    def test_managed_secret_checks_open_descriptor_and_does_not_follow_symlinks(self):
        with self.managed_file() as (path, opened, inspected, read, closed):
            # A pathname stat would leave a race before opening the file.
            with patch.object(Path, 'lstat', side_effect=AssertionError('use descriptor metadata')):
                self.assertEqual(linux_keyring.load_managed_unlock_secret(path), self.secret)
            opened.assert_called_once_with(path, os.O_RDONLY | os.O_NOFOLLOW)
            inspected.assert_called_once_with(27)
            read.assert_called_once_with(27, 257)
            closed.assert_called_once_with(27)
        with self.managed_file(open_error=OSError(errno.ELOOP, self.secret)) as (path, opened, inspected, read, closed):
            with self.assertRaises(RuntimeError) as error:
                linux_keyring.load_managed_unlock_secret(path)
            self.assertNotIn(self.secret, str(error.exception))
            self.assertNotIn(str(path), str(error.exception))
            opened.assert_called_once_with(path, os.O_RDONLY | os.O_NOFOLLOW)
            inspected.assert_not_called()
            read.assert_not_called()
            closed.assert_not_called()

    def test_unsafe_managed_secret_metadata_is_rejected_before_reading(self):
        cases = [
            {'mode': stat.S_IFREG | 0o644},
            {'mode': stat.S_IFREG | 0o640},
            {'mode': stat.S_IFREG | 0o400},
            {'mode': stat.S_IFREG | 0o1600},
            {'uid': 1001},
            {'mode': stat.S_IFDIR | 0o600},
            {'mode': stat.S_IFLNK | 0o600},
            {'size': 257},
        ]
        for case in cases:
            with self.subTest(**case), self.managed_file(**case) as (path, opened, inspected, read, closed):
                with self.assertRaises(RuntimeError) as error:
                    linux_keyring.load_managed_unlock_secret(path)
                self.assertNotIn(self.secret, str(error.exception))
                inspected.assert_called_once_with(27)
                read.assert_not_called()
                closed.assert_called_once_with(27)

    def test_managed_secret_accepts_only_bounded_urlsafe_key_with_optional_newline(self):
        for value in (b'A' * 48, b'A' * 128 + b'\n', b'aB0_-' * 10 + b'\n'):
            with self.subTest(value_length=len(value)), self.managed_file(value) as (path, _, _, _, closed):
                self.assertEqual(linux_keyring.load_managed_unlock_secret(path), value.decode('ascii').rstrip('\n'))
                closed.assert_called_once_with(27)
        for value in (b'', b'A' * 47, b'A' * 129, b'A' * 48 + b'\r\n',
                      b'A' * 48 + b'\n\n', b'A' * 48 + b'=', b'A' * 48 + b' ',
                      b'A' * 48 + b'\x00', b'A' * 48 + '测'.encode('utf-8')):
            with self.subTest(value_length=len(value)), self.managed_file(value) as (path, _, _, _, closed):
                with self.assertRaisesRegex(RuntimeError, 'Invalid managed'):
                    linux_keyring.load_managed_unlock_secret(path)
                closed.assert_called_once_with(27)
        # Growth after fstat is still caught by content validation.
        with self.managed_file(b'A' * 129, size=64) as (path, _, _, _, closed):
            with self.assertRaises(RuntimeError):
                linux_keyring.load_managed_unlock_secret(path)
            closed.assert_called_once_with(27)

    def test_missing_managed_key_does_not_wait_unlock_or_start_a_daemon(self):
        path = Path('/private-test/keyring-unlock.secret')
        with (
            patch.object(linux_keyring, 'load_managed_unlock_secret', return_value=None),
            patch.object(linux_keyring, '_dbus') as dbus,
            patch.object(linux_keyring, 'unlock_login_keyring') as unlock,
            patch.object(linux_keyring.subprocess, 'run') as run,
            patch.object(linux_keyring.subprocess, 'Popen') as popen,
        ):
            self.assertFalse(linux_keyring.auto_unlock_login_keyring({}, path))
            dbus.assert_not_called()
            unlock.assert_not_called()
            run.assert_not_called()
            popen.assert_not_called()

    def test_managed_unlock_waits_for_existing_bus_owner_and_control_socket(self):
        env = {'GNOME_KEYRING_CONTROL': '/private-test/keyring'}
        path = Path('/private-test/keyring-unlock.secret')
        output = io.StringIO()
        with (
            patch.object(linux_keyring, 'load_managed_unlock_secret', return_value=self.secret),
            patch.object(linux_keyring, '_dbus', side_effect=[RuntimeError('not ready'), "(':1.22',)", "(':1.22',)"]) as dbus,
            patch.object(Path, 'exists', side_effect=[False, True]),
            patch.object(linux_keyring.time, 'monotonic', return_value=0),
            patch.object(linux_keyring.time, 'sleep') as sleep,
            patch.object(linux_keyring, 'unlock_login_keyring') as unlock,
            patch.object(linux_keyring, 'keyring_unlocked', return_value=True),
            patch.object(linux_keyring.subprocess, 'run') as run,
            patch.object(linux_keyring.subprocess, 'Popen') as popen,
            redirect_stdout(output), redirect_stderr(output),
        ):
            self.assertTrue(linux_keyring.auto_unlock_login_keyring(env, path))
            self.assertEqual(dbus.call_count, 3)
            for call in dbus.call_args_list:
                self.assertEqual(call.args[2], 'org.freedesktop.DBus.GetNameOwner')
                self.assertEqual(call.kwargs['destination'], 'org.freedesktop.DBus')
            self.assertEqual(sleep.call_count, 2)
            unlock.assert_called_once_with(env, self.secret)
            run.assert_not_called()
            popen.assert_not_called()
        self.assertEqual(output.getvalue(), '')

    def test_managed_unlock_timeout_never_sends_password(self):
        env = {'GNOME_KEYRING_CONTROL': '/private-test/keyring'}
        path = Path('/private-test/keyring-unlock.secret')
        with (
            patch.object(linux_keyring, 'load_managed_unlock_secret', return_value=self.secret),
            patch.object(linux_keyring, '_dbus', side_effect=RuntimeError('not ready')),
            patch.object(linux_keyring.time, 'monotonic', side_effect=[0, 11]),
            patch.object(linux_keyring.time, 'sleep') as sleep,
            patch.object(linux_keyring, 'unlock_login_keyring') as unlock,
        ):
            with self.assertRaisesRegex(RuntimeError, 'not ready') as error:
                linux_keyring.auto_unlock_login_keyring(env, path)
            self.assertNotIn(self.secret, str(error.exception))
            unlock.assert_not_called()
            sleep.assert_not_called()

    def test_managed_unlock_requires_collection_to_be_unlocked(self):
        env = {'GNOME_KEYRING_CONTROL': '/private-test/keyring'}
        path = Path('/private-test/keyring-unlock.secret')
        with (
            patch.object(linux_keyring, 'load_managed_unlock_secret', return_value=self.secret),
            patch.object(linux_keyring, '_dbus', return_value="(':1.22',)"),
            patch.object(Path, 'exists', return_value=True),
            patch.object(linux_keyring, 'unlock_login_keyring'),
            patch.object(linux_keyring, 'keyring_unlocked', return_value=False),
        ):
            with self.assertRaisesRegex(RuntimeError, 'did not expose'):
                linux_keyring.auto_unlock_login_keyring(env, path)

    def test_managed_unlock_cli_uses_service_session_and_private_path(self):
        from wechat_group_stats.linux_config import ROOT
        env = {'GNOME_KEYRING_CONTROL': '/private-test/keyring'}
        for result, status in ((False, 'not configured'), (True, 'unlocked')):
            output = io.StringIO()
            with (
                self.subTest(result=result),
                patch.object(sys, 'argv', ['linux_keyring', '--auto-unlock']),
                patch('wechat_group_stats.linux_config.load_runtime_environment') as load_env,
                patch('wechat_group_stats.linux_service.session_environment', return_value=env),
                patch.object(linux_keyring, 'auto_unlock_login_keyring', return_value=result) as unlock,
                redirect_stdout(output), redirect_stderr(output),
            ):
                linux_keyring.main()
                load_env.assert_called_once()
                unlock.assert_called_once_with(env, ROOT / '.runtime/linux/keyring-unlock.secret')
            self.assertEqual(output.getvalue(), 'Managed keyring unlock: ' + status + '\n')

    def test_managed_unlock_cli_never_logs_secret_or_raw_error(self):
        output = io.StringIO()
        with (
            patch.object(sys, 'argv', ['linux_keyring', '--auto-unlock']),
            patch('wechat_group_stats.linux_config.load_runtime_environment'),
            patch('wechat_group_stats.linux_service.session_environment', return_value={}),
            patch.object(linux_keyring, 'auto_unlock_login_keyring',
                         side_effect=RuntimeError('raw-output ' + self.secret)),
            redirect_stdout(output), redirect_stderr(output),
        ):
            with self.assertRaises(SystemExit) as error:
                linux_keyring.main()
        self.assertEqual(error.exception.code, 1)
        self.assertNotIn(self.secret, output.getvalue())
        self.assertNotIn('raw-output', output.getvalue())
        self.assertIn('Managed keyring unlock failed (RuntimeError)', output.getvalue())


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
