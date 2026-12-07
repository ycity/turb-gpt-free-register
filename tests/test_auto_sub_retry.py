# -*- coding: utf-8 -*-
"""静默拒付自动处置测试：卡计数拉黑 + 账号下个整点优先重订。

背景（2026-11-30 18:00 事故）：#243 用卡 1090 提交支付后页面无报错，
但套餐 4 轮确认仍 free、卡分文未扣——静默拒付。回滚发生在调度器拿到
"已发起"返回之后，原重试机制够不着，账号被游标跳过。

需求：
  - 回滚时给卡尾记一次静默拒付，同卡累计 2 次自动拉黑（并入选卡黑名单）
  - 回滚时登记待重订账号（最多 3 次），下个整点提到队首、选卡排除上轮卡
  - 确认环节自身异常（没验证到结果）不计数、不重订——防止激活延迟场景
    重复扣款
"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import auto_subscribe_scheduler as sched  # noqa: E402
from core import vcc_pay_session as ps  # noqa: E402


class _Meta:
    """storage_meta 内存替身：get/set_meta 都走这里。"""

    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


def _patch_meta(meta: _Meta):
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        with patch("core.db.get_meta",
                   side_effect=lambda k: meta.get(k)), \
             patch("core.db.set_meta",
                   side_effect=lambda k, v: meta.set(k, v)):
            yield

    return _ctx()


def _card(tail: str, bal: float, status: str = "ACTIVE") -> dict:
    return {"cardId": f"cid-{tail}", "cardNoMask": f"537872****{tail}",
            "balance": bal, "cardStatus": status}


class CardDeclineBlacklistTest(unittest.TestCase):
    def test_first_decline_counts_only(self):
        meta = _Meta()
        with _patch_meta(meta):
            self.assertFalse(sched.record_card_decline("1090"))
            self.assertEqual(sched._meta_json(sched._CARD_DECLINES_KEY, {}),
                             {"1090": 1})
            self.assertNotIn("1090", sched.auto_blacklist())

    def test_second_decline_auto_blacklists(self):
        meta = _Meta()
        with _patch_meta(meta):
            sched.record_card_decline("1090")
            self.assertTrue(sched.record_card_decline("1090"))
            self.assertEqual(sched.auto_blacklist(), {"1090"})
            # 合并进选卡黑名单：WebUI 卡池页读的就是这个
            self.assertIn("1090", sched._card_blacklist())

    def test_merged_with_config_blacklist(self):
        meta = _Meta()
        meta.set(sched._CARD_BLACKLIST_AUTO_KEY, '["1090"]')
        with _patch_meta(meta), \
             patch.object(sched, "_cfg", side_effect=lambda k, d=None:
                          "5931,8361" if k == "AUTO_SUBSCRIBE_CARD_BLACKLIST" else d):
            self.assertEqual(sched._card_blacklist(), {"5931", "8361", "1090"})

    def test_blank_tail_ignored(self):
        meta = _Meta()
        with _patch_meta(meta):
            self.assertFalse(sched.record_card_decline(""))
            self.assertFalse(sched.record_card_decline("****"))
            self.assertEqual(meta.data, {})


class RetryMarkerTest(unittest.TestCase):
    def test_mark_and_consume(self):
        meta = _Meta()
        with _patch_meta(meta):
            sched.mark_retry(243, "1090")
            self.assertEqual(sched.consume_retry(), (243, "1090"))
            # 取走即清除
            self.assertIsNone(sched.consume_retry())

    def test_consume_keeps_attempts_counter(self):
        """attempts 跨轮累计：消费标记不清计数，否则上限形同虚设
        （2026-12-01 补跑 #243 实证）。"""
        meta = _Meta()
        with _patch_meta(meta):
            sched.mark_retry(243, "1090")            # attempts -> 1
            sched.consume_retry()                     # 消费，计数保留
            sched.mark_retry(243, "6161")            # 第 2 轮登记
            self.assertEqual(sched._pending_retry(), (243, "6161", 2))
            sched.consume_retry()
            sched.mark_retry(243, "2222")            # 第 3 轮
            self.assertEqual(sched._pending_retry(), (243, "2222", 3))
            sched.consume_retry()
            sched.mark_retry(243, "3333")            # 第 4 轮 -> 超限放弃
            self.assertIsNone(sched._pending_retry())

    def test_success_resets_attempts(self):
        """支付确认生效后计数清零，重新起算。"""
        meta = _Meta()
        with _patch_meta(meta):
            sched.mark_retry(243, "1090")
            sched.consume_retry()
            sched.mark_retry(243, "6161")            # attempts -> 2
            sched.reset_retry_attempts()
            sched.mark_retry(243, "2222")            # 重新从 1 起算
            self.assertEqual(sched._pending_retry(), (243, "2222", 1))

    def test_pending_retry_for_status(self):
        meta = _Meta()
        with _patch_meta(meta):
            self.assertIsNone(sched._pending_retry())
            sched.mark_retry(243, "1090")
            self.assertEqual(sched._pending_retry(), (243, "1090", 1))

    def test_corrupt_meta_tolerated(self):
        meta = _Meta()
        meta.set(sched._RETRY_ACCOUNT_KEY, "不是数字")
        with _patch_meta(meta):
            self.assertIsNone(sched.consume_retry())
            self.assertIsNone(sched._pending_retry())


