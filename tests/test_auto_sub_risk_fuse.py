# -*- coding: utf-8 -*-
"""风控熔断测试：同一计划小时内被 "payment was not approved" 拦满 N 次就占掉整点。

背景（2026-12-06）：支付出口被 OpenAI 标记（confirm 返回 blocked），调度器在
计划小时内每 15 分钟重试一轮、每轮最多 3 个候选且没有上限，一个整点最多
12 次真实提交全喂给风控，换号换卡都没用。

需求：
  - 同一小时内第 N 次 not approved 后停止本轮并占掉整点，不再重试
  - 次数跨轮累计（15 分钟后的重试轮接着数），跨小时归零
  - 发卡行拒付（card was declined）不计入；force 手动触发不熔断
  - 上限设为 0 关闭熔断
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config.auto_subscribe as cfg  # noqa: E402
from core import auto_subscribe_scheduler as sched  # noqa: E402

AT_18 = dt.datetime(2026, 12, 6, 18, 2)
SLOT_18 = "2026-12-06T18"
BLOCKED = ("支付会话失败（卡 537872713****7840）："
           "提交后页面报错：payment was not approved")
DECLINED = "支付会话失败（卡 537872713****7840）：提交后页面报错：Your card was declined"
ENV_FAIL = {"ok": False, "error": "拿不到 EG 出口，无法保证结算国家一致"}
OK = {"ok": True, "message": "支付完成", "session_id": "s1"}
IDS = (284, 285, 286, 288)


class _Meta:
    """storage_meta 内存替身：get/set_meta 都走这里。"""

    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


@contextlib.contextmanager
def _patch_meta(meta: _Meta):
    with patch("core.db.get_meta", side_effect=lambda k: meta.get(k)), \
         patch("core.db.set_meta", side_effect=lambda k, v: meta.set(k, v)):
        yield


def _run(meta: _Meta, calls: list, outcomes: dict, at: dt.datetime, *, force: bool = False):
    """跑一次 run_once；outcomes 是账号 id -> start_subscription 的返回值。"""
    def fake_start(acc_id, *, exclude_card_tail=""):
        calls.append(acc_id)
        return outcomes.get(acc_id, ENV_FAIL)

    with _patch_meta(meta), \
         patch.object(sched, "is_enabled", return_value=True), \
         patch.object(sched, "_now_sgt", return_value=at), \
         patch.object(sched, "_busy", return_value=""), \
         patch.object(sched, "find_candidates",
                      return_value=[{"id": i, "email": "x@t"} for i in IDS]), \
         patch.object(sched, "start_subscription", side_effect=fake_start), \
         patch("core.team_checkout_service.reclaim_stale_promo_codes",
               return_value={"count": 0}), \
         patch("core.team_checkout_service.get_promo_stats",
               return_value={"unused": 5}):
        return sched.run_once(force=force)


class RiskBlockHintTest(unittest.TestCase):
    def test_matches_openai_risk_text(self):
        self.assertTrue(sched._is_risk_block(BLOCKED))
        self.assertTrue(sched._is_risk_block("提交后页面报错：付款未获批准"))

    def test_issuer_decline_and_other_failures_do_not_match(self):
        self.assertFalse(sched._is_risk_block(DECLINED))
        self.assertFalse(sched._is_risk_block(ENV_FAIL["error"]))
        self.assertFalse(sched._is_risk_block(""))
        self.assertFalse(sched._is_risk_block(None))


class RiskBlockFuseTest(unittest.TestCase):
    def test_first_block_counts_and_continues(self):
        meta = _Meta()
        calls = []
        res = _run(meta, calls, {284: {"ok": False, "error": BLOCKED}, 285: OK}, AT_18)
        self.assertTrue(res["ok"])
        self.assertEqual(calls, [284, 285], "第一次被拦只计数，照常换下一个候选")
        self.assertEqual(json.loads(meta.get(sched._RISK_BLOCK_KEY)),
                         {"slot": SLOT_18, "count": 1})
        self.assertNotIn("fused", res)

    def test_second_block_in_hour_fuses_and_takes_the_slot(self):
        meta = _Meta()
        calls = []
        res = _run(meta, calls, {284: {"ok": False, "error": BLOCKED},
                                 285: {"ok": False, "error": BLOCKED},
                                 286: OK}, AT_18)
        self.assertEqual(calls, [284, 285], "第二次被拦后不该再提交第 3 个候选")
        self.assertFalse(res["ok"])
        self.assertTrue(res["fused"])
        self.assertEqual(res["risk_blocks"], 2)
        self.assertEqual(meta.get(sched._DONE_SLOT_KEY), SLOT_18, "熔断后占掉整点")

        # 同一小时里 15 分钟后调度线程再来：整点已占，一轮都不起
        later = []
        res2 = _run(meta, later, {286: OK}, AT_18 + dt.timedelta(minutes=20))
        self.assertEqual(later, [])
        self.assertFalse(res2["acted"])
        self.assertEqual(res2["reason"], "本整点已处理过")

    def test_count_carries_across_rounds_within_hour(self):
        meta = _Meta()
        calls = []
        # 第一轮：1 次被拦 + 2 次别的环境失败 → 连续 3 个失败放弃本轮，不占整点
        res = _run(meta, calls, {284: {"ok": False, "error": BLOCKED}}, AT_18)
        self.assertEqual(calls, [284, 285, 286])
        self.assertNotIn("fused", res)
        self.assertIsNone(meta.get(sched._DONE_SLOT_KEY))

        # 第二轮（重试间隔已过）：游标在 286 之后，从 288 起；再被拦一次 = 累计 2 → 熔断
        meta.set(sched._ATTEMPT_KEY, "0")
        calls2 = []
        res2 = _run(meta, calls2, {288: {"ok": False, "error": BLOCKED},
                                   284: OK}, AT_18 + dt.timedelta(minutes=16))
        self.assertEqual(calls2, [288], "累计到上限就该停，不该绕回去再试 284")
        self.assertTrue(res2["fused"])
        self.assertEqual(res2["risk_blocks"], 2)
        self.assertEqual(meta.get(sched._DONE_SLOT_KEY), SLOT_18)

    def test_count_resets_next_hour(self):
        meta = _Meta()
        meta.set(sched._RISK_BLOCK_KEY, json.dumps({"slot": SLOT_18, "count": 2}))
        at_20 = dt.datetime(2026, 12, 6, 20, 1)
        calls = []
        res = _run(meta, calls, {284: {"ok": False, "error": BLOCKED}, 285: OK}, at_20)
        self.assertEqual(calls, [284, 285], "新整点从头数，上小时的 2 次不带入")
        self.assertTrue(res["ok"])
        self.assertEqual(json.loads(meta.get(sched._RISK_BLOCK_KEY)),
                         {"slot": "2026-12-06T20", "count": 1})

    def test_issuer_decline_does_not_count(self):
        meta = _Meta()
        calls = []
        res = _run(meta, calls, {284: {"ok": False, "error": DECLINED},
                                 285: {"ok": False, "error": DECLINED},
                                 286: OK}, AT_18)
        self.assertEqual(calls, [284, 285, 286])
        self.assertTrue(res["ok"])
        self.assertIsNone(meta.get(sched._RISK_BLOCK_KEY), "发卡行拒付不该记进熔断")

    def test_limit_zero_disables_fuse(self):
        meta = _Meta()
        calls = []
        with patch.object(cfg, "AUTO_SUBSCRIBE_RISK_BLOCK_LIMIT", 0):
            res = _run(meta, calls, {284: {"ok": False, "error": BLOCKED},
                                     285: {"ok": False, "error": BLOCKED},
                                     286: {"ok": False, "error": BLOCKED},
                                     288: OK}, AT_18)
        # 关掉熔断回到老行为：3 次被拦仍按"连续 3 个环境失败"放弃本轮，但不占整点
        self.assertEqual(calls, [284, 285, 286])
        self.assertNotIn("fused", res)
        self.assertIsNone(meta.get(sched._DONE_SLOT_KEY))

    def test_force_run_is_not_fused(self):
        meta = _Meta()
        calls = []
        res = _run(meta, calls, {284: {"ok": False, "error": BLOCKED},
                                 285: {"ok": False, "error": BLOCKED},
                                 286: OK}, AT_18, force=True)
        self.assertEqual(calls, [284, 285, 286], "手动触发不受熔断约束")
        self.assertTrue(res["ok"])
        self.assertIsNone(meta.get(sched._RISK_BLOCK_KEY))

    def test_corrupt_meta_tolerated(self):
        meta = _Meta()
        meta.set(sched._RISK_BLOCK_KEY, "not json")
        with _patch_meta(meta):
            self.assertEqual(sched._risk_blocks(SLOT_18), 0)
            self.assertEqual(sched._note_risk_block(SLOT_18), 1)
        meta.set(sched._RISK_BLOCK_KEY, json.dumps(["bad", "shape"]))
        with _patch_meta(meta):
            self.assertEqual(sched._risk_blocks(SLOT_18), 0)

    def test_status_exposes_risk_blocks(self):
        meta = _Meta()
        meta.set(sched._RISK_BLOCK_KEY, json.dumps({"slot": SLOT_18, "count": 2}))
        with _patch_meta(meta), \
             patch.object(sched, "find_candidates", return_value=[]), \
             patch.object(sched, "card_usage", return_value={}), \
             patch.object(sched, "_now_sgt", return_value=AT_18):
            st = sched.status()
        self.assertEqual(st["risk_blocks"], 2)
        self.assertEqual(st["risk_block_limit"], 2)


if __name__ == "__main__":
    unittest.main()
