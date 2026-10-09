import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from wechat_group_stats.linux_config import load_settings
from wechat_group_stats.notifications import (
    build_notice_archive, notice_text, notify_anomalies, registration_summary,
)


class NoticeArchiveTests(unittest.TestCase):
    def test_counts_only_unregistered_seats_and_separates_x(self):
        summary = registration_summary({
            'car_table': [{'pending_ids': ['甲']}, {'pending_ids': ['甲', '乙']}, {'pending_ids': []}],
            'valid_messages': [{'participants': [{'is_unknown_placeholder': True},
                                                 {'is_unknown_placeholder': True}]}],
            'pending_messages': [{'participants': [{'is_unknown_placeholder': False}]}],
        })
        self.assertEqual(summary, {'cars': 3, 'pending_cars': 2, 'pending_seats': 3, 'void_x_seats': 2})
        text = notice_text('2026-09-01', [{'type': '待确认车', 'location': '2群', 'detail': '甲'}], 8,
                           registration={'rooms': [summary], 'complete': True}, attachment='附件.zip')
        self.assertIn('共 3 车，其中 2 车有 3 人次未登记', text)
        self.assertIn('2 个 X 作废席位', text)
        self.assertIn('附件.zip', text)
        self.assertNotIn('outputs/online', text)

    def test_incomplete_analysis_does_not_claim_zero_for_all_rooms(self):
        text = notice_text('2026-09-01', [], 8, registration={'rooms': [], 'complete': False})
        self.assertIn('未完成部分人数未知', text)
        self.assertNotIn('当日共', text)

    def test_explicit_manifest_never_includes_stale_or_secret_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for name in ['points.xlsx', '异常清单.json', '旧表.xlsx', '.env', 'database.db']:
                (base / name).write_bytes(b'test')
            (base / 'history').mkdir()
            (base / 'history/old.zip').write_bytes(b'old')
            files = [base / 'points.xlsx', base / '异常清单.json']
            target = build_notice_archive([*files, files[0]], base / '附件.zip', base)
            with ZipFile(target) as archive:
                self.assertEqual(archive.namelist(), ['points.xlsx', '异常清单.json'])
                self.assertIsNone(archive.testzip())

    def test_missing_unsafe_or_conflicting_file_fails_before_replacing_zip(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            out = base / 'outputs'
            out.mkdir()
            (base / 'outside.xlsx').write_bytes(b'private')
            (out / '.env').write_bytes(b'secret')
            (out / 'a.xlsx').write_bytes(b'a')
            (out / 'other').mkdir()
            (out / 'other/a.xlsx').write_bytes(b'b')
            target = out / '附件.zip'
            target.write_bytes(b'previous')
            for files in [[], [out / 'missing.xlsx'], [base / 'outside.xlsx'], [out / '.env'],
                          [out / 'a.xlsx', out / 'other/a.xlsx']]:
                with self.subTest(files=files), self.assertRaises((ValueError, FileNotFoundError)):
                    build_notice_archive(files, target, out)
                self.assertEqual(target.read_bytes(), b'previous')


class NoticeAttachmentSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = copy.deepcopy(load_settings()['notifications'])
        self.username = self.settings['recipient_username']
        self.anomalies = [{'type': '队长为空', 'location': '2群 / 车01', 'detail': '待核查'}]
        self.calls = []

    async def call(self, name, args):
        self.calls.append((name, args))
        if name == 'search_contacts':
            return {'status': 'ok', 'contacts': [{'username': self.username, 'is_chatroom': True,
                                                'display_name': self.settings['recipient_name']}]}
        if args['dry_run']:
            return {'status': 'dry_run', 'resolved': {'username': self.username, 'is_chatroom': True}}
        return {'status': 'executed', 'completed': True, 'result': {'ok': True}}

    def attachment(self, directory):
        attachment = Path(directory) / '附件.zip'
        with ZipFile(attachment, 'w') as archive:
            archive.writestr('测试.txt', 'test')
        return attachment

    async def test_text_and_file_send_once_after_both_preflights(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'attempts.json'
            attachment = self.attachment(directory)
            for expected in ['sent', 'already-attempted:sent']:
                self.assertEqual(await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                    attachment=attachment, execute=True, call=self.call), expected)
            actions = [(name, args['dry_run']) for name, args in self.calls if name.startswith('send_')]
            self.assertEqual(actions, [('send_text_msg', True), ('send_file_msg', True),
                                       ('send_text_msg', False), ('send_file_msg', False)])
            entry = next(iter(json.loads(state.read_text(encoding='utf-8')).values()))
            self.assertEqual(entry['actions'], {'send_text_msg': 'sent', 'send_file_msg': 'sent'})

    async def test_file_dry_run_wrong_group_stops_before_any_send(self):
        async def wrong(name, args):
            if name == 'send_file_msg':
                return {'status': 'dry_run', 'resolved': {'username': 'wrong@chatroom', 'is_chatroom': True}}
            return await self.call(name, args)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'attempts.json'
            with self.assertRaises(RuntimeError):
                await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                    attachment=self.attachment(directory), execute=True, call=wrong)
            self.assertFalse(state.exists())
            self.assertTrue(all(args['dry_run'] for name, args in self.calls if name.startswith('send_')))

    async def test_file_timeout_preserves_text_success_and_never_resends(self):
        async def timeout(name, args):
            if name == 'send_file_msg' and not args['dry_run']:
                raise TimeoutError('simulated')
            return await self.call(name, args)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'attempts.json'
            attachment = self.attachment(directory)
            with self.assertRaises(TimeoutError):
                await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                    attachment=attachment, execute=True, call=timeout)
            self.assertEqual(await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                attachment=attachment, execute=True, call=self.call), 'already-attempted:uncertain')
            entry = next(iter(json.loads(state.read_text(encoding='utf-8')).values()))
            self.assertEqual(entry['actions'], {'send_text_msg': 'sent', 'send_file_msg': 'uncertain'})
            self.assertEqual(sum(name == 'send_text_msg' and not args['dry_run'] for name, args in self.calls), 1)

    async def test_preview_disabled_and_no_anomalies_never_send_files(self):
        for execute, anomalies, enabled, expected in [(False, self.anomalies, True, 'preview'),
                                                      (True, [], True, 'none'),
                                                      (True, self.anomalies, False, 'none')]:
            self.assertEqual(await notify_anomalies('2026-09-01', anomalies, {**self.settings, 'enabled': enabled},
                Path('/unused'), attachment=Path('/nonexistent.zip'), execute=execute, call=self.call), expected)
        self.assertEqual(self.calls, [])