class RollbackWritesRetryTest(unittest.TestCase):
    """_rollback_payment_records：验证确认为未生效才计数+登记重订。"""

    def _sess(self):
        return types.SimpleNamespace(
            sid="s1", account_id=243, email="a@t",
            card_mask="537872****1090", promo_code="P1",
            state=ps.ST_FAILED, message="")

    def test_verified_free_counts_and_marks(self):
        meta = _Meta()
        sess = self._sess()
        with _patch_meta(meta), \
             patch("core.db.clear_account_payment") as clear, \
             patch("core.team_checkout_service.reset_promo_code_by_code",
                   return_value=True):
            ps._rollback_payment_records(sess, note_decline=True)
            # 断言必须在 patch 上下文内：调度器读元数据走同一个 db 替身
            clear.assert_called_once_with(243)
            self.assertEqual(sched._meta_json(sched._CARD_DECLINES_KEY, {}),
                             {"1090": 1})
            self.assertEqual(sched._pending_retry(), (243, "1090", 1))

    def test_unverified_error_skips_decline_and_retry(self):
        """确认环节自身异常：只回滚登记，不冤枉卡、不冒重复扣款风险重订。"""
        meta = _Meta()
        sess = self._sess()
        with _patch_meta(meta), \
             patch("core.db.clear_account_payment") as clear, \
             patch("core.team_checkout_service.reset_promo_code_by_code",
                   return_value=True):
            ps._rollback_payment_records(sess, note_decline=False)
            clear.assert_called_once_with(243)
            self.assertEqual(meta.data, {}, "不应写任何拒付/重订元数据")

    def test_no_card_mask_still_marks_retry_without_tail(self):
        meta = _Meta()
        sess = self._sess()
        sess.card_mask = ""
        with _patch_meta(meta), \
             patch("core.db.clear_account_payment"), \
             patch("core.team_checkout_service.reset_promo_code_by_code",
                   return_value=True):
            ps._rollback_payment_records(sess, note_decline=True)
            self.assertEqual(sched._pending_retry(), (243, "", 1))
            self.assertNotIn(sched._CARD_DECLINES_KEY, meta.data)


