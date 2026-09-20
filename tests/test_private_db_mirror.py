from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from wechat_group_stats.private_db_mirror import PrivateWalMirror, _read_committed_wal


class PrivateWalMirrorTests(unittest.TestCase):
    def test_copies_only_new_committed_wal_frames(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "message_0.db"
            writer = sqlite3.connect(source)
            try:
                self.assertEqual(writer.execute("pragma journal_mode=wal").fetchone()[0], "wal")
                writer.execute("pragma wal_autocheckpoint=0")
                writer.execute("create table messages(local_id integer primary key, body text)")
                writer.execute("insert into messages values (1, 'one')")
                writer.commit()

                mirror = PrivateWalMirror(root / "private")
                initial = mirror.sync(source)
                self.assertTrue(initial.rebuilt)
                self.assertGreater(initial.bytes_copied, source.stat().st_size)
                private = initial.path

                reader = sqlite3.connect(f"{private.as_uri()}?mode=ro", uri=True)
                self.assertEqual(reader.execute("select * from messages").fetchall(), [(1, "one")])
                reader.close()

                writer.execute("insert into messages values (2, 'two')")
                writer.commit()
                update = mirror.sync(source)
                self.assertTrue(update.changed)
                self.assertFalse(update.rebuilt)
                self.assertLess(update.bytes_copied, initial.bytes_copied)

                reader = sqlite3.connect(f"{private.as_uri()}?mode=ro", uri=True)
                self.assertEqual(
                    reader.execute("select * from messages order by local_id").fetchall(),
                    [(1, "one"), (2, "two")],
                )
                reader.close()
                self.assertEqual(mirror.get_status()["private_mirror_incremental_count"], 1)
            finally:
                writer.close()

    def test_ignores_bytes_after_last_checksum_valid_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "message_0.db"
            writer = sqlite3.connect(source)
            try:
                writer.execute("pragma journal_mode=wal")
                writer.execute("pragma wal_autocheckpoint=0")
                writer.execute("create table messages(local_id integer)")
                writer.execute("insert into messages values (1)")
                writer.commit()
                wal = Path(f"{source}-wal")
                committed = _read_committed_wal(wal)
                self.assertIsNotNone(committed)
                assert committed is not None
                with wal.open("ab") as handle:
                    handle.write(b"partial-frame" * 7)

                mirror = PrivateWalMirror(root / "private")
                result = mirror.sync(source)
                private_wal = Path(f"{result.path}-wal")
                self.assertEqual(private_wal.stat().st_size, committed.committed_size)
                reader = sqlite3.connect(f"{result.path.as_uri()}?mode=ro", uri=True)
                self.assertEqual(reader.execute("select * from messages").fetchall(), [(1,)])
                reader.close()
            finally:
                writer.close()

    def test_wal_reset_rebuilds_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "message_0.db"
            writer = sqlite3.connect(source)
            try:
                writer.execute("pragma journal_mode=wal")
                writer.execute("pragma wal_autocheckpoint=0")
                writer.execute("create table messages(local_id integer)")
                writer.execute("insert into messages values (1)")
                writer.commit()
                mirror = PrivateWalMirror(root / "private")
                first = mirror.sync(source)

                writer.execute("pragma wal_checkpoint(truncate)").fetchall()
                writer.execute("insert into messages values (2)")
                writer.commit()
                second = mirror.sync(source)
                self.assertTrue(second.rebuilt)
                self.assertEqual(second.path, first.path)

                reader = sqlite3.connect(f"{second.path.as_uri()}?mode=ro", uri=True)
                self.assertEqual(
                    reader.execute("select * from messages order by local_id").fetchall(),
                    [(1,), (2,)],
                )
                reader.close()
                self.assertEqual(mirror.get_status()["private_mirror_rebuild_count"], 2)
            finally:
                writer.close()

    def test_zero_length_wal_after_truncate_publishes_checkpointed_main(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "message_0.db"
            writer = sqlite3.connect(source)
            try:
                writer.execute("pragma journal_mode=wal")
                writer.execute("pragma wal_autocheckpoint=0")
                writer.execute("create table messages(local_id integer)")
                writer.execute("insert into messages values (1)")
                writer.commit()
                mirror = PrivateWalMirror(root / "private")
                mirror.sync(source)

                writer.execute("insert into messages values (2)")
                writer.commit()
                writer.execute("pragma wal_checkpoint(truncate)").fetchall()
                self.assertEqual(Path(f"{source}-wal").stat().st_size, 0)
                checkpointed = mirror.sync(source)
                self.assertTrue(checkpointed.rebuilt)
                self.assertFalse(mirror.sync(source).changed)

                reader = sqlite3.connect(f"{checkpointed.path.as_uri()}?mode=ro", uri=True)
                self.assertEqual(
                    reader.execute("select * from messages order by local_id").fetchall(),
                    [(1,), (2,)],
                )
                reader.close()
            finally:
                writer.close()

    def test_non_wal_database_rebuilds_only_after_main_file_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "contact.db"
            writer = sqlite3.connect(source)
            try:
                writer.execute("create table contacts(local_id integer)")
                writer.execute("insert into contacts values (1)")
                writer.commit()
                mirror = PrivateWalMirror(root / "private")
                first = mirror.sync(source)
                unchanged = mirror.sync(source)
                self.assertFalse(unchanged.changed)

                writer.execute("insert into contacts values (2)")
                writer.commit()
                changed = mirror.sync(source)
                self.assertTrue(changed.rebuilt)
                self.assertEqual(changed.path, first.path)
                reader = sqlite3.connect(f"{changed.path.as_uri()}?mode=ro", uri=True)
                self.assertEqual(reader.execute("select * from contacts").fetchall(), [(1,), (2,)])
                reader.close()
            finally:
                writer.close()


if __name__ == "__main__":
    unittest.main()
