# tests/test_closed_world_status_meta.py — 关着的世界 status() 走轻量元数据，不整份解析 world.json。
#
# 盯住的东西：
#   1. 关着的世界查 status() / list_worlds() 不调用 store.load()，也不读完整个 world.json。
#   2. restore 进行中（世界尚未进入 _open）查 status() 同样走元数据，不与 restore 抢整份解析。
#   3. 新路径与老路径（整份 load(history=False)）给出的 status 报告逐字段完全一致
#      （含分卷、time_events、残留、缺失/截断分卷）。
#   4. 任何对不上（缺失、损坏、软链、revision 对不上、world.json 被换成等长不同内容、
#      大文件中间被篡改）一律无条件退回老路，正确优先于快。
#   5. world.meta.json 原子写入（临时文件 + fsync + replace），不算进 residue()，
#      临时文件算 residue()；world.json 格式一个字节不改。
#
# 运行: python -m unittest discover -s tests -p test_closed_world_status_meta.py -v
import builtins
import dataclasses
import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from pns.runtime.persistence import archive as archive_mod
from pns.runtime.persistence import store as store_mod
from pns.runtime.persistence.archive import ArchiveError, WorldArchive
from pns.runtime.persistence.lifecycle import WorldLifecycleService
from pns.runtime.persistence.store import FileWorldStore, StorageError
from test_archive_segments import SegmentTestCase
from test_world_lifecycle import _adapters


