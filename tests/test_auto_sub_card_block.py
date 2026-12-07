# -*- coding: utf-8 -*-
"""烧卡隔离测试：卡被 "payment was not approved" 拦过一次就不再参与选卡，到期放回。

背景（2026-12-06 复盘 11-19 以来的 161 次提交）：被拦过的卡此后 44 次重试
0 次成功，从没被拦过的卡 117 次过了 112 次；与账号、出口、登录方式无关。
低余额模式只在 5 张余额充足的卡里轮换，它们逐张烧掉后看起来像整条渠道被拦。

需求：
  - 提交后页面报 not approved → 这张卡进隔离名单；发卡行拒付不进
  - 隔离期内不参与选卡（_card_blacklist 合并），到期自动放回；天数设 0 永久
  - 同一张卡只记首次被拦时间，可回填历史时间（补录已烧的卡）
  - start_subscription 失败返回前和支付会话判失败处都会记（两处都幂等）
"""
from __future__ import annotations

import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config.auto_subscribe as cfg  # noqa: E402
from core import auto_subscribe_scheduler as sched  # noqa: E402

try:  # 仓库里是包；拷进容器 data/ 跑时是平级模块
    import tests.test_auto_sub_retry as _retry
except ImportError:  # pragma: no cover
    import test_auto_sub_retry as _retry

# 只要辅助件，不要把基类 TestCase 绑成本模块属性——否则它的用例会被重复收集
_Meta, _card, _patch_meta = _retry._Meta, _retry._card, _retry._patch_meta

MASK = "537872713****7840"
BLOCKED = "提交后页面报错：payment was not approved"
DECLINED = "提交后页面报错：Your card was declined"
DAY = 86400.0


class RecordCardBlockTest(unittest.TestCase):
    def test_risk_block_quarantines_once(self):
        meta = _Meta()
        t0 = time.time()
        with _patch_meta(meta), \
             patch.object(cfg, "AUTO_SUBSCRIBE_CARD_BLOCK_DAYS", 30.0):
            self.assertTrue(sched.record_card_block(MASK, BLOCKED, at=t0))
            self.assertEqual(sched.blocked_cards(now=t0 + 1), {"7840"})
            # 再记一次不改首次时间
            self.assertFalse(sched.record_card_block(MASK, BLOCKED, at=t0 + 500))
            self.assertEqual(sched.card_blocks(), {"7840": t0})

    def test_issuer_decline_and_other_texts_do_not_count(self):
        meta = _Meta()
        with _patch_meta(meta):
            self.assertFalse(sched.record_card_block(MASK, DECLINED))
            self.assertFalse(sched.record_card_block(MASK, "拿不到 EG 出口"))
            self.assertFalse(sched.record_card_block(MASK, "优惠码在确认支付时被拒"))
            self.assertEqual(sched.card_blocks(), {})

    def test_blank_card_ignored(self):
        meta = _Meta()
        with _patch_meta(meta):
            self.assertFalse(sched.record_card_block("", BLOCKED))
            self.assertFalse(sched.record_card_block(None, BLOCKED))
            self.assertEqual(sched.card_blocks(), {})

    def test_expires_after_days(self):
        meta = _Meta()
        t0 = 1_000_000.0
        with _patch_meta(meta), \
             patch.object(cfg, "AUTO_SUBSCRIBE_CARD_BLOCK_DAYS", 30.0):
            sched.record_card_block(MASK, BLOCKED, at=t0)
            self.assertEqual(sched.blocked_cards(now=t0 + 29 * DAY), {"7840"})
            self.assertEqual(sched.blocked_cards(now=t0 + 30 * DAY), set(),
                             "满 30 天自动放回")
            self.assertEqual(sched.card_blocks(), {"7840": t0}, "记录本身留着")

    def test_zero_days_is_permanent(self):
        meta = _Meta()
        t0 = 1_000_000.0
        with _patch_meta(meta), \
             patch.object(cfg, "AUTO_SUBSCRIBE_CARD_BLOCK_DAYS", 0):
            sched.record_card_block(MASK, BLOCKED, at=t0)
            self.assertEqual(sched.blocked_cards(now=t0 + 400 * DAY), {"7840"})

    def test_corrupt_timestamp_stays_blocked(self):
        meta = _Meta()
        meta.set(sched._CARD_BLOCKS_KEY, '{"7840": "not-a-number"}')
        with _patch_meta(meta):
            self.assertEqual(sched.blocked_cards(), {"7840"}, "时间坏了宁可不用")

    def test_corrupt_meta_tolerated(self):
        meta = _Meta()
        meta.set(sched._CARD_BLOCKS_KEY, "not json")
        with _patch_meta(meta):
            self.assertEqual(sched.blocked_cards(), set())
            self.assertEqual(sched.card_blocks(), {})

    def test_merged_into_card_blacklist(self):
        meta = _Meta()
        t0 = time.time()
        with _patch_meta(meta), \
             patch.object(cfg, "AUTO_SUBSCRIBE_CARD_BLOCK_DAYS", 30.0), \
             patch.object(sched, "_cfg",
                          side_effect=lambda k, d=None: "5931,8361"
                          if k == "AUTO_SUBSCRIBE_CARD_BLACKLIST" else d):
            sched.record_card_block(MASK, BLOCKED, at=t0)
            self.assertEqual(sched._card_blacklist(), {"5931", "8361", "7840"})

    def test_status_exposes_blocked_cards(self):
        meta = _Meta()
        t0 = time.time()
        with _patch_meta(meta), \
             patch.object(cfg, "AUTO_SUBSCRIBE_CARD_BLOCK_DAYS", 30.0), \
             patch.object(sched, "find_candidates", return_value=[]), \
             patch.object(sched, "card_usage", return_value={}):
            sched.record_card_block(MASK, BLOCKED, at=t0)
            st = sched.status()
        self.assertEqual(st["card_blocked"], ["7840"])
        self.assertEqual(st["card_block_days"], 30.0)
        self.assertIn("7840", st["card_blacklist"], "卡池页读的是合并后的黑名单")