class RunOnceRetryPriorityTest(unittest.TestCase):
    """待重订账号要提到队首，且第一单排除上轮失败的卡。"""

    def test_retry_account_first_with_exclude_tail(self):
        meta = _Meta()
        meta.set(sched._RETRY_ACCOUNT_KEY, "243")
        meta.set(sched._RETRY_CARD_KEY, "1090")
        meta.set(sched._RETRY_ATTEMPTS_KEY, "1")

        calls = []

        def fake_start(acc_id, *, exclude_card_tail=""):
            calls.append((acc_id, exclude_card_tail))
            if acc_id == 243:
                # 重订也失败（环境类）→ 换下一个候选，且不再排除
                return {"ok": False, "error": "拿不到 EG 出口"}
            return {"ok": True, "message": "done"}

        cfg_map = {"AUTO_SUBSCRIBE_ENABLED": True,
                   "AUTO_SUBSCRIBE_HOURS": "10,12",
                   "AUTO_SUBSCRIBE_RETRY_INTERVAL_MIN": 15}
        import datetime as _dt
        at_10 = _dt.datetime(2026, 12, 1, 10, 30)
        with _patch_meta(meta), \
             patch.object(sched, "is_enabled", return_value=True), \
             patch.object(sched, "_now_sgt", return_value=at_10), \
             patch.object(sched, "_busy", return_value=""), \
             patch.object(sched, "find_candidates",
                          return_value=[{"id": 243, "email": "a@t"},
                                        {"id": 244, "email": "b@t"}]), \
             patch.object(sched, "start_subscription", side_effect=fake_start), \
             patch("core.team_checkout_service.reclaim_stale_promo_codes",
                   return_value={"count": 0}), \
             patch("core.team_checkout_service.get_promo_stats",
                   return_value={"unused": 5}):
            res = sched.run_once()
        self.assertTrue(res["ok"])
        self.assertEqual(calls, [(243, "1090"), (244, "")],
                         "重订账号应排第一并带上排除卡尾；后续候选不排除")

    def test_retry_account_not_in_candidate_marker_dropped(self):
        meta = _Meta()
        meta.set(sched._RETRY_ACCOUNT_KEY, "999")
        meta.set(sched._RETRY_CARD_KEY, "1090")
        meta.set(sched._RETRY_ATTEMPTS_KEY, "1")

        calls = []

        def fake_start(acc_id, *, exclude_card_tail=""):
            calls.append((acc_id, exclude_card_tail))
            return {"ok": True, "message": "done"}

        import datetime as _dt
        at_10 = _dt.datetime(2026, 12, 1, 10, 30)
        with _patch_meta(meta), \
             patch.object(sched, "is_enabled", return_value=True), \
             patch.object(sched, "_now_sgt", return_value=at_10), \
             patch.object(sched, "_busy", return_value=""), \
             patch.object(sched, "find_candidates",
                          return_value=[{"id": 243, "email": "a@t"}]), \
             patch.object(sched, "start_subscription", side_effect=fake_start), \
             patch("core.team_checkout_service.reclaim_stale_promo_codes",
                   return_value={"count": 0}), \
             patch("core.team_checkout_service.get_promo_stats",
                   return_value={"unused": 5}):
            res = sched.run_once()
        self.assertTrue(res["ok"])
        self.assertEqual(calls[0], (243, ""), "重订目标不在候选，正常轮转且不排除")

    def test_status_exposes_retry_state(self):
        meta = _Meta()
        with _patch_meta(meta), \
             patch.object(sched, "find_candidates", return_value=[]), \
             patch.object(sched, "card_usage", return_value={}):
            sched.mark_retry(243, "1090")
            st = sched.status()
        self.assertEqual(st["retry"], {"account_id": 243, "card_tail": "1090",
                                       "attempts": 1})
        self.assertEqual(st["card_blacklist_auto"], [])


