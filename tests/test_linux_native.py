from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch
from zipfile import ZipFile

from wechat_group_stats.linux_config import load_settings, write_json
from wechat_group_stats.linux_pipeline import archive_outputs, parser, room_values, require_live_collector
from wechat_group_stats.linux_service import (
    build_units,
    collector_target_room_usernames,
    safe_login_urls,
)
from wechat_group_stats.notifications import notify_anomalies, resolve_recipient


class NativeConfigurationTests(unittest.TestCase):
    def test_batch_jobs_share_cpu_ceiling_and_leave_realtime_outside(self):
        for cores in (1, 2, 4):
            with self.subTest(cores=cores):
                units = build_units(
                    PurePosixPath('/opt/wechat-points'), 'wechatpoints', 1001,
                    load_settings(), cpu_count=cores,
                )
                self.assertIn(f'CPUQuota={85 * cores}%\n', units['wechat-points-batch.slice'])
                for job in ('activity', 'publish'):
                    self.assertIn('Slice=wechat-points-batch.slice\n', units[f'wechat-points-{job}.service'])
                    self.assertNotIn('CPUQuota=', units[f'wechat-points-{job}.service'])
                for job in ('realtime', 'bot', 'wechat'):
                    self.assertNotIn('Slice=wechat-points-batch.slice', units[f'wechat-points-{job}.service'])
        for invalid in (0, -1, True, 1.5):
            with self.assertRaisesRegex(ValueError, 'cpu_count'):
                build_units(PurePosixPath('/opt/wechat-points'), 'wechatpoints', 1001,
                            load_settings(), cpu_count=invalid)

    def test_login_approval_list_is_validated_and_old_config_stays_supported(self):
        from wechat_group_stats.linux_config import DEFAULT_CONFIG
        source = DEFAULT_CONFIG.read_text(encoding='utf-8')
        sender_line = 'approval_senders = ["356929932@qq.com", "song383772265@qq.com"]'
        settings = load_settings()
        self.assertEqual(settings['login_email']['recipient'], '356929932@qq.com')
        self.assertEqual(settings['login_email']['approval_senders'], [
            '356929932@qq.com', 'song383772265@qq.com',
        ])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.toml'
            path.write_text(source.replace(sender_line, ''), encoding='utf-8')
            self.assertNotIn('approval_senders', load_settings(path)['login_email'])
            for value in ('"anyone@example.com"', '["bad address"]', '[true]', '[1]', '[""]'):
                with self.subTest(value=value):
                    path.write_text(source.replace(sender_line, 'approval_senders = ' + value), encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, 'approval_senders'):
                        load_settings(path)

    def test_collector_includes_announcement_only_room_without_scoring_alias(self):
        targets = collector_target_room_usernames(
            ["49288330907@chatroom", "48872334474@chatroom"],
            [{
                "room_username": "43761658135@chatroom",
                "display_name": "炉石萌友小酒馆3群|双打",
            }],
        )
        self.assertEqual(targets, [
            "49288330907@chatroom",
            "48872334474@chatroom",
            "43761658135@chatroom",
        ])

    def test_realtime_replaces_points_schedule_and_activity_remains_enabled(self):
        settings = load_settings()
        self.assertFalse(settings['schedule']['enabled'])
        self.assertTrue(settings['schedule']['trust'])
        self.assertTrue(settings['schedule']['upload'])
        self.assertTrue(settings['activity']['enabled'])
        self.assertTrue(settings['activity']['trust'])
        self.assertTrue(settings['realtime']['enabled'])
        self.assertTrue(settings['realtime']['trust'])
        self.assertTrue(settings['realtime']['send_ack'])
        self.assertEqual(settings['realtime']['poll_seconds'], 1)
        self.assertEqual(settings['realtime']['settle_seconds'], 60)
        self.assertEqual(settings['notifications']['recipient_type'], 'chatroom')
        self.assertEqual(
            settings['notifications']['recipient_name'],
            '萌友小酒馆0群-内幕群丨关注值班表',
        )
        self.assertEqual(settings['notifications']['recipient_username'], '45374759787@chatroom')
        self.assertNotIn('recipient_wechat_id', settings['notifications'])

    def test_schedules_accept_legacy_minutes_and_preserve_seconds(self):
        settings = load_settings()
        settings['schedule']['time'] = '06:00'
        settings['activity']['time'] = '00:00:01'
        units = build_units(PurePosixPath('/opt/wechat-points'), 'wechatpoints', 1001, settings)
        self.assertIn('OnCalendar=*-*-* 06:00:00 Asia/Shanghai', units['wechat-points-publish.timer'])
        self.assertIn('OnCalendar=*-*-* 00:00:01 Asia/Shanghai', units['wechat-points-activity.timer'])
        for name in ('publish', 'activity'):
            self.assertIn('AccuracySec=1s', units[f'wechat-points-{name}.timer'])
            self.assertIn('RandomizedDelaySec=0', units[f'wechat-points-{name}.timer'])

    def test_native_units_are_private_and_nonroot(self):
        units = build_units(PurePosixPath('/opt/wechat-points'), 'wechatpoints', 1001, load_settings())
        bot = units['wechat-points-bot.service']
        self.assertIn('User=wechatpoints', bot)
        self.assertIn('WorkingDirectory=/opt/wechat-points\n', bot)
        self.assertIn('EnvironmentFile=/opt/wechat-points/.runtime/linux/service.env\n', bot)
        self.assertIn('AmbientCapabilities=CAP_SYS_PTRACE', bot)
        self.assertIn('BindPaths=/opt/wechat-points/data/wechat-ai:/config\n', bot)
        self.assertIn('ReadOnlyPaths=/home/wechatpoints/xwechat_files\n', bot)
        self.assertIn('Environment=WECHAT_REQUIRE_READONLY_DB_MOUNT=1\n', bot)
        self.assertIn('PYTHONPATH=/opt/wechat-points/src', bot)
        self.assertNotIn('docker', bot.lower())
        timer = units['wechat-points-publish.timer']
        self.assertIn('00:00:01 Asia/Shanghai', timer)
        self.assertIn('Persistent=true', timer)
        activity = units['wechat-points-activity.service']
        self.assertIn('wechat_group_stats.activity_stats', activity)
        self.assertIn('--trust', activity)
        self.assertIn('--send-to-group', activity)
        self.assertIn('00:00:01 Asia/Shanghai', units['wechat-points-activity.timer'])
        self.assertIn('Persistent=true', units['wechat-points-activity.timer'])
        watch = units['wechat-points-login-watch.service']
        self.assertIn('User=wechatpoints', watch)
        self.assertNotIn('Requires=wechat-points', watch)
        self.assertIn('wechat_group_stats.login_watch', watch)
        self.assertIn('OnUnitActiveSec=60s', units['wechat-points-login-watch.timer'])
        realtime = units['wechat-points-realtime.service']
        self.assertIn('User=wechatpoints', realtime)
        self.assertIn('wechat_group_stats.realtime serve', realtime)
        self.assertIn('Restart=always', realtime)
        self.assertIn(
            'Wants=network-online.target wechat-points-bot.service wechat-points-keyring.service',
            realtime,
        )
        self.assertNotIn('Requires=wechat-points-bot.service', realtime)
        publish = units['wechat-points-publish.service']
        self.assertIn(
            'Requisite=wechat-points-bot.service wechat-points-keyring.service',
            publish,
        )
        self.assertNotIn('Requires=wechat-points.target', publish)
        self.assertIn(
            'Requisite=wechat-points-bot.service',
            units['wechat-points-activity.service'],
        )
        self.assertIn('wechat-points-realtime.service', units['wechat-points.target'])
        with self.assertRaises(ValueError):
            build_units(Path('/opt/wechat-points'), 'root', 0, load_settings())
        with self.assertRaises(ValueError):
            build_units(PurePosixPath('/opt/has space'), 'wechatpoints', 1001, load_settings())

    def test_native_bot_readonly_mount_uses_configured_wechat_data_root(self):
        settings = load_settings()
        settings['runtime']['wechat_data_root'] = '/srv/wechat-live-data'
        units = build_units(
            PurePosixPath('/opt/wechat-points'),
            'wechatpoints',
            1001,
            settings,
            user_home=PurePosixPath('/custom/home'),
        )
        self.assertIn(
            'ReadOnlyPaths=/srv/wechat-live-data\n',
            units['wechat-points-bot.service'],
        )
        settings['runtime']['wechat_data_root'] = 'relative/data'
        with self.assertRaisesRegex(ValueError, 'absolute path'):
            build_units(
                PurePosixPath('/opt/wechat-points'),
                'wechatpoints',
                1001,
                settings,
            )

    def test_managed_keyring_unlock_runs_only_after_keyring_start(self):
        units = build_units(PurePosixPath('/opt/wechat-points'), 'wechatpoints', 1001, load_settings())
        command = ('ExecStartPost="/opt/wechat-points/.venv/bin/python" '
                   '-m wechat_group_stats.linux_keyring --auto-unlock\n')
        keyring = units['wechat-points-keyring.service']
        self.assertIn(command, keyring)
        self.assertEqual(keyring.count('ExecStartPost='), 1)
        self.assertIn('UMask=0077', keyring)
        for name, unit in units.items():
            if name != 'wechat-points-keyring.service':
                with self.subTest(unit=name):
                    self.assertNotIn('--auto-unlock', unit)
        # The secret stays in its private runtime file, not a service argument.
        self.assertNotIn('keyring-unlock.secret', keyring)

    def test_login_only_passes_known_one_time_link(self):
        url = 'https://mcp-center.wps.cn/kdocs-auth/auth-guide?auth_code=abc-123'
        output = f'login {url}\naccess_token=secret\nhttps://evil.example/?token=secret'
        self.assertEqual(safe_login_urls(output), [url])

    def test_parameter_compatibility(self):
        args = parser().parse_args(['publish', '-Trust', '-LocalOnly', '-Room', '2', '4', '-Date', '2026-09-01'])
        self.assertTrue(args.trust)
        self.assertTrue(args.local_only)
        self.assertEqual(room_values(args.room), ['2', '4'])
        self.assertIsNone(parser().parse_args(['publish']).trust)
        self.assertFalse(parser().parse_args(['publish', '--strict']).trust)
        self.assertEqual(room_values(['2,4']), ['2', '4'])

    def test_archiving_preserves_originals_and_repeated_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            output = base / 'points.xlsx'
            output.write_bytes(b'original')
            state = output.with_suffix('.state.json')
            write_json(state, {'test': 1})
            for _ in range(2):
                archive_outputs(base, '2026-09-01', [output])
            with ZipFile(base / 'history/2026-09-01.zip') as archive:
                self.assertEqual(len(archive.namelist()), 4)
                self.assertEqual(len(set(archive.namelist())), 4)
            self.assertEqual(output.read_bytes(), b'original')


class NoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = copy.deepcopy(load_settings()['notifications'])
        self.settings.update(recipient_type='contact', recipient_wechat_id='Ruanyoumeng5723',
                             recipient_name='萌友小酒馆官方', recipient_username='')
        self.anomalies = [{'type': '队长未识别', 'location': '2群-车01', 'detail': '待核查'}]
        self.contact = {'username': 'wxid_test', 'alias': 'Ruanyoumeng5723',
                        'display_name': '萌友小酒馆官方', 'is_chatroom': False}
        self.calls = []

    async def call(self, name, args):
        self.calls.append((name, args))
        if name == 'search_contacts':
            return {'status': 'ok', 'contacts': [self.contact]}
        if args['dry_run']:
            return {'status': 'dry_run', 'resolved': {'username': 'wxid_test', 'is_chatroom': False}}
        return {'status': 'executed', 'completed': True, 'result': {'ok': True}}

    async def test_local_mode_never_accesses_wechat(self):
        result = await notify_anomalies('2026-09-01', self.anomalies, self.settings,
                                         Path('/unused'), call=self.call)
        self.assertEqual(result, 'preview')
        self.assertEqual(self.calls, [])

    async def test_scheduler_rejects_offline_database_and_missing_plugin(self):
        status = {'bot': {'running': True}, 'database': {'available': False},
                  'plugins': [{'class': 'GroupStatsCollectorPlugin'}]}
        async def call(name, args):
            return status
        with self.assertRaises(RuntimeError):
            await require_live_collector(call)
        status['database']['available'] = True
        from unittest.mock import AsyncMock, patch
        with patch('wechat_group_stats.collector_health.verify_collector_mirror', new_callable=AsyncMock) as verify:
            await require_live_collector(call, room_usernames=['test@chatroom'])
            verify.assert_awaited_once()
        status['plugins'] = []
        with self.assertRaises(RuntimeError):
            await require_live_collector(call)

    async def test_lightweight_collector_check_skips_duplicate_source_scan(self):
        """The upload-boundary check keeps freshness validation without a second UI scan."""
        status = {
            'bot': {'running': True},
            'database': {'available': True},
            'plugins': [{'class': 'GroupStatsCollectorPlugin'}],
        }

        async def call(_name, _args):
            return status

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'collector.db'
            import sqlite3
            sqlite3.connect(database).close()
            from unittest.mock import AsyncMock, patch
            with (
                patch('wechat_group_stats.collector_health.verify_collector_mirror', new_callable=AsyncMock) as mirror,
                patch('wechat_group_stats.collector_health.assert_fresh_workers') as freshness,
            ):
                await require_live_collector(
                    call,
                    room_usernames=['test@chatroom'],
                    database_path=database,
                    verify_mirror=False,
                )
            mirror.assert_not_awaited()
            freshness.assert_called_once()

    async def test_exact_id_and_display_ambiguity(self):
        self.contact['alias'] = 'someone_else'
        with self.assertRaises(RuntimeError):
            await resolve_recipient(self.settings, self.call)
        self.contact['alias'] = 'Ruanyoumeng5723'
        async def ambiguous(name, args):
            if args['query'] == 'Ruanyoumeng5723':
                return await self.call(name, args)
            return {'status': 'ok', 'contacts': [self.contact, {**self.contact, 'username': 'wrong'}]}
        with self.assertRaises(RuntimeError):
            await resolve_recipient(self.settings, ambiguous)

    async def test_only_one_actual_send_for_identical_anomalies(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            first = await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                           execute=True, call=self.call)
            second = await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                            execute=True, call=self.call)
            self.assertEqual(first, 'sent')
            self.assertEqual(second, 'already-attempted:sent')
            self.assertEqual(sum(name == 'send_text_msg' and not args['dry_run'] for name, args in self.calls), 1)

    async def test_timeout_is_durable_and_not_retried(self):
        async def timeout(name, args):
            if name == 'send_text_msg' and not args['dry_run']:
                raise TimeoutError('simulated')
            return await self.call(name, args)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            with self.assertRaises(TimeoutError):
                await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                         execute=True, call=timeout)
            result = await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                            execute=True, call=self.call)
            self.assertEqual(result, 'already-attempted:uncertain')

    async def test_dry_run_target_mismatch_never_sends(self):
        async def wrong_target(name, args):
            if name == 'send_text_msg':
                return {'status': 'dry_run', 'resolved': {'username': 'wrong'}}
            return await self.call(name, args)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            with self.assertRaises(RuntimeError):
                await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                         execute=True, call=wrong_target)
            self.assertFalse(state.exists())