class StartSubscriptionBlocksCardTest(unittest.TestCase):
    """支付会话以 not approved 收场 → 卡被隔离，下一次选卡不再选它。"""

    def _failed_session(self):
        from core.vcc_pay_session import ST_FAILED
        return types.SimpleNamespace(sid="s1", state=ST_FAILED, gate_error="",
                                     message=BLOCKED)

    def test_failed_session_quarantines_card(self):
        helper = _retry.StartSubscriptionExcludeCardTest()
        res, chosen = helper._run_start(cards=[_card("7840", 30.0)],
                                        acct_bal=50.0, exclude_tail="",
                                        session=self._failed_session())
        self.assertFalse(res["ok"])
        self.assertEqual(chosen, ["cid-7840"])
        self.assertIn("7840", helper.meta.get(sched._CARD_BLOCKS_KEY))
        with _patch_meta(helper.meta):
            self.assertEqual(sched.blocked_cards(), {"7840"})

    def test_issuer_decline_session_does_not_quarantine(self):
        from core.vcc_pay_session import ST_FAILED
        helper = _retry.StartSubscriptionExcludeCardTest()
        res, _ = helper._run_start(
            cards=[_card("7840", 30.0)], acct_bal=50.0, exclude_tail="",
            session=types.SimpleNamespace(sid="s1", state=ST_FAILED, gate_error="",
                                          message=DECLINED))
        self.assertFalse(res["ok"])
        self.assertIsNone(helper.meta.get(sched._CARD_BLOCKS_KEY))

    def test_blocked_card_is_not_picked_next_time(self):
        helper = _retry.StartSubscriptionExcludeCardTest()
        res, _ = helper._run_start(cards=[_card("7840", 30.0), _card("2222", 30.0)],
                                   acct_bal=50.0, exclude_tail="",
                                   session=self._failed_session())
        self.assertFalse(res["ok"])
        # 第一轮随机选中并被拦的那张进了隔离；带着同一份 meta 再跑（会话改成成功），
        # 10 轮都只会选另一张
        with _patch_meta(helper.meta):
            blocked = sched.blocked_cards()
        self.assertEqual(len(blocked), 1, "恰好隔离第一轮被拦的那一张")
        other = ({"7840", "2222"} - blocked).pop()
        from core.vcc_pay_session import ST_DONE
        ok = types.SimpleNamespace(sid="s2", state=ST_DONE, message="ok", gate_error="")
        for _ in range(10):
            res2, chosen2 = helper._run_start(
                cards=[_card("7840", 30.0), _card("2222", 30.0)], acct_bal=50.0,
                exclude_tail="", session=ok, meta=helper.meta)
            self.assertTrue(res2["ok"])
            self.assertEqual(chosen2, ["cid-" + other])

    def test_only_card_blocked_means_no_usable_card(self):
        helper = _retry.StartSubscriptionExcludeCardTest()
        helper._run_start(cards=[_card("7840", 30.0)], acct_bal=50.0, exclude_tail="",
                          session=self._failed_session())
        res2, chosen2 = helper._run_start(cards=[_card("7840", 30.0)], acct_bal=50.0,
                                          exclude_tail="", meta=helper.meta)
        self.assertFalse(res2["ok"])
        self.assertIn("没有可用的 VCC 卡", res2["error"])
        self.assertEqual(chosen2, [], "不该再起支付会话")


if __name__ == "__main__":
    unittest.main()