class StartSubscriptionExcludeCardTest(unittest.TestCase):
    """start_subscription(exclude_card_tail=...) 不把上轮拒付卡选进来。"""

    def _base_cfg(self):
        return types.SimpleNamespace(
            VCC_1024PROXY_MINUTES=90,
            VCC_FUNDING_USD=18.0,
            VCC_MIN_CARD_BALANCE=0.0,
            VCC_USD_RATE=56.0,
            VCC_BALANCE_BUFFER=0.5,
            VCC_AUTO_RECHARGE=True,
            VCC_RECHARGE_AMOUNT=20.0,
            VCC_CARD_ID="",
            VCC_MAX_CHARGE=0.0,
            VCC_EXPECTED_CURRENCY="",
            VCC_AUTO_CONFIRM=False,
        )

    def _run_start(self, *, cards, acct_bal, exclude_tail, session=None, meta=None):
        """session 可指定支付会话的返回（默认成功）；meta 可传入上一轮的，留存在 self.meta。"""
        from core.vcc_pay_session import ST_DONE

        client = MagicMock()
        client.list_cards.return_value = list(cards)
        client.account_balance.return_value = acct_bal

        chosen_cards = []

        def fake_start_session(**kw):
            chosen_cards.append(kw["cfg"].VCC_CARD_ID)
            return session or types.SimpleNamespace(sid="s1", state=ST_DONE,
                                                    message="ok", gate_error="")

        cfg_map = {
            "AUTO_SUBSCRIBE_COUNTRY": "EG",
            "AUTO_SUBSCRIBE_MAX_AMOUNT": 920.0,
            "AUTO_SUBSCRIBE_CARD_BLACKLIST": "",
            "AUTO_SUBSCRIBE_LOW_BALANCE_USD": 18.0,
        }
        meta = meta or _Meta()
        self.meta = meta
        with patch.object(sched, "_vcc_cfg", return_value=self._base_cfg()), \
             patch.object(sched, "_cfg",
                          side_effect=lambda k, d=None: cfg_map.get(k, d)), \
             _patch_meta(meta), \
             patch.object(sched, "card_usage", return_value={}), \
             patch.object(sched, "note_card_used"), \
             patch.object(sched, "_addr_is_payable", return_value=True), \
             patch.object(sched, "_verified_proxies_in_country",
                          return_value=["http://1.1.1.1:1"]), \
             patch("core.db.get_account",
                   return_value={"id": 10, "email": "a@t", "access_token": "tok"}), \
             patch("core.db.update_account_team_checkout"), \
             patch("core.team_checkout_service.claim_next_promo_code",
                   return_value={"id": 1, "code": "P1"}), \
             patch("core.team_checkout_service.release_promo_code"), \
             patch("core.team_checkout_service.fetch_1024proxy_ips",
                   return_value=["1.1.1.1:1"]), \
             patch("core.vcc_client.build_client_from_config", return_value=client), \
             patch("core.vcc_funds.ensure_funds",
                   return_value=types.SimpleNamespace(recharged=0.0)), \
             patch("core.vcc_funds.required_usd", return_value=18.0), \
             patch("core.team_checkout_service.generate_team_checkout_link",
                   return_value={"ok": True, "url": "https://x/oaics_1",
                                 "seats": 1, "promo_used": "P1",
                                 "proxy_used": "http://1.1.1.1:1"}), \
             patch("core.vcc_pay_session.start_session",
                   side_effect=fake_start_session):
            res = sched.start_subscription(10, exclude_card_tail=exclude_tail)
        return res, chosen_cards

    def test_excluded_card_is_never_picked(self):
        """候选 2 张、排除其中 1 张 → 只能选剩下那张；多轮随机也稳定。"""
        cards = [_card("1090", 30.0), _card("2222", 30.0)]
        for _ in range(10):
            res, chosen = self._run_start(cards=cards, acct_bal=50.0,
                                          exclude_tail="1090")
            self.assertTrue(res["ok"])
            self.assertEqual(chosen, ["cid-2222"])

    def test_exclude_tolerates_unknown_tail(self):
        """排除的卡尾不在候选里 → 正常随机选，不报错。"""
        cards = [_card("2222", 30.0)]
        res, chosen = self._run_start(cards=cards, acct_bal=50.0,
                                      exclude_tail="1090")
        self.assertTrue(res["ok"])
        self.assertEqual(chosen, ["cid-2222"])


