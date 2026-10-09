from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wechat_group_stats import realtime
from wechat_group_stats.online_points import KdocsError
from wechat_group_stats.rooms import RoomRow


ROOM = '123456789@chatroom'
STAMP = 1791504000


class PublishFailurePolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = realtime._new_state()
        self.event = realtime.RealtimeEvent('message', ROOM, 'score-1', STAMP)
        realtime.enqueue_events(self.state, [self.event], now=STAMP, settle_seconds=60)
        self.request = realtime._new_publish_request(self.state, self.event.day, now=STAMP + 60)
        self.error = KdocsError('drive.upload-replace-file: context deadline exceeded')

    def record(self, now):
        return realtime._record_publish_failure(self.state, self.request, self.error, now=now, retry_seconds=60)

    async def test_first_two_failures_are_silent_third_notifies_once_and_retains_events(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            with mock.patch.object(realtime, '_send_anomalies', new=mock.AsyncMock(return_value='sent')) as send:
                for index in range(2):
                    self.record(STAMP + 100 + index)
                    await realtime._send_exhausted_publish_notices(self.state, path, {}, now=STAMP + 105)
                send.assert_not_awaited()
                failure = self.record(STAMP + 110)
                await realtime._send_exhausted_publish_notices(self.state, path, {}, now=STAMP + 111)
                await realtime._send_exhausted_publish_notices(self.state, path, {}, now=STAMP + 112)
                send.assert_awaited_once()
                self.assertTrue(failure['notified'])
                self.assertEqual(failure['retry_at'], STAMP + 1010)
                self.assertEqual(len(self.state['pending']), 1)
                self.assertIn('连续 3 轮自动尝试已耗尽', failure['anomaly']['detail'])

    async def test_new_messages_do_not_reset_count_or_postpone_failure_retry(self):
        failure = self.record(STAMP + 100)
        retry_at = failure['retry_at']
        realtime.enqueue_events(
            self.state, [realtime.RealtimeEvent('message', ROOM, 'new', STAMP + 150)],
            now=STAMP + 150, settle_seconds=600,
        )
        self.assertEqual(len(realtime._due_batches(self.state, retry_at)), 1)
        self.assertEqual(failure['attempts'], 1)
        self.assertEqual(failure['retry_at'], retry_at)
        self.record(STAMP + 170)
        self.assertEqual(failure['attempts'], 2)

    async def test_busy_or_captured_batch_retry_does_not_count_as_publish_failure(self):
        realtime._retry_request_events(self.state, self.request, now=STAMP + 100, retry_seconds=60, settle_seconds=60)
        self.assertEqual(self.state['publish_failures'], {})

    async def test_exhaustion_survives_restart_and_new_events(self):
        for index in range(3):
            self.record(STAMP + 100 + index)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            path.write_text(json.dumps(self.state), encoding='utf-8')
            restored = realtime.load_state(path)
        self.assertEqual(restored['publish_failures'], self.state['publish_failures'])
        failure = restored['publish_failures'][self.event.day]
        self.assertTrue(failure['exhausted'])
        self.assertFalse(realtime._due_batches(restored, failure['retry_at'] - 1))
        self.assertEqual(len(realtime._due_batches(restored, failure['retry_at'])), 1)

    async def test_notification_failure_uses_own_retry_without_another_publish_failure(self):
        for index in range(3):
            failure = self.record(STAMP + 100 + index)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            with mock.patch.object(realtime, '_send_anomalies', new=mock.AsyncMock(side_effect=[RuntimeError('RPA unavailable'), 'sent'])) as send:
                await realtime._send_exhausted_publish_notices(self.state, path, {}, now=STAMP + 105)
                await realtime._send_exhausted_publish_notices(self.state, path, {}, now=STAMP + 106)
                self.assertEqual(send.await_count, 1)
                await realtime._send_exhausted_publish_notices(self.state, path, {}, now=STAMP + 166)
                self.assertEqual(send.await_count, 2)
        self.assertEqual(failure['attempts'], 3)
        self.assertTrue(failure['notified'])

    async def test_old_state_migrates_without_reinitializing_cursors_or_pending(self):
        self.state.pop('publish_failures')
        self.state['message_rowid'] = 123
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            path.write_text(json.dumps(self.state), encoding='utf-8')
            restored = realtime.load_state(path)
        self.assertEqual(restored['publish_failures'], {})
        self.assertEqual(restored['message_rowid'], 123)
        self.assertEqual(restored['pending'], self.state['pending'])

    async def test_quota_local_fallback_does_not_delay_new_scores_until_cloud_recovers(self):
        failure = self.record(STAMP + 100)
        realtime._finish_request_events(self.state, self.request, now=STAMP + 110, settle_seconds=60)
        realtime._complete_publish_failure_cycle(self.state, self.event.day, cloud_deferred_until=STAMP + 86400)
        realtime.enqueue_events(
            self.state, [realtime.RealtimeEvent('message', ROOM, 'new', STAMP + 120)],
            now=STAMP + 120, settle_seconds=60,
        )
        self.assertEqual(failure['retry_at'], 0)
        self.assertEqual(failure['attempts'], 1)
        self.assertFalse(realtime._due_batches(self.state, STAMP + 179))
        self.assertEqual(len(realtime._due_batches(self.state, STAMP + 180)), 1)

    async def test_complete_cloud_success_clears_failure_cycle(self):
        self.record(STAMP + 100)
        realtime._complete_publish_failure_cycle(self.state, self.event.day, cloud_deferred_until=0)
        self.assertEqual(self.state['publish_failures'], {})

    async def test_invalid_failure_state_is_rejected(self):
        failure = self.record(STAMP + 100)
        failure['attempts'] = '3'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            path.write_text(json.dumps(self.state), encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'publish_failures'):
                realtime.load_state(path)

    async def test_readable_error_locations_do_not_expose_config_hash_as_message_id(self):
        config = realtime.RealtimeEvent('config', '', 'secret-config-digest', STAMP)
        cloud = realtime.RealtimeEvent('config', '', 'kdocs-upload:2026-10-09', STAMP)
        with mock.patch.object(realtime, 'load_room_table', return_value=[RoomRow('测试群', '2', ROOM)]):
            anomaly = realtime._error_anomaly(self.event.day, [config, cloud, self.event], '实时发布', self.error)
        self.assertIn('积分配置刷新', anomaly['location'])
        self.assertIn('云端补传', anomaly['location'])
        self.assertIn('2群/msg-score-1', anomaly['location'])
        self.assertNotIn('secret-config-digest', anomaly['location'])
        self.assertIn('金山云端接口超时', anomaly['detail'])

    async def test_notice_failure_after_success_does_not_raise_or_requeue_documents(self):
        snapshot = {'input_digest': 'digest', 'result_digest': 'result', 'input_watermark': {'message_rowid': 10, 'recall_rowid': 2}, 'created_at': '2026-10-09'}
        artifacts = realtime.PublishArtifacts({'season': 'S4'}, {}, (), {}, Path('snapshot.json'), snapshot)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            with mock.patch.object(realtime, '_event_anomalies', return_value=[]), mock.patch.object(realtime, '_record_processing_outcomes'), mock.patch.object(realtime, '_send_anomalies', new=mock.AsyncMock(side_effect=RuntimeError('notification unavailable'))):
                report = await asyncio.to_thread(realtime._finalize_phase,
                    self.event.day, [], artifacts, send_ack=False,
                    settings={'notifications': {}}, online_config=Path('config.json'),
                    database=Path('messages.db'), state=self.state, state_path=path,
                )
        self.assertEqual(report['notification'], 'failed')
        self.assertEqual(self.state['publish_failures'], {})
        self.assertIn(self.event.day, self.state['day_snapshots'])


if __name__ == '__main__':
    unittest.main()
