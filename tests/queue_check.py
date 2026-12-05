#!/usr/bin/env python3
"""待复核队列口径与轮次状态机自测（仅标准库 + app 包，不依赖 FastAPI）。

直接对 SQLite 跑真实事务：导入 / 更正 / 撤回 / 清库 / 旧库回填 / 重开连接，
核对：
- 复核判定（最近一次改标必须是 correct 且结果为有/无裂缝；同值更正算；
  初审、撤回、更正为缺报不算）；
- 起始版号粘性（点内仍有待核照片就不重新起算，待核集合变化也不排队尾）；
- 全部复核后再次待核才按新版本重新起算；
- 整批失败不动名单、不推进版本；
- reset 清空名单；
- 旧库按已有改标记录回填，待核点以启用时版本起算，重启不重置。

用法：
    python3 tests/queue_check.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="queue-check-"))
os.environ["DB_PATH"] = str(_TMP / "queue.db")

from app import review_queue, services  # noqa: E402
from app.db import connect, init_db  # noqa: E402

SEG = "Q-ROAD-01"


def photo(code: str, point: str, *, initial="no_crack",
          old="no_crack", new="no_crack", segment=SEG) -> dict:
    return {
        "photo_code": code, "segment": segment, "point_id": point,
        "old_pred": old, "new_pred": new, "initial_label": initial,
    }


def order_ids(q: dict) -> list[tuple[str, int, list[str]]]:
    return [(p["point_id"], p["round_start_version"],
             list(p["pending_photo_codes"])) for p in q["points"]]


class QueueTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = connect()
        init_db(self.conn)
        review_queue.ensure_legacy_backfill(self.conn)
        services.reset_all(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def import_batch(self, photos: list[dict], name: str = "queue-test-batch"):
        return services.import_photos(
            self.conn, {"batch_name": name, "photos": photos})

    def correct(self, items: list[tuple[str, str]], note: str | None = None):
        return services.correct_labels(
            self.conn,
            [{"photo_code": c, "label": lbl} for c, lbl in items], note=note)

    def withdraw(self, codes: list[str], note: str | None = None):
        return services.withdraw_labels(self.conn, codes, note=note)

    def queue(self, segment: str | None = SEG):
        return services.get_review_queue(self.conn, segment)

    def version(self) -> int:
        return review_queue.current_version(self.conn)


class TestReviewCriterion(QueueTestBase):
    def test_fresh_import_all_pending_start_version_1(self):
        self.import_batch([
            photo("C1", "P1", initial="crack"),
            photo("C2", "P1"),
            photo("C3", "P2", initial="crack"),
        ])
        q = self.queue()
        self.assertEqual(q["data_version"], 1)
        self.assertEqual(q["read_tables"],
                         ["review_queue", "review_queue_photos",
                          "point_summary", "app_meta"])
        self.assertEqual(order_ids(q), [
            ("P1", 1, ["C1", "C2"]),
            ("P2", 1, ["C3"]),
        ])
        self.assertEqual(q["total_points"], 2)
        self.assertEqual(q["total_pending_photos"], 3)

    def test_same_value_correction_counts_as_review(self):
        # C1 初审/现行都是“有裂缝”，再发一条同值更正：标签没变也算复核
        self.import_batch([photo("C1", "P1", initial="crack")])
        resp = self.correct([("C1", "有裂缝")])
        self.assertEqual(resp["changed_count"], 0)
        q = self.queue()
        self.assertEqual(q["points"], [])  # P1 全部复核 -> 出队
        self.assertEqual(q["total_pending_photos"], 0)

    def test_correction_to_missing_is_not_review(self):
        self.import_batch([photo("C1", "P1", initial="no_crack")])
        self.correct([("C1", "缺报")])
        q = self.queue()
        self.assertEqual(order_ids(q), [("P1", 1, ["C1"])])
        # 之后更正为确定标签 -> 才算复核，点出队
        self.correct([("C1", "无裂缝")])
        self.assertEqual(self.queue()["points"], [])

    def test_withdraw_does_not_count_and_reopens_round(self):
        self.import_batch([photo("C1", "P1", initial="crack")])
        self.correct([("C1", "无裂缝")])       # v2：复核完成，P1 出队
        self.assertEqual(self.queue()["points"], [])
        wd = self.withdraw(["C1"])            # v3：最近改标变成 withdraw
        self.assertEqual(wd["action"], "withdraw")
        q = self.queue()
        # 全新一轮：起始版号是撤回提交后的 v3，而不是最初的 v1
        self.assertEqual(order_ids(q), [("P1", 3, ["C1"])])

    def test_initial_label_alone_never_reviews(self):
        # 只导入、没有任何改标记录：即使初审标签确定也待核
        self.import_batch([photo("C1", "P1", initial="crack"),
                           photo("C2", "P2", initial="missing")])
        q = self.queue()
        self.assertEqual({p["point_id"] for p in q["points"]}, {"P1", "P2"})


class TestRoundStickyOrdering(QueueTestBase):
    def test_pending_set_change_keeps_start_version(self):
        self.import_batch([
            photo("C1", "P1", initial="crack"),
            photo("C2", "P1", initial="no_crack"),
        ])  # v1
        self.correct([("C1", "无裂缝")])      # v2：C1 复核，C2 仍待核
        q = self.queue()
        # P1 仍在队首，起始版号仍是 1（不是 v2），待核照片只剩 C2
        self.assertEqual(order_ids(q), [("P1", 1, ["C2"])])

    def test_order_by_start_version_then_point_id(self):
        # 第一批：P1/P2 同在 v1 起算
        self.import_batch([
            photo("C1", "P1"), photo("C2", "P2"),
            photo("C3", "P3"),
        ])  # v1
        # 把 P1 唯一照片同值更正掉（v2），再撤回（v3）-> P1 以 v3 重新起算
        self.correct([("C1", "无裂缝")])      # v2
        self.withdraw(["C1"])                 # v3
        # 第二批导入新点 P4（v4）
        self.import_batch([photo("C4", "P4")], name="batch-2")  # v4
        q = self.queue()
        # v1 组按点位号 P2,P3（P1 已在 v2 清空、v3 撤回重开）；
        # 然后是 v3 重开的 P1；最后是 v4 第二批新点 P4
        self.assertEqual(order_ids(q), [
            ("P2", 1, ["C2"]),
            ("P3", 1, ["C3"]),
            ("P1", 3, ["C1"]),
            ("P4", 4, ["C4"]),
        ])

    def test_old_point_stays_ahead_when_newer_rounds_exist(self):
        # 养护员场景：最久积压的点一直有照片待核，后续新点更晚起算
        self.import_batch([photo("OLD", "A1")])          # v1
        self.correct([("OLD", "无裂缝")])                 # v2 清空 A1
        self.withdraw(["OLD"])                            # v3 A1 重开（晚）
        self.import_batch([photo("NEW1", "B1")])          # v4 新点
        self.import_batch([photo("NEW2", "B2")])          # v5 新点
        # A1 在 v3 重新起算，仍早于 v4/v5 的新点，故排在 B1/B2 前
        q = self.queue()
        self.assertEqual([p["point_id"] for p in q["points"]],
                         ["A1", "B1", "B2"])
        self.assertEqual([p["round_start_version"] for p in q["points"]],
                         [3, 4, 5])

    def test_new_photo_into_queued_point_keeps_start(self):
        # 待核照片“换了/多了”（向仍在排队的点导入新照片）也不能重新起算
        self.import_batch([photo("C1", "P1")])              # v1：P1 [C1]
        self.import_batch([photo("C2", "P1")], name="add")  # v2：同点新增照片
        q = self.queue()
        self.assertEqual(order_ids(q), [("P1", 1, ["C1", "C2"])])

    def test_reimport_after_full_clear_starts_new_round(self):
        # 点全部复核出队后，再向同一点导入新照片 -> 新一轮按当时版本起算
        self.import_batch([photo("C1", "P1", initial="crack")])  # v1
        self.correct([("C1", "有裂缝")])                         # v2 同值复核 -> 出队
        self.assertEqual(self.queue()["points"], [])
        self.import_batch([photo("C2", "P1")], name="reopen")    # v3 新照片
        self.assertEqual(order_ids(self.queue()), [("P1", 3, ["C2"])])

    def test_segment_filter_and_unknown_segment_404(self):
        self.import_batch([photo("C1", "P1", segment="S1")])
        self.import_batch([photo("D1", "Q1", segment="S2")], name="b2")
        q1 = self.queue("S1")
        self.assertEqual([p["point_id"] for p in q1["points"]], ["P1"])
        q2 = self.queue("S2")
        self.assertEqual([p["point_id"] for p in q2["points"]], ["Q1"])
        allq = services.get_review_queue(self.conn, None)
        self.assertEqual(len(allq["points"]), 2)
        with self.assertRaises(services.ServiceError) as ctx:
            services.get_review_queue(self.conn, "NO-SUCH-SEGMENT")
        self.assertEqual(ctx.exception.status_code, 404)
        # 存在但全部复核完的路段：200 空名单，不是 404
        self.correct([("C1", "无裂缝")])
        empty = self.queue("S1")
        self.assertEqual(empty["points"], [])


class TestBatchAtomicityAndReset(QueueTestBase):
    def test_failed_batch_leaves_list_and_version_untouched(self):
        self.import_batch([photo("C1", "P1"), photo("C2", "P2")])  # v1
        before = self.queue()
        with self.assertRaises(services.ServiceError) as ctx:
            self.correct([("C1", "无裂缝"), ("GHOST", "有裂缝")])
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.version(), 1)
        after = self.queue()
        self.assertEqual(order_ids(after), order_ids(before))
        # 失败批次不留改标流水
        n = self.conn.execute("SELECT COUNT(*) AS c FROM label_edits").fetchone()["c"]
        self.assertEqual(n, 0)

    def test_invalid_label_batch_rolls_back(self):
        self.import_batch([photo("C1", "P1")])
        with self.assertRaises(services.ServiceError):
            self.correct([("C1", "证据确凿")])
        self.assertEqual(self.version(), 1)
        self.assertEqual(order_ids(self.queue()), [("P1", 1, ["C1"])])

    def test_reset_clears_queue_list(self):
        self.import_batch([photo("C1", "P1"), photo("C2", "P2")])
        self.assertEqual(len(self.queue()["points"]), 2)
        result = services.reset_all(self.conn)
        self.assertTrue(result["review_queue_cleared"])
        self.assertEqual(self.version(), 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS c FROM review_queue").fetchone()["c"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS c FROM review_queue_photos").fetchone()["c"], 0)
        allq = services.get_review_queue(self.conn, None)
        self.assertEqual(allq["points"], [])

    def test_write_response_carries_queue_state(self):
        resp = self.import_batch([photo("C1", "P1")])
        self.assertEqual(resp["review_queue"]["data_version"], 1)
        self.assertEqual(resp["review_queue"]["points"][0]["pending_photo_codes"],
                         ["C1"])
        resp2 = self.correct([("C1", "无裂缝")])
        self.assertEqual(resp2["review_queue"]["points"][0]["in_queue"], False)


class TestLegacyBackfill(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = connect()
        init_db(self.conn)
        services.reset_all(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def _build_legacy_history(self) -> int:
        """用现有写接口造出“旧库”数据与改标流水，然后删掉新名单表/标记，
        模拟功能上线前的旧数据库。返回当时的 data_version。"""
        services.import_photos(self.conn, {"batch_name": "legacy", "photos": [
            photo("L1-E1", "L1", initial="crack"),
            photo("L1-E2", "L1", initial="crack"),
            photo("L2-E3", "L2", initial="no_crack"),
            photo("L3-E4", "L3", initial="crack"),
        ]})  # v1
        # L1-E1 更正为无裂缝 -> 已复核；L1-E2 无记录 -> 待核
        services.correct_labels(self.conn, [
            {"photo_code": "L1-E1", "label": "无裂缝"}])  # v2
        # L2-E3 更正为缺报 -> 最近 correct 但结果不确定 -> 仍待核
        services.correct_labels(self.conn, [
            {"photo_code": "L2-E3", "label": "缺报"}])  # v3
        # L3-E4 同值更正为有裂缝 -> 算复核，L3 应完全不出现在名单
        services.correct_labels(self.conn, [
            {"photo_code": "L3-E4", "label": "有裂缝"}])  # v4
        version = review_queue.current_version(self.conn)
        # 模拟旧库：移除新功能的物化表与回填标记（photos/label_edits 保留）
        self.conn.execute("DROP TABLE IF EXISTS review_queue_photos")
        self.conn.execute("DROP TABLE IF EXISTS review_queue")
        self.conn.execute(
            "DELETE FROM app_meta WHERE key = ?",
            (review_queue.BACKFILL_META_KEY,))
        return version

    def test_backfill_uses_enable_version_and_persists_across_restart(self):
        version = self._build_legacy_history()
        self.assertEqual(version, 4)

        # 模拟新代码启动：init_db 重建名单表 -> 一次性回填
        init_db(self.conn)
        info = review_queue.ensure_legacy_backfill(self.conn)
        self.assertTrue(info["backfilled"])
        self.assertEqual(info["enabled_data_version"], 4)

        q = services.get_review_queue(self.conn, SEG)
        self.assertEqual(order_ids(q), [
            ("L1", 4, ["L1-E2"]),   # 待核点以启用时版本 4 起算
            ("L2", 4, ["L2-E3"]),
        ])
        self.assertNotIn("L3", [p["point_id"] for p in q["points"]])

        # 再次调用（同一进程模拟重启后 lifespan 再跑）：标记已在，不重新回填
        again = review_queue.ensure_legacy_backfill(self.conn)
        self.assertFalse(again["backfilled"])

        # 真正重开连接（重启进程）：名单与起始版号持久化，不重置
        self.conn.close()
        conn2 = connect()
        try:
            init_db(conn2)
            review_queue.ensure_legacy_backfill(conn2)  # 不应改动
            restarted = services.get_review_queue(conn2, SEG)
            self.assertEqual(order_ids(restarted), [
                ("L1", 4, ["L1-E2"]),
                ("L2", 4, ["L2-E3"]),
            ])
            # 重启后来一笔新更正：L2-E3 改为无裂缝 -> L2 出队；
            # L1 仍有待核照片，起始版号必须仍是 4（不被重启/写操作重置）
            services.correct_labels(conn2, [
                {"photo_code": "L2-E3", "label": "无裂缝"}])  # v5
            after = services.get_review_queue(conn2, SEG)
            self.assertEqual(order_ids(after), [("L1", 4, ["L1-E2"])])
        finally:
            conn2.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