class WebUiDeclineDisplayTest(unittest.TestCase):
    """卡池页要能看到每张卡的静默拒付次数。"""

    def test_pay_cards_exposes_decline_counts(self):
        app_src = (ROOT / "webui" / "app.py").read_text(encoding="utf-8")
        seg = app_src[app_src.index("def api_pay_cards"):]
        seg = seg[:seg.index("def api_pay_card_secrets")]
        self.assertIn('"auto_sub_declines"', seg)
        self.assertIn("_CARD_DECLINES_KEY", seg)

    def test_card_pool_shows_decline_column(self):
        html = (ROOT / "webui" / "templates" / "index.html").read_text(
            encoding="utf-8")
        seg = html[html.index("async function loadCustomCards"):]
        seg = seg[:seg.index("async function", 100)]
        self.assertIn("auto_sub_declines", seg)
        self.assertIn("<th>静默拒付</th>", seg)
        self.assertIn("拒付 ' + dec + ' 次", seg)


class CardSuccessCountTest(unittest.TestCase):
    """卡的成功订阅计数：支付确认套餐生效才 +1，供卡池页展示。"""

    def test_increments_and_reads(self):
        meta = _Meta()
        with _patch_meta(meta):
            sched.record_card_success("0548")
            sched.record_card_success("0548")
            sched.record_card_success("****6161")
            self.assertEqual(sched.card_success(), {"0548": 2, "6161": 1})

    def test_blank_tail_ignored(self):
        meta = _Meta()
        with _patch_meta(meta):
            sched.record_card_success("")
            sched.record_card_success("ab")
            self.assertEqual(meta.data, {})

    def test_pay_session_success_records_success_count(self):
        """支付确认生效的分支要挂 record_card_success（卡池页数据源）。"""
        import inspect
        src = inspect.getsource(ps._schedule_plan_check)
        self.assertIn("record_card_success", src)

    def test_pay_cards_exposes_success_count(self):
        app_src = (ROOT / "webui" / "app.py").read_text(encoding="utf-8")
        seg = app_src[app_src.index("def api_pay_cards"):]
        seg = seg[:seg.index("def api_pay_card_secrets")]
        self.assertIn('"auto_sub_success"', seg)
        self.assertIn("card_success", seg)

    def test_card_pool_shows_success_column(self):
        html = (ROOT / "webui" / "templates" / "index.html").read_text(
            encoding="utf-8")
        seg = html[html.index("async function loadCustomCards"):]
        seg = seg[:seg.index("async function", 100)]
        self.assertIn("auto_sub_success", seg)
        self.assertIn("<th>成功订阅</th>", seg)
        self.assertNotIn("<th>自动订阅使用</th>", seg)
        self.assertIn("(b.auto_sub_success || 0)", seg)


class OfferRejectionTest(unittest.TestCase):
    """确认支付时优惠被拒（This offer can’t be applied）：按账号计数，不碰卡。"""

    def test_counts_per_account(self):
        meta = _Meta()
        with _patch_meta(meta):
            self.assertEqual(sched.record_offer_rejection(236), 1)
            self.assertEqual(sched.record_offer_rejection(236), 2)
            self.assertEqual(sched.record_offer_rejection(81), 1)
            self.assertEqual(sched.offer_rejections(), {236: 2, 81: 1})
            # 卡的拒付计数不受影响
            self.assertEqual(sched._meta_json(sched._CARD_DECLINES_KEY, {}), {})

    def test_bad_input(self):
        meta = _Meta()
        with _patch_meta(meta):
            self.assertEqual(sched.record_offer_rejection(0), 0)
            self.assertEqual(sched.record_offer_rejection(None), 0)
            self.assertEqual(meta.data, {})

    def test_corrupt_meta_is_ignored(self):
        meta = _Meta()
        meta.set(sched._OFFER_REJECTED_KEY, '{"236": 2, "x": "bad"}')
        with _patch_meta(meta):
            self.assertEqual(sched.offer_rejections(), {236: 2})

    def test_status_exposes_it(self):
        meta = _Meta()
        meta.set(sched._OFFER_REJECTED_KEY, '{"236": 2}')
        with _patch_meta(meta), patch.object(sched, "find_candidates", return_value=[]), \
             patch.object(sched, "next_run_at", return_value=None):
            self.assertEqual(sched.status()["offer_rejected_accounts"], {236: 2})


if __name__ == "__main__":
    unittest.main()
