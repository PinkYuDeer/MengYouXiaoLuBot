import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from wechat_group_stats.collector_health import assert_fresh_workers, verify_collector_mirror


class CollectorHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/'test.db'
        self.db = sqlite3.connect(self.path)
        self.db.executescript('create table collector_meta(key text,value text);'
                             'create table messages(room_username text,server_id text,'
                             'sender_username text default "",is_self_sent integer default 0);')
        self.db.execute('insert into collector_meta values (?,?)', ('collector_heartbeat_at',str(time.time())))
        self.db.execute(
            'insert into messages(room_username,server_id) values (?,?)',
            ('r@chatroom','1'),
        )
        self.db.commit()
        self.status={'bot':{'running':True},'database':{'available':True,'last_message_poll_at':time.time()}}
        self.latest='1'
    def tearDown(self):
        self.db.close()
        self.temp.cleanup()
    async def call(self, name, args):
        if name=='get_runtime_status': return self.status
        return {'status':'ok','contact':{'username':args['contact_name']},
                'messages':[{'server_id':self.latest}]}
    async def test_quiet_room_with_old_but_collected_message_is_healthy(self):
        await verify_collector_mirror(self.call,self.status,self.path,['r@chatroom'],wait_seconds=0)
    async def test_running_but_behind_mirror_blocks_upload(self):
        self.latest='2'
        with self.assertRaisesRegex(RuntimeError,'尚未追平'):
            await verify_collector_mirror(self.call,self.status,self.path,['r@chatroom'],wait_seconds=0)
    async def test_unsettled_own_server_id_does_not_block_upload(self):
        self.db.execute(
            'insert into messages values (?,?,?,?)',
            ('r@chatroom', '0', 'wxid_bot', 1),
        )
        self.db.commit()
        async def own_message(name,args):
            if name == 'get_runtime_status':
                return self.status
            return {'status':'ok','contact':{'username':args['contact_name']},
                    'messages':[{'server_id':'2','sender_username':'wxid_bot'}]}
        await verify_collector_mirror(
            own_message,self.status,self.path,['r@chatroom'],wait_seconds=0,
        )
    def test_stale_worker_and_poll_heartbeats_block(self):
        now=time.time()
        self.db.execute('update collector_meta set value=?',(str(now-31),));self.db.commit()
        with self.assertRaisesRegex(RuntimeError,'心跳过期'):
            assert_fresh_workers(self.status,self.db,now)
        self.db.execute('update collector_meta set value=?',(str(now),));self.db.commit()
        self.status['database']['last_message_poll_at']=now-31
        with self.assertRaisesRegex(RuntimeError,'心跳过期'):
            assert_fresh_workers(self.status,self.db,now)
    async def test_mismatched_room_fails_closed(self):
        async def wrong(name,args):
            return {'status':'ok','contact':{'username':'wrong'},'messages':[]}
        with self.assertRaisesRegex(RuntimeError,'无法核对'):
            await verify_collector_mirror(wrong,self.status,self.path,['r@chatroom'],wait_seconds=0)
    async def test_waits_for_fixed_snapshot_to_be_ingested(self):
        from unittest.mock import patch
        self.latest='2'
        async def catch_up(_):
            self.db.execute(
                'insert into messages(room_username,server_id) values (?,?)',
                ('r@chatroom','2'),
            );self.db.commit()
        with patch('wechat_group_stats.collector_health.asyncio.sleep',side_effect=catch_up):
            await verify_collector_mirror(self.call,self.status,self.path,['r@chatroom'],wait_seconds=5)

if __name__=='__main__': unittest.main()