def _recompute_meta_sha256(payload: dict) -> dict:
    body = {k: v for k, v in payload.items() if k != "meta_sha256"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    return {**body, "meta_sha256": hashlib.sha256(raw).hexdigest()}


class ClosedWorldStatusMetaTests(SegmentTestCase):
    def meta_path(self, world_id="nightcord") -> Path:
        return self.root / world_id / FileWorldStore.META_NAME

    # ── 1. 快路径：不整份加载 / 不读完 world.json ───────────────────────
    def test_closed_world_status_does_not_call_store_load(self):
        world = self.sealed_world()
        world.close()
        self.assertTrue(self.meta_path().is_file())

        with patch.object(
            FileWorldStore,
            "load",
            side_effect=AssertionError("closed-world status must not call store.load()"),
        ):
            report = self.service.status("nightcord")
            listed = self.service.list_worlds()

        self.assertIsNone(report["error"])
        self.assertEqual(report["world_id"], "nightcord")
        self.assertEqual(report["revision"], 3)
        self.assertEqual(report["archive"]["segments"], 1)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0], report)

    def test_closed_world_status_does_not_read_entire_large_world_json(self):
        world = self.created()
        # 造一份 > 2 MiB 的 world.json，验证 status() 读盘字节数与文件总大小无关。
        world.state.metadata["bulk_padding"] = "x" * (2 * 1024 * 1024)
        world.checkpoint()
        world.close()

        archive_file = self.archive_path().resolve()
        total_size = archive_file.stat().st_size
        self.assertGreater(total_size, 2 * 1024 * 1024)

        bytes_read = 0
        real_open = builtins.open

        class CountingReader:
            def __init__(self, inner):
                self._inner = inner

            def read(self, n=-1):
                nonlocal bytes_read
                chunk = self._inner.read(n)
                bytes_read += len(chunk)
                return chunk

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

        def tracking_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            try:
                resolved = Path(file).resolve()
            except (TypeError, OSError):
                resolved = None
            if resolved == archive_file and "r" in mode:
                return CountingReader(handle)
            return handle

        with patch.object(
            FileWorldStore,
            "load",
            side_effect=AssertionError("closed-world status must not call store.load()"),
        ), patch.object(builtins, "open", side_effect=tracking_open):
            report = self.service.status("nightcord")

        self.assertIsNone(report["error"])
        self.assertEqual(report["archive"]["world_bytes"], total_size)
        # 只做首尾与定长抽样核验，远小于 2 MiB 整份读取。
        self.assertLess(bytes_read, 512 * 1024)
        self.assertGreater(bytes_read, 0)

    def test_status_during_in_progress_restore_does_not_full_load(self):
        world = self.sealed_world()
        world.close()

        entered_restore_state = threading.Event()
        release_restore = threading.Event()
        real_restore_state = WorldArchive.restore_state

        def paused_restore_state(archive_self):
            entered_restore_state.set()
            self.assertTrue(release_restore.wait(timeout=10), "restore test timed out")
            return real_restore_state(archive_self)

        load_calls = []
        real_load = FileWorldStore.load

        def counting_load(store_self, world_id, *, history=True):
            load_calls.append((world_id, history))
            return real_load(store_self, world_id, history=history)

        restored_holder = []
        error_holder = []

        def run_restore():
            try:
                restored_holder.append(
                    self.service.restore("nightcord", adapters=_adapters())
                )
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                error_holder.append(exc)

        with patch.object(WorldArchive, "restore_state", paused_restore_state), patch.object(
            FileWorldStore, "load", counting_load
        ):
            worker = threading.Thread(target=run_restore)
            worker.start()
            self.assertTrue(
                entered_restore_state.wait(timeout=10),
                "restore never reached restore_state()",
            )
            # 此时 restore 正在进行中，世界尚未登记进 _open。
            self.assertIsNone(self.service.opened("nightcord"))
            self.assertEqual(load_calls, [("nightcord", True)])

            status_during_restore = self.service.status("nightcord")
            listed_during_restore = self.service.list_worlds()

            # 两次轮询都不能再触发任何 store.load()。
            self.assertEqual(load_calls, [("nightcord", True)])
            self.assertIsNone(status_during_restore["error"])
            self.assertEqual(status_during_restore["revision"], 3)
            self.assertEqual(listed_during_restore, (status_during_restore,))

            release_restore.set()
            worker.join(timeout=10)

        self.assertFalse(error_holder, error_holder)
        self.assertEqual(len(restored_holder), 1)
        self.addCleanup(restored_holder[0].close)

    # ── 2. 原子写入与残留 ───────────────────────────────────────────────
    def test_status_meta_is_not_reported_as_residue_and_temp_file_is(self):
        world = self.created()
        world.close()

        self.assertTrue(self.meta_path().is_file())
        self.assertEqual(self.store.residue("nightcord"), ())
        self.assertEqual(self.service.status("nightcord")["residue"], [])

        leftover = (
            self.root
            / "nightcord"
            / (FileWorldStore.META_NAME + ".leftover" + FileWorldStore.TMP_SUFFIX)
        )
        leftover.write_text("{ truncated", encoding="utf-8")
        self.assertEqual(self.store.residue("nightcord"), (str(leftover),))
        self.assertEqual(self.service.status("nightcord")["residue"], [str(leftover)])

    def test_status_meta_is_written_atomically_with_fsync_before_replace(self):
        events = []
        real_fsync = os.fsync
        real_replace = os.replace

        def spy_fsync(fd):
            events.append(("fsync", fd))
            return real_fsync(fd)

        def spy_replace(src, dst):
            events.append(("replace", str(src), str(dst)))
            return real_replace(src, dst)

        with patch.object(store_mod.os, "fsync", side_effect=spy_fsync), patch.object(
            store_mod.os, "replace", side_effect=spy_replace
        ):
            world = self.created()
            self.addCleanup(world.close)

        replaces = [e for e in events if e[0] == "replace"]
        self.assertEqual(len(replaces), 2)
        world_src, world_dst = replaces[0][1], replaces[0][2]
        meta_src, meta_dst = replaces[1][1], replaces[1][2]
        self.assertTrue(world_src.endswith(FileWorldStore.TMP_SUFFIX))
        self.assertEqual(Path(world_dst), self.archive_path())
        self.assertTrue(meta_src.endswith(FileWorldStore.TMP_SUFFIX))
        self.assertEqual(Path(meta_src).parent, Path(meta_dst).parent)
        self.assertEqual(Path(meta_dst), self.meta_path())

        # world.meta.json 在 replace 之前必须至少 fsync 一次（位于两次 replace 之间）。
        idx_world_replace = events.index(replaces[0])
        idx_meta_replace = events.index(replaces[1])
        fsyncs_between = [
            e for e in events[idx_world_replace + 1 : idx_meta_replace] if e[0] == "fsync"
        ]
        self.assertGreaterEqual(len(fsyncs_between), 2)  # dir sync + meta file fsync

    def test_meta_write_failure_does_not_fail_durable_world_save(self):
        world = self.created()
        self.addCleanup(world.close)
        real_replace = os.replace

        def fail_meta_only(src, dst):
            if Path(dst).name == FileWorldStore.META_NAME:
                raise OSError("disk full on meta")
            return real_replace(src, dst)

        world.state.scheduler.advance_by(5)
        with patch.object(store_mod.os, "replace", side_effect=fail_meta_only):
            status = world.checkpoint()

        self.assertEqual(status["revision"], 2)
        self.assertTrue(status["durable"])
        self.assertEqual(self.store.residue("nightcord"), ())
        # 磁盘上 world.json 已经是 rev 2，而 meta 仍是 rev 1；关闭后 status() 应退回老路报 rev 2。
        world.release("simulate_stop")
        disk_status = self.service.status("nightcord")
        self.assertIsNone(disk_status["error"])
        self.assertEqual(disk_status["revision"], 2)

    def test_meta_dir_sync_non_oserror_does_not_fail_durable_world_save(self):
        world = self.created()
        self.addCleanup(world.close)
        world_dir = str(self.root / "nightcord")
        real_open = os.open
        dir_open_calls = 0

        def fail_second_dir_open(path, flags, *args, **kwargs):
            nonlocal dir_open_calls
            if str(path) == world_dir:
                dir_open_calls += 1
                if dir_open_calls == 2:
                    raise RuntimeError("injected non-OSError on meta dir sync")
            return real_open(path, flags, *args, **kwargs)

        world.state.scheduler.advance_by(5)
        with patch.object(store_mod.os, "open", side_effect=fail_second_dir_open):
            status = world.checkpoint()

        self.assertEqual(dir_open_calls, 2)
        self.assertEqual(status["revision"], 2)
        self.assertTrue(status["durable"])
        self.assertTrue(status["directory_synced"])
        self.assertEqual(self.store.residue("nightcord"), ())
        self.assertTrue(self.meta_path().is_file())

        # 直接调用 store.save() 时同样隔离 _sync_dir_best_effort 的非 OSError 异常。
        archive3 = WorldArchive.capture("nightcord", world.state, revision=3)
        dir_open_calls = 0
        with patch.object(store_mod.os, "open", side_effect=fail_second_dir_open):
            result = self.store.save(archive3)

        self.assertEqual(dir_open_calls, 2)
        self.assertEqual(result.revision, 3)
        self.assertTrue(result.directory_synced)
        self.assertEqual(result.residue, ())
        with patch.object(
            FileWorldStore,
            "load",
            side_effect=AssertionError("meta should still be usable via fast path"),
        ):
            self.assertEqual(self.store.load_status("nightcord").revision, 3)

    def test_meta_replace_interrupt_with_cleanup_failure_reports_residue(self):
        world = self.created()
        self.addCleanup(world.close)
        real_replace = os.replace
        real_unlink = os.unlink

        # (a) 直接 store.save()：meta replace 遇 KeyboardInterrupt 且 unlink 失败，
        #     中断继续传播，同时残留路径通过异常 .residue（及 __notes__）交给上层。
        seen_tmp = []

        def interrupt_meta_replace(src, dst):
            if Path(dst).name == FileWorldStore.META_NAME:
                seen_tmp.append(str(src))
                raise KeyboardInterrupt("SIGINT during meta replace")
            return real_replace(src, dst)

        def fail_meta_tmp_unlink(path, *args, **kwargs):
            if str(path) in seen_tmp:
                raise OSError("read-only filesystem")
            return real_unlink(path, *args, **kwargs)

        archive2 = WorldArchive.capture("nightcord", world.state, revision=2)
        with patch.object(
            store_mod.os, "replace", side_effect=interrupt_meta_replace
        ), patch.object(
            store_mod.os, "unlink", side_effect=fail_meta_tmp_unlink
        ):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.store.save(archive2)

        self.assertEqual(len(seen_tmp), 1)
        meta_tmp = seen_tmp[0]
        self.assertEqual(caught.exception.residue, (meta_tmp,))
        self.assertTrue(
            any(meta_tmp in note for note in getattr(caught.exception, "__notes__", ()))
        )
        self.assertEqual(self.store.residue("nightcord"), (meta_tmp,))
        self.assertEqual(self.store.load("nightcord", history=False).revision, 2)
        real_unlink(meta_tmp)

        # (b) 经由 world.checkpoint()：同样传播 KeyboardInterrupt 并带回 .residue，
        #     且生命周期层按磁盘已落盘对账，不把修订号留在旧版。
        seen_tmp.clear()
        world.state.scheduler.advance_by(5)
        with patch.object(
            store_mod.os, "replace", side_effect=interrupt_meta_replace
        ), patch.object(
            store_mod.os, "unlink", side_effect=fail_meta_tmp_unlink
        ):
            with self.assertRaises(KeyboardInterrupt) as caught_cp:
                world.checkpoint()

        self.assertEqual(len(seen_tmp), 1)
        cp_meta_tmp = seen_tmp[0]
        self.assertEqual(caught_cp.exception.residue, (cp_meta_tmp,))
        self.assertIn(cp_meta_tmp, world.status()["residue"])
        self.assertEqual(world.revision, self.archive_json()["revision"])
        self.assertFalse(world.status()["durable"])
        real_unlink(cp_meta_tmp)

        # (c) 中断时若 unlink 清理成功，中断仍传播且 .residue 为空元组。
        seen_tmp.clear()
        archive_next = WorldArchive.capture(
            "nightcord", world.state, revision=world.revision + 1
        )
        with patch.object(store_mod.os, "replace", side_effect=interrupt_meta_replace):
            with self.assertRaises(KeyboardInterrupt) as caught_clean:
                self.store.save(archive_next)

        self.assertEqual(caught_clean.exception.residue, ())
        self.assertEqual(self.store.residue("nightcord"), ())

    # ── 3. 逐字段等价测试 ───────────────────────────────────────────────
    def test_fast_path_equals_full_load_with_segments_time_events_and_residue(self):
        world = self.sealed_world(hours=30)
        world.runtime.set_quiet_time_events(False)
        self.advance_hours(world, 30)
        world.runtime.set_quiet_time_events(True)
        world.state.scheduler.advance_by(15)
        world.runtime.set_quiet_time_events(False)
        world.close()

        # 加入两类残留：世界目录的 .tmp + history/ 里的清单外文件。
        tmp_residue = (
            self.root
            / "nightcord"
            / ("world.json.stray" + FileWorldStore.TMP_SUFFIX)
        )
        tmp_residue.write_text("partial", encoding="utf-8")
        stray_segment = self.history() / archive_mod.segment_file_name(9)
        stray_segment.write_bytes(b'{"not": "an event"}\n')

        with patch.object(
            FileWorldStore,
            "load",
            side_effect=AssertionError("fast path must not call store.load()"),
        ):
            fast = self.service.status("nightcord")

        self.meta_path().unlink()
        load_calls = []
        real_load = FileWorldStore.load

        def spy_load(store_self, world_id, *, history=True):
            load_calls.append((world_id, history))
            return real_load(store_self, world_id, history=history)

        with patch.object(FileWorldStore, "load", spy_load):
            slow = self.service.status("nightcord")

        self.assertEqual(load_calls, [("nightcord", False)])
        self.assertEqual(fast, slow)
        self.assertFalse(fast["quiet_time_events"]["record"])
        self.assertEqual(fast["quiet_time_events"]["flips"], 3)
        self.assertGreaterEqual(fast["archive"]["segments"], 2)
        self.assertIn(str(tmp_residue), fast["residue"])
        self.assertIn(str(stray_segment), fast["residue"])

    def test_fast_path_matches_full_load_when_segment_missing_or_truncated(self):
        world = self.sealed_world()
        world.close()
        original_segment = self.segment(1).read_bytes()

        # 截断分卷：快路径必须报出与老路径完全相同的错误，且不整份 load。
        self.segment(1).write_bytes(original_segment[:-10])
        with patch.object(
            FileWorldStore,
            "load",
            side_effect=AssertionError("truncated segment check must not full-load"),
        ):
            fast_truncated = self.service.status("nightcord")

        saved_meta = self.meta_path().read_bytes()
        self.meta_path().unlink()
        slow_truncated = self.service.status("nightcord")
        self.assertEqual(fast_truncated, slow_truncated)
        self.assertIn("events-000001.jsonl", fast_truncated["error"])

        # 缺失分卷：同样与老路径逐字段一致，且不整份 load。
        self.meta_path().write_bytes(saved_meta)
        self.segment(1).unlink()
        with patch.object(
            FileWorldStore,
            "load",
            side_effect=AssertionError("missing segment check must not full-load"),
        ):
            fast_missing = self.service.status("nightcord")

        self.meta_path().unlink()
        slow_missing = self.service.status("nightcord")
        self.assertEqual(fast_missing, slow_missing)
        self.assertIn("不见了", fast_missing["error"])

    def test_fast_path_survives_directory_copy_to_new_inodes(self):
        world = self.sealed_world()
        world.close()
        expected = self.service.status("nightcord")

        with tempfile.TemporaryDirectory() as other_tmp:
            copied_root = Path(other_tmp) / "worlds"
            shutil.copytree(self.root, copied_root)
            copied_service = WorldLifecycleService(FileWorldStore(copied_root))
            with patch.object(
                FileWorldStore,
                "load",
                side_effect=AssertionError("copied archive should still use fast path"),
            ):
                report = copied_service.status("nightcord")

        self.assertIsNone(report["error"])
        self.assertEqual(report["revision"], expected["revision"])
        self.assertEqual(report["session_id"], expected["session_id"])
        self.assertEqual(report["clock"], expected["clock"])
        self.assertEqual(report["archive"], expected["archive"])
        self.assertEqual(report["quiet_time_events"], expected["quiet_time_events"])

    # ── 4. 对不上必须退回老路 ───────────────────────────────────────────
    def _assert_fallback_used(self):
        calls = []
        real_load = FileWorldStore.load

        def spy(store_self, world_id, *, history=True):
            calls.append((world_id, history))
            return real_load(store_self, world_id, history=history)

        return calls, patch.object(FileWorldStore, "load", spy)

    def test_fallback_when_meta_missing(self):
        world = self.sealed_world()
        world.close()
        expected = self.service.status("nightcord")

        self.meta_path().unlink()
        calls, patched = self._assert_fallback_used()
        with patched:
            actual = self.service.status("nightcord")

        self.assertEqual(calls, [("nightcord", False)])
        self.assertEqual(actual, expected)

    def test_fallback_when_meta_corrupt_or_invalid_or_symlink(self):
        world = self.created()
        world.close()
        expected = self.service.status("nightcord")
        valid_meta = json.loads(self.meta_path().read_text(encoding="utf-8"))

        bad_cases = {
            "truncated": b'{"meta_version": 1, "revi',
            "non_object": b"[1, 2, 3]",
            "bad_utf8": b"\xff\xfe\xfd",
            "wrong_meta_version": json.dumps(
                _recompute_meta_sha256({**valid_meta, "meta_version": 99})
            ).encode("utf-8"),
            "missing_field": json.dumps(
                _recompute_meta_sha256(
                    {k: v for k, v in valid_meta.items() if k != "active_count"}
                )
            ).encode("utf-8"),
            "tampered_active_count": json.dumps(
                {**valid_meta, "active_count": valid_meta["active_count"] + 7}
            ).encode("utf-8"),
            "bad_active_count_bool": json.dumps(
                _recompute_meta_sha256({**valid_meta, "active_count": True})
            ).encode("utf-8"),
            "wrong_world_id": json.dumps(
                _recompute_meta_sha256({**valid_meta, "world_id": "other"})
            ).encode("utf-8"),
        }
        for label, raw in bad_cases.items():
            with self.subTest(case=label):
                self.meta_path().write_bytes(raw)
                calls, patched = self._assert_fallback_used()
                with patched:
                    actual = self.service.status("nightcord")
                self.assertEqual(calls, [("nightcord", False)], label)
                self.assertEqual(actual, expected, label)

        # 软链元数据绝不跟随，必须退回老路。
        target = self.root / "elsewhere.meta.json"
        target.write_text(json.dumps(valid_meta), encoding="utf-8")
        self.meta_path().unlink()
        self.meta_path().symlink_to(target)
        calls, patched = self._assert_fallback_used()
        with patched:
            actual = self.service.status("nightcord")
        self.assertEqual(calls, [("nightcord", False)])
        self.assertEqual(actual, expected)

    def test_fallback_when_meta_revision_mismatches_world_json(self):
        world = self.created()
        rev1_meta = self.meta_path().read_bytes()
        world.state.scheduler.advance_by(10)
        world.close()  # revision 2 on disk
        expected = self.service.status("nightcord")
        self.assertEqual(expected["revision"], 2)

        # (a) 旧版 meta 配新版 world.json
        self.meta_path().write_bytes(rev1_meta)
        calls, patched = self._assert_fallback_used()
        with patched:
            actual = self.service.status("nightcord")
        self.assertEqual(calls, [("nightcord", False)])
        self.assertEqual(actual, expected)

        # (b) 就算重算了 meta_sha256，只要 revision 跟 world.json 头部对不上也必须退回老路
        tampered = json.loads(rev1_meta.decode("utf-8"))
        tampered["world_bytes"] = self.archive_path().stat().st_size
        tampered["revision"] = 99
        self.meta_path().write_text(
            json.dumps(_recompute_meta_sha256(tampered)), encoding="utf-8"
        )
        calls, patched = self._assert_fallback_used()
        with patched:
            actual = self.service.status("nightcord")
        self.assertEqual(calls, [("nightcord", False)])
        self.assertEqual(actual, expected)

    def test_fallback_when_world_json_replaced_with_same_size_different_content(self):
        world = self.created()
        world.close()
        original = self.archive_path().read_bytes()
        original_clock = self.archive_json()["clock"].encode("utf-8")
        self.assertTrue(original_clock.endswith(b"23:50:00"), original_clock)
        shifted_clock = original_clock[:-8] + b"23:51:00"

        # (a) 等长合法 world.json：只把 clock 改 1 分钟，字节数完全一致
        shifted = original.replace(original_clock, shifted_clock)
        self.assertEqual(len(shifted), len(original))
        self.assertNotEqual(shifted, original)
        self.archive_path().write_bytes(shifted)

        calls, patched = self._assert_fallback_used()
        with patched:
            actual = self.service.status("nightcord")
        self.assertEqual(calls, [("nightcord", False)])
        self.assertIsNone(actual["error"])
        self.assertEqual(actual["clock"], shifted_clock.decode("utf-8"))

        # (b) 等长垃圾字节替换 world.json
        self.archive_path().write_bytes(b"X" * len(original))
        calls, patched = self._assert_fallback_used()
        with patched:
            corrupt = self.service.status("nightcord")
        self.assertEqual(calls, [("nightcord", False)])
        self.assertIsNotNone(corrupt["error"])
        self.assertIn("ArchiveCorrupt", corrupt["error"])

        # (c) 用另一个等长名字世界的 world.json 换掉：长度相同但 world_id/内容不同
        other = self.created("otherword")
        other.close()
        other_bytes = self.archive_path("otherword").read_bytes()
        self.assertEqual(len(other_bytes), len(original))
        self.archive_path().write_bytes(other_bytes)
        calls, patched = self._assert_fallback_used()
        with patched:
            swapped = self.service.status("nightcord")
        self.assertEqual(calls, [("nightcord", False)])
        self.assertIsNotNone(swapped["error"])
        self.assertIn("身份对不上", swapped["error"])

    def test_fallback_when_large_world_json_modified_in_middle_with_same_size(self):
        world = self.created()
        # > 512 KiB，走五段抽样哈希而不是全量哈希；改精确中点 1 字节且保持总长度和首尾不变。
        world.state.metadata["bulk_padding"] = "A" * (600 * 1024)
        world.close()

        original = bytearray(self.archive_path().read_bytes())
        mid = len(original) // 2
        self.assertEqual(original[mid : mid + 1], b"A")
        original[mid : mid + 1] = b"B"
        self.archive_path().write_bytes(bytes(original))

        calls, patched = self._assert_fallback_used()
        with patched:
            actual = self.service.status("nightcord")
        self.assertEqual(calls, [("nightcord", False)])
        self.assertIsNone(actual["error"])
        self.assertEqual(actual["revision"], 2)

    def test_world_json_missing_with_orphan_meta_reports_not_found(self):
        world = self.created()
        world.close()
        self.assertTrue(self.meta_path().is_file())
        self.archive_path().unlink()

        report = self.service.status("nightcord")
        self.assertEqual(report["error"], "世界 'nightcord' 还没有存档")
        self.assertIsNone(report["revision"])

    def test_mutated_archive_state_skips_meta_invalidates_old_and_matches_load_error(self):
        world = self.created()
        state = world.state
        world.close()
        self.assertTrue(self.meta_path().is_file())

        # (a) 捕获后篡改 state.session_id：save 照常成功，不发布新 meta 且旧 meta 失效，
        #     load_status() 与 load(history=False) 报完全相同的 ArchiveError。
        mutated_session = WorldArchive.capture("nightcord", state, revision=2)
        mutated_session.state["session_id"] = "s2-tampered"
        result = self.store.save(mutated_session)
        self.assertEqual(result.revision, 2)
        self.assertEqual(result.residue, ())
        self.assertFalse(self.meta_path().exists())

        with self.assertRaises(ArchiveError) as slow_ctx:
            self.store.load("nightcord", history=False)
        with self.assertRaises(ArchiveError) as fast_ctx:
            self.store.load_status("nightcord")
        self.assertEqual(str(fast_ctx.exception), str(slow_ctx.exception))
        self.assertEqual(
            self.service.status("nightcord")["error"],
            f"ArchiveError: {slow_ctx.exception}",
        )

        # (b) 大文件同 revision / 同 saved_at / 等长 session_id 篡改：
        #     若不失效旧 meta，旧 meta 的抽样指纹与前缀可能仍对得上。
        world2 = self.created("largeworld")
        world2.state.metadata["bulk_padding"] = "P" * (600 * 1024)
        world2.checkpoint()
        large_state = world2.state
        world2.close()
        self.assertTrue(self.meta_path("largeworld").is_file())

        baseline = self.store.load("largeworld", history=False)
        orig_sid = baseline.session_id
        alt_sid = orig_sid[:-1] + ("0" if orig_sid[-1] != "0" else "1")
        same_rev = WorldArchive.capture(
            "largeworld",
            large_state,
            revision=baseline.revision,
            saved_at=baseline.saved_at,
        )
        same_rev.state["session_id"] = alt_sid
        self.store.save(same_rev)
        self.assertFalse(self.meta_path("largeworld").exists())

        with self.assertRaises(ArchiveError) as slow_large:
            self.store.load("largeworld", history=False)
        with self.assertRaises(ArchiveError) as fast_large:
            self.store.load_status("largeworld")
        self.assertEqual(str(fast_large.exception), str(slow_large.exception))

        # (c) 其它交叉校验失败（状态时钟不一致、活动段序号断层）同样不发布 meta，
        #     且快路径与老路径报错一致。
        for label, mutate in (
            (
                "clock_mismatch",
                lambda a: a.state["world_state"].__setitem__("clock", "2099-01-01T00:00:00"),
            ),
            (
                "active_sequence_mismatch",
                lambda a: a.state["events"].__setitem__(
                    "events",
                    [{"sequence": 999, "occurred_at": a.clock.isoformat()}],
                ),
            ),
        ):
            with self.subTest(case=label):
                clean = WorldArchive.capture("nightcord", state, revision=3)
                self.store.save(clean)
                self.assertTrue(self.meta_path().is_file())

                broken = WorldArchive.capture("nightcord", state, revision=4)
                mutate(broken)
                self.store.save(broken)
                self.assertFalse(self.meta_path().exists())

                with self.assertRaises(ArchiveError) as slow_err:
                    self.store.load("nightcord", history=False)
                with self.assertRaises(ArchiveError) as fast_err:
                    self.store.load_status("nightcord")
                self.assertEqual(str(fast_err.exception), str(slow_err.exception))

    def test_inconsistent_archive_with_meta_unlink_failure_preserves_equivalence(self):
        # 奏第二轮 P2 反例：~700 KB 有效档，保持 revision / saved_at / 长度不变，
        # 在抽样间隙篡改 state["session_id"] 并注入删除旧 meta 失败。
        world = self.created("largegap")
        # 260 KiB 在 metadata（session_id 之前）、440 KiB 在 world_state.metadata（之后），
        # 使 state["session_id"] 落入第 2/3 抽样窗口之间的未抽样间隙。
        world.state.metadata["bulk_padding"] = "P" * (260 * 1024)
        world.state.world_state.metadata["bulk_padding"] = "Q" * (440 * 1024)
        world.checkpoint()
        large_state = world.state
        world.close()

        meta_file = self.meta_path("largegap")
        archive_file = self.archive_path("largegap")
        self.assertTrue(meta_file.is_file())
        baseline_bytes = archive_file.read_bytes()
        self.assertGreater(len(baseline_bytes), 680 * 1024)

        baseline = self.store.load("largegap", history=False)
        orig_sid = baseline.session_id
        alt_sid = orig_sid[:-1] + ("0" if orig_sid[-1] != "0" else "1")
        same_rev = WorldArchive.capture(
            "largegap",
            large_state,
            revision=baseline.revision,
            saved_at=baseline.saved_at,
        )
        same_rev.state["session_id"] = alt_sid

        # 确认这次篡改确实落在抽样间隙：字节长度与抽样指纹与基线完全相同。
        mutated_bytes = json.dumps(
            same_rev._envelope(same_rev.state),
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")
        self.assertEqual(len(mutated_bytes), len(baseline_bytes))
        self.assertNotEqual(mutated_bytes, baseline_bytes)
        self.assertEqual(
            store_mod._sample_file_sha256(io.BytesIO(mutated_bytes), len(mutated_bytes)),
            store_mod._sample_file_sha256(io.BytesIO(baseline_bytes), len(baseline_bytes)),
        )

        real_unlink = os.unlink

        def fail_meta_unlink(path, *args, **kwargs):
            if Path(path) == meta_file:
                raise PermissionError("injected permission denied on meta unlink")
            return real_unlink(path, *args, **kwargs)

        with patch.object(store_mod.os, "unlink", side_effect=fail_meta_unlink):
            with self.assertRaises(StorageError) as save_err:
                self.store.save(same_rev)

        self.assertEqual(save_err.exception.residue, ())
        self.assertEqual(self.store.residue("largegap"), ())
        # 旧主存档必须保留，快慢路径都读回原有效存档的 orig_sid，等价不分裂。
        self.assertEqual(archive_file.read_bytes(), baseline_bytes)
        self.assertTrue(meta_file.is_file())
        slow = self.store.load("largegap", history=False)
        with patch.object(
            FileWorldStore,
            "load",
            side_effect=AssertionError("fast path should remain valid for untouched archive"),
        ):
            fast = self.store.load_status("largegap")
        self.assertEqual(slow.session_id, orig_sid)
        self.assertEqual(fast.session_id, slow.session_id)
        self.assertEqual(fast.revision, slow.revision)
        report = self.service.status("largegap")
        self.assertIsNone(report["error"])
        self.assertEqual(report["session_id"], orig_sid)

        # (b) 删除旧 meta 允许成功时，unlink 必须先于 replace world.json 完成，
        #     不存在「旧 meta + 不一致新 world.json」同盘窗口；之后快慢路径抛相同 ArchiveError。
        order = []
        real_replace = os.replace

        def spy_unlink(path, *args, **kwargs):
            if Path(path) == meta_file:
                order.append("unlink_meta")
            return real_unlink(path, *args, **kwargs)

        def spy_replace(src, dst):
            if Path(dst) == archive_file:
                order.append("replace_world")
            return real_replace(src, dst)

        with patch.object(store_mod.os, "unlink", side_effect=spy_unlink), patch.object(
            store_mod.os, "replace", side_effect=spy_replace
        ):
            self.store.save(same_rev)

        self.assertEqual(order, ["unlink_meta", "replace_world"])
        self.assertFalse(meta_file.exists())
        with self.assertRaises(ArchiveError) as slow_err:
            self.store.load("largegap", history=False)
        with self.assertRaises(ArchiveError) as fast_err:
            self.store.load_status("largegap")
        self.assertEqual(str(fast_err.exception), str(slow_err.exception))

    def test_same_header_unsampled_status_change_invalidates_meta_before_replace(self):
        # 即使新 archive 自身完全合法，只要同 revision / 同 saved_at / 同字节数且
        # 状态摘要字段（time_events）改动落在抽样间隙，也必须在 replace 前先失效旧 meta。
        world = self.created("gapvalid")
        world.runtime.set_quiet_time_events(False)
        world.state.metadata["bulk_padding"] = "P" * (260 * 1024)
        world.state.world_state.metadata["bulk_padding"] = "Q" * (440 * 1024)
        world.checkpoint()
        base_state = world.state
        world.close()

        meta_file = self.meta_path("gapvalid")
        archive_file = self.archive_path("gapvalid")
        baseline_bytes = archive_file.read_bytes()
        baseline = self.store.load("gapvalid", history=False)
        orig_wall = baseline.state["time_events"]["records"][0]["at_wall"]
        alt_wall = orig_wall[:-1] + ("0" if orig_wall[-1] != "0" else "1")

        updated = WorldArchive.capture(
            "gapvalid",
            base_state,
            revision=baseline.revision,
            saved_at=baseline.saved_at,
        )
        updated.state["time_events"]["records"][0]["at_wall"] = alt_wall
        updated_bytes = json.dumps(
            updated._envelope(updated.state),
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")
        self.assertEqual(len(updated_bytes), len(baseline_bytes))
        self.assertNotEqual(updated_bytes, baseline_bytes)
        self.assertEqual(
            store_mod._sample_file_sha256(io.BytesIO(updated_bytes), len(updated_bytes)),
            store_mod._sample_file_sha256(io.BytesIO(baseline_bytes), len(baseline_bytes)),
        )

        # (a) 删旧 meta 失败：拒绝替换主存档，保留旧 world.json，快慢路径同为 orig_wall。
        real_unlink = os.unlink

        def fail_meta_unlink(path, *args, **kwargs):
            if Path(path) == meta_file:
                raise PermissionError("injected permission denied on meta unlink")
            return real_unlink(path, *args, **kwargs)

        with patch.object(store_mod.os, "unlink", side_effect=fail_meta_unlink):
            with self.assertRaises(StorageError):
                self.store.save(updated)

        self.assertEqual(archive_file.read_bytes(), baseline_bytes)
        self.assertEqual(
            self.store.load_status("gapvalid").time_events["records"][0]["at_wall"],
            orig_wall,
        )
        self.assertEqual(
            self.store.load("gapvalid", history=False).state["time_events"]["records"][0]["at_wall"],
            orig_wall,
        )

        # (b) 删旧 meta 成功但后续写新 meta 失败：主存档已耐久，save() 仍成功，
        #     旧 meta 已先失效，load_status() 退回老路返回 alt_wall。
        real_replace = os.replace

        def fail_meta_replace(src, dst):
            if Path(dst) == meta_file:
                raise OSError("disk full on meta replace")
            return real_replace(src, dst)

        with patch.object(store_mod.os, "replace", side_effect=fail_meta_replace):
            result = self.store.save(updated)

        self.assertEqual(result.revision, baseline.revision)
        self.assertEqual(result.residue, ())
        self.assertFalse(meta_file.exists())
        calls, patched = self._assert_fallback_used()
        with patched:
            status = self.store.load_status("gapvalid")
        self.assertEqual(calls, [("gapvalid", False)])
        self.assertEqual(status.time_events["records"][0]["at_wall"], alt_wall)

    def test_conflict_check_compares_segments_by_content_not_container_type(self):
        # segments 用 list 而不是 tuple 时，序列化结果完全一样；冲突判定不能因为
        # () != [] 就判「不冲突」而留下能误放行的旧 meta。
        world = self.created("seglist")
        world.runtime.set_quiet_time_events(False)
        world.state.metadata["bulk_padding"] = "P" * (260 * 1024)
        world.state.world_state.metadata["bulk_padding"] = "Q" * (440 * 1024)
        world.checkpoint()
        base_state = world.state
        world.close()

        meta_file = self.meta_path("seglist")
        baseline = self.store.load("seglist", history=False)
        orig_wall = baseline.state["time_events"]["records"][0]["at_wall"]
        alt_wall = orig_wall[:-1] + ("0" if orig_wall[-1] != "0" else "1")

        captured = WorldArchive.capture(
            "seglist",
            base_state,
            revision=baseline.revision,
            saved_at=baseline.saved_at,
        )
        captured.state["time_events"]["records"][0]["at_wall"] = alt_wall
        updated = dataclasses.replace(captured, segments=list(captured.segments))
        self.assertIsInstance(updated.segments, list)

        real_replace = os.replace

        def fail_meta_replace(src, dst):
            if Path(dst) == meta_file:
                raise OSError("disk full on meta replace")
            return real_replace(src, dst)

        with patch.object(store_mod.os, "replace", side_effect=fail_meta_replace):
            self.store.save(updated)

        self.assertFalse(meta_file.exists())
        self.assertEqual(
            self.store.load_status("seglist").time_events["records"][0]["at_wall"],
            alt_wall,
        )
        self.assertEqual(
            self.store.load("seglist", history=False).state["time_events"]["records"][0]["at_wall"],
            alt_wall,
        )

    # ── 5. 回滚兼容 ─────────────────────────────────────────────────────
    def test_world_json_format_is_unchanged_for_old_image_rollback(self):
        world = self.sealed_world()
        world.close()
        loaded = self.store.load("nightcord", history=False)
        expected_bytes = json.dumps(
            loaded.to_dict(), ensure_ascii=False, sort_keys=True, allow_nan=False
        ).encode("utf-8")
        self.assertEqual(self.archive_path().read_bytes(), expected_bytes)
        self.assertEqual(
            set(self.archive_json().keys()),
            {
                "version",
                "world_id",
                "session_id",
                "revision",
                "clock",
                "saved_at",
                "state",
                "segments",
            },
        )


if __name__ == "__main__":
    unittest.main()
