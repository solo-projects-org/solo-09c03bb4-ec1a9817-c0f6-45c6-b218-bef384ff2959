#!/usr/bin/env python3
"""核心口径单元测试（仅标准库 + app 包，不依赖 FastAPI）。

直接运行：
    python3 tests/unit_check.py
"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.analytics import build_statistics  # noqa: E402
from app.labels import (  # noqa: E402
    CRACK,
    MISSING,
    NO_CRACK,
    UNKNOWN,
    LabelValueError,
    merge_point,
    normalize_label,
)


def row(segment, point_id, oc, nc, il, cl, count=1, rev=1):
    return {
        "segment": segment, "point_id": point_id, "photo_count": count,
        "old_merged": oc, "new_merged": nc,
        "initial_merged": il, "current_merged": cl,
        "rev": rev, "updated_at": "2026-12-04 00:00:00",
    }


class TestMergeRule(unittest.TestCase):
    def test_any_crack_wins(self):
        self.assertEqual(merge_point([CRACK, NO_CRACK]), CRACK)
        self.assertEqual(merge_point([MISSING, CRACK, MISSING]), CRACK)
        self.assertEqual(merge_point([CRACK]), CRACK)

    def test_all_no_crack(self):
        self.assertEqual(merge_point([NO_CRACK, NO_CRACK]), NO_CRACK)
        self.assertEqual(merge_point([NO_CRACK]), NO_CRACK)

    def test_otherwise_unknown(self):
        self.assertEqual(merge_point([NO_CRACK, MISSING]), UNKNOWN)
        self.assertEqual(merge_point([MISSING, MISSING]), UNKNOWN)
        self.assertEqual(merge_point([MISSING]), UNKNOWN)
        self.assertEqual(merge_point([]), UNKNOWN)
        self.assertEqual(merge_point([NO_CRACK, MISSING, NO_CRACK]), UNKNOWN)


class TestNormalize(unittest.TestCase):
    def test_chinese_and_english(self):
        self.assertEqual(normalize_label("有裂缝"), CRACK)
        self.assertEqual(normalize_label("无裂缝"), NO_CRACK)
        self.assertEqual(normalize_label("缺报"), MISSING)
        self.assertEqual(normalize_label("crack"), CRACK)
        self.assertEqual(normalize_label("NO_CRACK"), NO_CRACK)
        self.assertEqual(normalize_label(" 无 "), NO_CRACK)
        self.assertEqual(normalize_label("1"), CRACK)
        self.assertEqual(normalize_label("0"), NO_CRACK)
        self.assertEqual(normalize_label("n/a"), MISSING)

    def test_invalid(self):
        for bad in ("", "胡说", "maybe", "yes please"):
            with self.assertRaises(LabelValueError):
                normalize_label(bad)
        with self.assertRaises(LabelValueError):
            normalize_label(None)


class TestSampleSegmentA(unittest.TestCase):
    """用样例数据改标/撤回后的点级归并结果，核对完整分解数字。"""

    ROWS = [
        row("G108-K12-K18", "A1", CRACK, CRACK, CRACK, CRACK, count=2),
        row("G108-K12-K18", "A2", NO_CRACK, NO_CRACK, NO_CRACK, NO_CRACK, count=2),
        row("G108-K12-K18", "A3", CRACK, NO_CRACK, CRACK, NO_CRACK),
        row("G108-K12-K18", "A4", CRACK, CRACK, NO_CRACK, CRACK, count=2),
        row("G108-K12-K18", "A5", NO_CRACK, CRACK, NO_CRACK, NO_CRACK, count=2),
        row("G108-K12-K18", "A6", NO_CRACK, NO_CRACK, CRACK, NO_CRACK, count=3),
        row("G108-K12-K18", "A7", UNKNOWN, UNKNOWN, UNKNOWN, UNKNOWN, count=2),
        row("G108-K12-K18", "A8", UNKNOWN, UNKNOWN, CRACK, CRACK),
        row("G108-K12-K18", "A9", CRACK, CRACK, CRACK, CRACK, count=2),
    ]

    def setUp(self):
        self.stats = build_statistics(self.ROWS, segment="G108-K12-K18", data_version=3)

    def test_counts(self):
        pc = self.stats["point_counts"]
        self.assertEqual((pc["total"], pc["included"], pc["excluded"]), (9, 7, 2))
        ub = self.stats["exclusion_breakdown"]["unknown_counts"]
        self.assertEqual(ub["old_prediction"], 2)  # A7,A8
        self.assertEqual(ub["new_prediction"], 2)
        self.assertEqual(ub["initial_label"], 1)   # A7
        self.assertEqual(ub["current_label"], 1)    # A7

    def test_matrix(self):
        m = self.stats["error_matrix"]
        self.assertEqual(m["old_vs_initial"]["misjudged"], 2)
        self.assertEqual(m["new_vs_initial"]["misjudged"], 4)
        self.assertEqual(m["old_vs_current"]["misjudged"], 1)
        self.assertEqual(m["new_vs_current"]["misjudged"], 1)
        # 混淆拆分核对
        self.assertEqual(m["old_vs_initial"]["false_crack"], 1)  # A4
        self.assertEqual(m["old_vs_initial"]["missed_crack"], 1)  # A6
        self.assertEqual(m["new_vs_current"]["false_crack"], 1)  # A5
        self.assertEqual(m["new_vs_current"]["missed_crack"], 0)

    def test_decomposition_orders(self):
        d = self.stats["decomposition"]
        self.assertEqual(d["total_delta"], -1)
        self.assertEqual(
            [s["delta"] for s in d["order_model_first"]], [0, 2, -3])
        self.assertEqual(
            [s["delta"] for s in d["order_label_first"]], [0, -1, 0])
        a = d["attribution"]
        self.assertEqual(a["model_effect_average"], 1.0)
        self.assertEqual(a["label_effect_average"], -2.0)
        self.assertEqual(a["model_effect_with_initial_labels"], 2)
        self.assertEqual(a["model_effect_with_current_labels"], 0)
        self.assertEqual(a["label_effect_with_old_model"], -1)
        self.assertEqual(a["label_effect_with_new_model"], -3)

    def test_intermediate_after_corrections(self):
        """更正后、撤回 P008 前：A5 现行归并为 crack。"""
        rows = [dict(r) for r in self.ROWS]
        for r in rows:
            if r["point_id"] == "A5":
                r["current_merged"] = CRACK
        s = build_statistics(rows, segment="X")
        m = s["error_matrix"]
        self.assertEqual(m["old_vs_current"]["misjudged"], 2)
        self.assertEqual(m["new_vs_current"]["misjudged"], 0)
        d = s["decomposition"]
        self.assertEqual([x["delta"] for x in d["order_model_first"]], [0, 2, -4])
        self.assertEqual([x["delta"] for x in d["order_label_first"]], [0, 0, -2])


class TestExclusionAndIdentity(unittest.TestCase):
    def test_any_unknown_excludes_point_from_all_cells(self):
        rows = [
            row("S", "P1", CRACK, CRACK, CRACK, CRACK),
            row("S", "P2", NO_CRACK, UNKNOWN, NO_CRACK, NO_CRACK),  # 新预测未知
            row("S", "P3", CRACK, CRACK, UNKNOWN, CRACK),  # 初审未知
        ]
        s = build_statistics(rows, segment="S")
        self.assertEqual(s["point_counts"]["included"], 1)
        self.assertEqual(s["point_counts"]["excluded"], 2)
        for cell in s["error_matrix"].values():
            self.assertEqual(cell["included_points"], 1)

    def test_random_identity_and_naive_counts(self):
        rng = random.Random(20261204)
        codes = [CRACK, NO_CRACK]
        for trial in range(200):
            n = rng.randint(1, 40)
            rows = [
                row("S", f"P{i}", rng.choice(codes), rng.choice(codes),
                    rng.choice(codes), rng.choice(codes))
                for i in range(n)
            ]
            s = build_statistics(rows, segment="S")
            m = s["error_matrix"]

            def naive(pk, lk):
                return sum(1 for r in rows if r[pk] != r[lk])

            self.assertEqual(m["old_vs_initial"]["misjudged"],
                             naive("old_merged", "initial_merged"))
            self.assertEqual(m["new_vs_initial"]["misjudged"],
                             naive("new_merged", "initial_merged"))
            self.assertEqual(m["old_vs_current"]["misjudged"],
                             naive("old_merged", "current_merged"))
            self.assertEqual(m["new_vs_current"]["misjudged"],
                             naive("new_merged", "current_merged"))
            d = s["decomposition"]
            deltas_m = [x["delta"] for x in d["order_model_first"]]
            deltas_l = [x["delta"] for x in d["order_label_first"]]
            self.assertEqual(sum(deltas_m), d["total_delta"])
            self.assertEqual(sum(deltas_l), d["total_delta"])
            a = d["attribution"]
            self.assertAlmostEqual(
                a["model_effect_average"] + a["label_effect_average"],
                d["total_delta"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
