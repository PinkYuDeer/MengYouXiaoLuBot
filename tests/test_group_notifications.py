import copy
import tempfile
import unittest
from pathlib import Path

from wechat_group_stats.linux_config import load_settings, notification_target
from wechat_group_stats.notifications import notify_anomalies, resolve_recipient


class GroupNoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = copy.deepcopy(load_settings()['notifications'])
        self.room_id = self.settings['recipient_username']
        self.room = {'username': self.room_id, 'display_name': self.settings['recipient_name'],
                     'is_chatroom': True, 'alias': ''}
        self.anomalies = [{'type': '队长未识别', 'location': '2群-车01', 'detail': '待核查'}]
        self.calls = []

    async def call(self, name, args):
        self.calls.append((name, args))
        if name == 'search_contacts':
            return {'status': 'ok', 'contacts': [self.room]}
        if args['dry_run']:
            return {'status': 'dry_run', 'resolved': {'username': self.room_id, 'is_chatroom': True}}
        return {'status': 'executed', 'completed': True, 'result': {'ok': True}}

    def test_requires_pinned_room_and_no_conflicting_person(self):
        self.assertEqual(notification_target(self.settings), (self.room_id, True))
        for update in [{'recipient_username': ''}, {'recipient_username': 'wxid_person'},
                       {'recipient_type': 'auto'}, {'recipient_name': ''},
                       {'recipient_wechat_id': 'Ruanyoumeng5723'}]:
            with self.subTest(update=update), self.assertRaises(ValueError):
                notification_target({**self.settings, **update})

    def test_legacy_person_configuration_remains_supported(self):
        self.assertEqual(notification_target({'recipient_wechat_id': 'some_person'}), ('some_person', False))

    async def test_group_resolves_by_id_after_rename(self):
        self.room['display_name'] = '萌友小酒馆0群-内幕群丨关注值班表（新群名）'
        self.assertEqual(await resolve_recipient(self.settings, self.call), self.room_id)
        self.assertEqual(self.calls[0][1]['query'], self.room_id)
        self.assertTrue(self.calls[0][1]['include_chatrooms'])
        self.assertEqual(self.calls[1][1]['query'], self.room['display_name'])
        self.assertTrue(self.calls[1][1]['include_contacts'])

    async def test_missing_room_never_falls_back_to_person_or_same_name_room(self):
        for username, kind in [('wxid_person', False), ('999999@chatroom', True), (self.room_id, False)]:
            self.room.update(username=username, is_chatroom=kind)
            with self.subTest(username=username, kind=kind), self.assertRaises(RuntimeError):
                await resolve_recipient(self.settings, self.call)
        self.assertTrue(all(name == 'search_contacts' for name, _ in self.calls))

    async def test_duplicate_display_name_blocks_group_and_person(self):
        for username, kind in [('wxid_person', False), ('999999@chatroom', True)]:
            async def ambiguous(name, args):
                if args['query'] == self.room_id:
                    return await self.call(name, args)
                return {'status': 'ok', 'contacts': [self.room, {**self.room, 'username': username,
                                                               'is_chatroom': kind}]}
            with self.subTest(username=username), self.assertRaises(RuntimeError):
                await resolve_recipient(self.settings, ambiguous)

    async def test_local_preview_never_accesses_wechat(self):
        result = await notify_anomalies('2026-09-01', self.anomalies, self.settings,
                                        Path('/unused'), call=self.call)
        self.assertEqual(result, 'preview')
        self.assertEqual(self.calls, [])

    async def test_same_group_anomaly_sends_once(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            self.assertEqual(await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                                    execute=True, call=self.call), 'sent')
            self.assertEqual(await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                                    execute=True, call=self.call), 'already-attempted:sent')
            sends = [args for name, args in self.calls if name == 'send_text_msg' and not args['dry_run']]
            self.assertEqual(len(sends), 1)
            self.assertEqual(sends[0]['recipient_name'], self.room_id)

    async def test_wrong_dry_run_id_or_type_never_sends_or_records_attempt(self):
        for preview in [{'username': '999999@chatroom', 'is_chatroom': True},
                        {'username': self.room_id, 'is_chatroom': False},
                        {'username': self.room_id}, {'username': self.room_id, 'is_chatroom': 'true'}]:
            async def wrong(name, args):
                if name == 'send_text_msg':
                    self.assertTrue(args['dry_run'])
                    return {'status': 'dry_run', 'resolved': preview}
                return await self.call(name, args)
            with self.subTest(preview=preview), tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / 'state.json'
                with self.assertRaises(RuntimeError):
                    await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                           execute=True, call=wrong)
                self.assertFalse(state.exists())

    async def test_timeout_is_not_automatically_retried(self):
        async def timeout(name, args):
            if name == 'send_text_msg' and not args['dry_run']:
                raise TimeoutError('simulated')
            return await self.call(name, args)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            with self.assertRaises(TimeoutError):
                await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                       execute=True, call=timeout)
            self.assertEqual(await notify_anomalies('2026-09-01', self.anomalies, self.settings, state,
                                                    execute=True, call=self.call), 'already-attempted:uncertain')


if __name__ == '__main__':
    unittest.main()