class PublishAttachmentsTests(unittest.TestCase):
    def run_fake(self, directory, *, pending=True, fail_details=False, local_only=True):
        from wechat_group_stats import captain_points, linux_pipeline, online_points
        base = Path(directory)
        output = base / 'outputs/online'
        output.mkdir(parents=True)
        points = output / '积分.xlsx'
        captains = output / '队长.xlsx'
        stale = output / 'points-4-2026-09-01.xlsx'
        stale.write_bytes(b'old run')
        anomalies = [{'type': '待确认车', 'location': '2群 / 车01', 'detail': '甲'}] if pending else []
        def main_run(args, **_kwargs):
            points.write_bytes(b'current points')
            cloud = points.with_name('积分-云端精简版.xlsx')
            cloud.write_bytes(b'compact points')
            points.with_suffix('.state.json').write_text('{}', encoding='utf-8')
            return {'output': str(points), 'cloud_output': str(cloud)}
        def details(**kwargs):
            report = kwargs['audit']
            detail = output / 'points-2-2026-09-01.xlsx'
            detail.write_bytes(b'current detail')
            report['generated_files'].append(str(detail))
            report['registration']['rooms'].append({'room': '2群', 'cars': 3,
                'pending_cars': int(pending), 'pending_seats': int(pending), 'void_x_seats': 0})
            report['anomalies'].extend(anomalies)
            if fail_details:
                raise RuntimeError('simulated export failure')
            report['registration']['complete'] = True
            return [detail]
        def captain_run(args, **_kwargs):
            captains.write_bytes(b'current captains')
            cloud = captains.with_name('队长-云端精简版.xlsx')
            cloud.write_bytes(b'compact captains')
            return {'output': str(captains), 'cloud_output': str(cloud), 'anomalies': anomalies}
        def member_run(*, rooms, output):
            output.write_bytes(b'current members')
            return output
        async def fake_notice(*args, **kwargs):
            self.assertTrue(kwargs['execute'])
            self.assertTrue(kwargs['attachment'].is_file())
            self.assertTrue(kwargs['registration']['complete'])
            return 'sent'
        from contextlib import ExitStack
        with ExitStack() as stack:
            if not local_only:
                stack.enter_context(patch('wechat_group_stats.linux_service.session_environment', return_value={}))
                stack.enter_context(patch('wechat_group_stats.linux_service.keyring_unlocked', return_value=True))
                cloud_client = stack.enter_context(patch.object(online_points, 'KdocsClient'))
                stack.enter_context(patch('wechat_group_stats.notifications.notify_anomalies', side_effect=fake_notice))
            result = self.execute_fake(stack, base, output, points, captains, main_run, details,
                                       member_run, captain_run, local_only, fail_details)
            if not local_only and not fail_details:
                sent = [call.args[1] for call in cloud_client.return_value.replace.call_args_list]
                self.assertEqual(sent, [output / '积分-云端精简版.xlsx', output / '队长-云端精简版.xlsx'])
            return result

    def execute_fake(self, stack, base, output, points, captains, main_run, details,
                     member_run, captain_run, local_only, fail_details):
        from wechat_group_stats import captain_points, linux_pipeline, online_points
        with (patch.object(linux_pipeline, 'ROOT', base),
              patch.object(online_points, '_load_online_config', return_value=('points-url', points)),
              patch.object(online_points, '_load_captain_config', return_value=('captains-url', captains)),
              patch.object(online_points, '_select_rooms', return_value=[SimpleNamespace(label='2群', room_username='test@chatroom')]),
              patch.object(linux_pipeline, 'require_live_collector'),
              patch.object(online_points, 'run', side_effect=main_run),
              patch.object(linux_pipeline, 'export_workbooks', side_effect=details),
              patch.object(linux_pipeline, 'export_member_changes_workbook', side_effect=member_run),
              patch.object(captain_points, 'run', side_effect=captain_run)):
            args = linux_pipeline.parser().parse_args(['publish', '-Date', '2026-09-01', '-Trust',
                                                       *(['-LocalOnly'] if local_only else [])])
            if fail_details:
                with self.assertRaises(RuntimeError):
                    linux_pipeline.publish(args, load_settings())
                return json.loads((output / '异常清单-2026-09-01.json').read_text(encoding='utf-8'))
            return linux_pipeline.publish(args, load_settings())

    def test_pipeline_packages_current_files_in_local_mode_without_sending(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.run_fake(directory)
            self.assertEqual(report['notification'], 'preview')
            self.assertEqual(len(report['anomalies']), 1)
            with ZipFile(report['attachment']) as archive:
                self.assertEqual(set(archive.namelist()), {'积分.xlsx', '积分.state.json', '队长.xlsx',
                                                         'points-2-2026-09-01.xlsx', '微信群成员变动.xlsx',
                                                         '异常清单-2026-09-01.json'})
            self.assertFalse((Path(directory) / 'data/linux/notification-attempts.json').exists())

    def test_partial_failure_keeps_generated_details_but_never_stale_files(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.run_fake(directory, fail_details=True)
            self.assertFalse(report['registration']['complete'])
            self.assertTrue(any(row['type'] == '发布失败' for row in report['anomalies']))
            with ZipFile(report['attachment']) as archive:
                self.assertIn('points-2-2026-09-01.xlsx', archive.namelist())
                self.assertNotIn('points-4-2026-09-01.xlsx', archive.namelist())
                self.assertNotIn('队长.xlsx', archive.namelist())

    def test_no_anomalies_no_attachment(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.run_fake(directory, pending=False)
            self.assertEqual(report['notification'], 'none')
            self.assertNotIn('attachment', report)

    def test_doubles_only_publish_skips_single_points_but_updates_captains(self):
        """An explicit 3-group publish still updates the shared captain board."""
        from datetime import date

        from wechat_group_stats import captain_points, doubles_points, linux_pipeline, online_points

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            output = base / 'outputs/online'
            output.mkdir(parents=True)
            points = output / '积分.xlsx'
            captains = output / '队长.xlsx'
            doubles = output / '双打.xlsx'
            details = output / 'points-3-2026-09-19.xlsx'
            member_changes = output / '微信群成员变动.xlsx'
            room = SimpleNamespace(
                label='3群', short_name='3', room_username='doubles@chatroom', mode='doubles',
            )

            def export_details(**kwargs):
                self.assertEqual(kwargs['rooms'], ['3'])
                self.assertIsNone(kwargs['precomputed_results'])
                details.write_bytes(b'details')
                kwargs['audit']['generated_files'].append(str(details))
                kwargs['audit']['registration']['complete'] = True
                return [details]

            def export_members(*, rooms, output):
                self.assertEqual(rooms, ['3'])
                output.write_bytes(b'members')
                return output

            def export_doubles(args, **_kwargs):
                self.assertEqual(args.date, '2026-09-19')
                self.assertTrue(args.trust)
                self.assertTrue(args.local_only)
                doubles.write_bytes(b'doubles')
                return {'output': str(doubles)}

            def export_captains(args, *, precomputed_day_results, reconcile):
                self.assertEqual(args.room, [])
                self.assertTrue(args.trust)
                self.assertTrue(args.local_only)
                self.assertIsNone(precomputed_day_results)
                self.assertTrue(reconcile)
                captains.write_bytes(b'captains')
                return {'output': str(captains), 'anomalies': []}

            with (
                patch.object(linux_pipeline, 'ROOT', base),
                patch.object(online_points, '_load_online_config', return_value=('points-url', points)),
                patch.object(online_points, '_load_captain_config', return_value=('captains-url', captains)),
                patch.object(doubles_points, '_load_config', return_value=(
                    'doubles-url', doubles, date(2026, 9, 12), '双打.xlsx',
                )),
                patch.object(online_points, '_select_rooms', return_value=[room]),
                patch.object(online_points, 'run', side_effect=AssertionError('single points must be skipped')),
                patch.object(captain_points, 'run', side_effect=export_captains),
                patch.object(linux_pipeline, 'export_workbooks', side_effect=export_details),
                patch.object(linux_pipeline, 'export_member_changes_workbook', side_effect=export_members),
                patch.object(doubles_points, 'run', side_effect=export_doubles),
            ):
                args = linux_pipeline.parser().parse_args([
                    'publish', '-Date', '2026-09-19', '-Room', '3', '-Trust', '-LocalOnly',
                ])
                report = linux_pipeline.publish(args, load_settings())

            self.assertNotIn('points', report)
            self.assertEqual(report['captains']['output'], str(captains))
            self.assertEqual(report['doubles']['output'], str(doubles))
            self.assertEqual(report['details'], [str(details)])
            self.assertEqual(report['member_changes'], str(member_changes.resolve()))
            self.assertEqual(report['notification'], 'none')

    def test_upload_mode_passes_generated_zip_and_registration_to_notifier(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.run_fake(directory, local_only=False)
            self.assertEqual(report['notification'], 'sent')
            self.assertEqual(set(report['uploads']), {'points', 'captains'})


class ExportAuditTests(unittest.TestCase):
    def test_precomputed_detail_workbooks_reuse_verified_unchanged_outputs(self):
        from wechat_group_stats import linux_pipeline, online_points, workbook_cli

        class WorkbookStub:
            def __init__(self, kind):
                self.kind = kind

            def close(self):
                pass

        room = SimpleNamespace(label='2群', short_name='2', room_username='test@chatroom')
        snapshot = {'room_username': room.room_username, 'trust_context': True, 'analysis_token': 'first'}
        calls = []

        def build_room(result):
            calls.append(('room', result['analysis_token']))
            return WorkbookStub('room')

        def build_combined(results):
            calls.append(('combined', tuple(result['analysis_token'] for result in results)))
            return WorkbookStub('combined')

        def save(workbook, output, _expected):
            output.write_bytes(workbook.kind.encode('utf-8'))

        with tempfile.TemporaryDirectory() as directory:
            with (patch.object(online_points, '_select_rooms', return_value=[room]),
                  patch.object(workbook_cli, 'assert_analysis_contract', side_effect=lambda result: result),
                  patch.object(workbook_cli, 'build_room_workbook', side_effect=build_room),
                  patch.object(workbook_cli, 'build_combined_workbook', side_effect=build_combined),
                  patch.object(workbook_cli, '_save_and_verify', side_effect=save)):
                first = linux_pipeline.export_workbooks(
                    rooms=[], day='2026-09-01', trust=True, directory=Path(directory),
                    precomputed_results=[snapshot],
                )
                second = linux_pipeline.export_workbooks(
                    rooms=[], day='2026-09-01', trust=True, directory=Path(directory),
                    precomputed_results=[snapshot],
                )
                self.assertEqual(calls, [('room', 'first'), ('combined', ('first',))])
                self.assertEqual(first, second)

                # A manually changed/corrupt detail file cannot be reused merely
                # because its old cache sidecar still exists.
                first[0].write_bytes(b'tampered')
                linux_pipeline.export_workbooks(
                    rooms=[], day='2026-09-01', trust=True, directory=Path(directory),
                    precomputed_results=[snapshot],
                )
                self.assertEqual(calls, [
                    ('room', 'first'), ('combined', ('first',)), ('room', 'first'),
                ])

                changed = {**snapshot, 'analysis_token': 'second'}
                linux_pipeline.export_workbooks(
                    rooms=[], day='2026-09-01', trust=True, directory=Path(directory),
                    precomputed_results=[changed],
                )
                self.assertEqual(calls, [
                    ('room', 'first'), ('combined', ('first',)), ('room', 'first'),
                    ('room', 'second'), ('combined', ('second',)),
                ])

    def test_export_reuses_each_analysis_and_tracks_combined_artifact(self):
        from wechat_group_stats import linux_pipeline, online_points
        from wechat_group_stats.rooms import RoomRow
        # Minimal complete workbook contract; generated entirely in a temporary directory.
        payload = {'analysis_schema_version': 2, 'room_username': 'test@chatroom', 'room_short_name': '2',
                   'room_display_name': '测试群', 'timezone': 'Asia/Shanghai',
                   'start': '2026-09-01 00:00:00', 'end': '2026-09-02 00:00:00',
                   'period_scope': 'selected', 'trust_context': True,
                   'all_message_count': 0, 'car_count': 0, 'valid_message_count': 0,
                   'pending_message_count': 0, 'counted_member_count': 0, 'total_points': 0,
                   'all_messages': [], 'car_table': [], 'pending_matches': [], 'auto_confirmed_matches': [],
                   'used_aliases': [], 'valid_messages': [], 'pending_messages': [],
                   'rank_table': {'columns': ['群昵称', '局数', '平均名次'], 'rows': []},
                   'points_table': {'columns': ['群昵称', '局数', '合计'], 'rows': []}}
        def run(command, **kwargs):
            if '--json-output' in command:
                Path(command[command.index('--json-output') + 1]).write_text(json.dumps(payload), encoding='utf-8')
            else:
                Path(command[5] if command[3] == 'room' else command[4]).write_bytes(b'xlsx test')
        with tempfile.TemporaryDirectory() as directory:
            audit = {'registration': {'rooms': [], 'complete': False}, 'anomalies': [], 'generated_files': []}
            with (patch.object(online_points, '_select_rooms', return_value=[RoomRow('测试', '2', 'test@chatroom')]),
                  patch.object(linux_pipeline.subprocess, 'run', side_effect=run) as runner):
                outputs = linux_pipeline.export_workbooks(rooms=[], day='2026-09-01', trust=True,
                                                          directory=Path(directory), audit=audit)
            self.assertEqual(runner.call_count, 3)  # One analysis, one detail, one combined.
            self.assertEqual(len(outputs), 2)
            self.assertEqual(audit['generated_files'], [str(path.resolve()) for path in outputs])
            self.assertEqual(audit['registration']['rooms'][0]['cars'], 0)
            self.assertTrue(audit['registration']['complete'])


if __name__ == '__main__':
    unittest.main()
