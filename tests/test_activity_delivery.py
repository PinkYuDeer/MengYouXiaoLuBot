import tempfile
import unittest
from pathlib import Path
from openpyxl import Workbook
from wechat_group_stats.activity_delivery import RECIPIENT, deliver_activity
from wechat_group_stats.activity_stats import SHEETS, parser


class ActivityDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_file_only_exact_group_and_durable_dedup(self):
        calls = []
        async def call(name, args):
            calls.append((name, args))
            if name == 'search_contacts':
                return {'status': 'ok', 'contacts': [{'username': RECIPIENT['recipient_username'],
                    'display_name': RECIPIENT['recipient_name'], 'is_chatroom': True}]}
            self.assertEqual(name, 'send_file_msg')
            if args['dry_run']:
                return {'status': 'dry_run', 'resolved': {'username': RECIPIENT['recipient_username'], 'is_chatroom': True}}
            return {'status': 'executed', 'completed': True, 'result': {'ok': True}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'activity.xlsx'
            state = Path(directory) / 'state.json'
            book = Workbook()
            book.remove(book.active)
            for sheet in SHEETS:
                book.create_sheet(sheet)['A1'] = 'test'
            book.save(path)
            book.close()
            self.assertEqual(await deliver_activity(path, '2026-09-05', state, call=call), 'sent')
            self.assertEqual(await deliver_activity(path, '2026-09-05', state, call=call), 'already-sent')
            sends = [args for name, args in calls if name == 'send_file_msg' and not args['dry_run']]
            self.assertEqual(len(sends), 1)
            self.assertEqual(sends[0]['recipient_name'], '45374759787@chatroom')

    async def test_uncertain_result_never_retries_and_preflight_rejects_wrong_group(self):
        for wrong_target in (False, True):
            with self.subTest(wrong_target=wrong_target), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'activity.xlsx'
                state = Path(directory) / 'state.json'
                book = Workbook()
                book.remove(book.active)
                for sheet in SHEETS:
                    book.create_sheet(sheet)
                book.save(path)
                book.close()
                sends = []
                async def call(name, args):
                    if name == 'search_contacts':
                        return {'status': 'ok', 'contacts': [{'username': RECIPIENT['recipient_username'],
                            'display_name': RECIPIENT['recipient_name'], 'is_chatroom': True}]}
                    if args['dry_run']:
                        return {'status': 'dry_run', 'resolved': {'username': 'wrong' if wrong_target else RECIPIENT['recipient_username'], 'is_chatroom': True}}
                    sends.append(args)
                    return {'status': 'timeout'}
                with self.assertRaises(RuntimeError):
                    await deliver_activity(path, '2026-09-05', state, call=call)
                if wrong_target:
                    self.assertFalse(state.exists())
                    self.assertEqual(sends, [])
                else:
                    with self.assertRaises(RuntimeError):
                        await deliver_activity(path, '2026-09-05', state, call=call)
                    self.assertEqual(len(sends), 1)

    def test_cli_is_local_unless_sending_requested(self):
        self.assertFalse(parser().parse_args([]).send_to_group)
        self.assertTrue(parser().parse_args(['--send-to-group']).send_to_group)


if __name__ == '__main__':
    unittest.main()
