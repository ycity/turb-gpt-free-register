# -*- coding: utf-8 -*-
"""资金轮级前置闸门 + 本小时避让刚在支付阶段失败的卡。

背景（2026-12-09 16:00 / 18:00）：VCC 账户余额掉到 7.28 USD，不够划一次 20 USD 的
充值，没被隔离的 31 张卡最高 17.87。调度器 15 分钟一轮、每轮 3 个号，把候选挨个
登录、提链，再在充值处失败——两个槽 25 次白跑（零扣款，码都退回了）。

背景（2026-12-08 22:26）：卡尾 1588 给 #359 提交后打码超时，10 分钟后的下一轮又
随机抽到它给 #360，提交即 not approved，卡里 19.48 USD 压死。

需求：
  - 碰任何候选之前先看资金：没有卡内余额够付的卡、账户又充不起一次，整轮跳过
  - 判法和 ensure_funds 一致；闸门自己出故障放行；VCC 没配凭据时不启用
  - 资金不足按 15 分钟重试间隔复查，充值后不用等下个整点；不占用整点
  - 支付点了"付款"之后才失败的卡（验证码、被拦、优惠被拒等）记进"本小时避让名单"，
    换候选时不再选；换小时清空。填卡之前就倒下的（等不到 Stripe 表单）和卡无关，不记
  - 避让是软的：避开之后没卡可用了才退回照常选；exclude_card_tail 仍是硬排除
"""
from __future__ import annotations

import contextlib
import datetime as dt
import inspect
import json
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import auto_subscribe_scheduler as sched  # noqa: E402

AT_18 = dt.datetime(2026, 12, 9, 18, 2)
SLOT_18 = "2026-12-09T18"
ENV_FAIL = {"ok": False, "error": "拿不到 EG 出口，无法保证结算国家一致"}
OK = {"ok": True, "message": "支付完成", "session_id": "s1"}
IDS = (368, 369, 371, 372)
CFG = types.SimpleNamespace(VCC_FUNDING_USD=18.0, VCC_AUTO_RECHARGE=True,
                            VCC_RECHARGE_AMOUNT=20.0, VCC_API_KEY="", VCC_CRED_FILE="")
SHORT = {"need": 18.0, "best_card_balance": 17.87, "usable_cards": 2,
         "reason": "short", "account_balance": 7.28, "recharge": 20.0}


def _card(tail: str, balance: float, status: str = "ACTIVE") -> dict:
    return {"cardId": "cid-" + tail, "cardNoMask": "537872713****" + tail,
            "cardStatus": status, "availableBalance": balance}


class _Client:
    """VCC 客户端替身：只实现闸门用到的两个只读查询。"""

    def __init__(self, cards, account=0.0):
        self.cards = list(cards)
        self.account = account
        self.balance_calls = 0

    def list_cards(self, *, page_size=50, card_id=""):
        return list(self.cards)

    def account_balance(self, currency="USD"):
        self.balance_calls += 1
        if self.account is None:
            raise RuntimeError("查询失败")
        return self.account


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
    with patch("core.db.get_meta", side_effect=lambda k, d=None: meta.get(k, d)), \
         patch("core.db.set_meta", side_effect=lambda k, v: meta.set(k, v)):
        yield


def _reset_state():
    sched._HOT_CARDS.clear()
    sched._FUNDS_LAST.clear()


def _run(meta: _Meta, calls: list, outcomes: dict, at: dt.datetime, *, force: bool = False,
         shortage=None, gate_error: bool = False):
    """跑一次 run_once。

    outcomes 是账号 id -> start_subscription 的返回值；calls 记
    (账号 id, exclude_card_tail, avoid_card_tails)。shortage / gate_error 控制
    资金闸门：默认给 None（资金够用）。
    """
    def fake_start(acc_id, *, exclude_card_tail="", avoid_card_tails=()):
        calls.append((acc_id, exclude_card_tail, set(avoid_card_tails)))
        return outcomes.get(acc_id, ENV_FAIL)

    gate = MagicMock(side_effect=RuntimeError("VCC 挂了")) if gate_error \
        else MagicMock(return_value=shortage)
    with _patch_meta(meta), \
         patch.object(sched, "is_enabled", return_value=True), \
         patch.object(sched, "_now_sgt", return_value=at), \
         patch.object(sched, "_busy", return_value=""), \
         patch.object(sched, "find_candidates",
                      return_value=[{"id": i, "email": "x@t"} for i in IDS]), \
         patch.object(sched, "_funds_shortage", gate), \
         patch.object(sched, "start_subscription", side_effect=fake_start), \
         patch("core.team_checkout_service.reclaim_stale_promo_codes",
               return_value={"count": 0}), \
         patch("core.team_checkout_service.get_promo_stats",
               return_value={"unused": 34}):
        return sched.run_once(force=force)


def _backdate_attempt(meta: _Meta, minutes: int = 16) -> None:
    meta.set(sched._ATTEMPT_KEY, str(time.time() - minutes * 60))


def _status(at: dt.datetime = AT_18) -> dict:
    """读 status()，数据库一律走替身（不碰本地库）。"""
    with _patch_meta(_Meta()), \
         patch("core.db.list_accounts", return_value=[]), \
         patch.object(sched, "find_candidates", return_value=[]), \
         patch.object(sched, "_now_sgt", return_value=at):
        return sched.status()


class FundsShortageTest(unittest.TestCase):
    """_funds_shortage：这一轮付不付得起。"""

    def setUp(self):
        p = patch("core.db.get_meta", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def test_card_with_enough_balance_needs_no_recharge(self):
        client = _Client([_card("1111", 19.48)], account=0.0)
        self.assertIsNone(sched._funds_shortage(client, CFG))
        self.assertEqual(client.balance_calls, 0, "有卡够付就不必查账户余额")

    def test_account_covers_one_recharge(self):
        client = _Client([_card("1111", 17.87)], account=20.0)
        self.assertIsNone(sched._funds_shortage(client, CFG))

    def test_2026_12_09_evening(self):
        """账户 7.28、可用卡最高 17.87：付不起，并把数字带出来。"""
        client = _Client([_card("1111", 17.87), _card("2222", 7.95)], account=7.28)
        self.assertEqual(sched._funds_shortage(client, CFG), SHORT)

    def test_blacklisted_and_frozen_cards_do_not_count(self):
        with patch.object(sched, "_card_blacklist", return_value={"9999"}):
            client = _Client([_card("9999", 50.0), _card("8888", 60.0, status="CANCELLED"),
                              _card("1111", 5.0)], account=0.0)
            info = sched._funds_shortage(client, CFG)
        self.assertEqual(info["reason"], "short")
        self.assertEqual((info["best_card_balance"], info["usable_cards"]), (5.0, 1))

    def test_no_auto_recharge(self):
        cfg = types.SimpleNamespace(**{**vars(CFG), "VCC_AUTO_RECHARGE": False})
        info = sched._funds_shortage(_Client([_card("1111", 17.0)]), cfg)
        self.assertEqual(info["reason"], "no_recharge")
        self.assertNotIn("account_balance", info)

    def test_no_usable_card(self):
        with patch.object(sched, "_card_blacklist", return_value={"1111"}):
            info = sched._funds_shortage(_Client([_card("1111", 5.0)], account=99.0), CFG)
        self.assertEqual(info["reason"], "no_card")
        self.assertEqual(info["usable_cards"], 0)

    def test_unknown_account_balance_does_not_block(self):
        """账户余额查不到：不拦，交给候选级的 ensure_funds。"""
        client = _Client([_card("1111", 5.0)], account=None)
        self.assertIsNone(sched._funds_shortage(client, CFG))

    def test_recharge_rounds_up_to_whole_topups(self):
        cfg = types.SimpleNamespace(**{**vars(CFG), "VCC_RECHARGE_AMOUNT": 15.0})
        client = _Client([_card("1111", 0.0)], account=15.0)
        info = sched._funds_shortage(client, cfg)
        self.assertEqual(info["recharge"], 30.0)

    def test_richest_usable_card_sets_the_recharge(self):
        """给余额最高的那张卡充值最省：17 + 20 就够，账户 20 即可放行。"""
        cards = [_card("1111", 3.0), _card("2222", 17.0)]
        self.assertIsNone(sched._funds_shortage(_Client(cards, account=20.0), CFG))
        info = sched._funds_shortage(_Client(cards, account=19.0), CFG)
        self.assertEqual((info["reason"], info["recharge"]), ("short", 20.0))

    def test_no_credentials_disables_the_gate(self):
        """本地跑测试没配 VCC：闸门不启用，也不去构建客户端。"""
        with patch("core.vcc_client.build_client_from_config") as build:
            self.assertIsNone(sched._funds_shortage(None, CFG))
        build.assert_not_called()

    def test_credentials_present_builds_client_once(self):
        cfg = types.SimpleNamespace(**{**vars(CFG), "VCC_API_KEY": "k"})
        with patch("core.vcc_client.build_client_from_config",
                   return_value=_Client([_card("1111", 25.0)])) as build:
            self.assertIsNone(sched._funds_shortage(None, cfg))
        build.assert_called_once_with()

    def test_messages_name_the_fix(self):
        text = sched._funds_message(SHORT)
        self.assertIn("7.28", text)
        self.assertIn("17.87", text)
        self.assertIn("请先给 VCC 账户充值", text)
        self.assertIn("没有可用的 VCC 卡", sched._funds_message({"reason": "no_card"}))
        self.assertIn("未开自动充值",
                      sched._funds_message({"reason": "no_recharge", "need": 18.0,
                                            "best_card_balance": 17.0}))


class FundsGateInRunTest(unittest.TestCase):
    """run_once：付不起的整轮不碰任何候选。"""

    def setUp(self):
        _reset_state()
        self.addCleanup(_reset_state)

    def test_short_round_touches_no_candidate(self):
        meta, calls = _Meta(), []
        res = _run(meta, calls, {368: OK}, AT_18, shortage=SHORT)
        self.assertFalse(res["ok"])
        self.assertFalse(res["acted"])
        self.assertEqual(calls, [], "资金不足时一个候选都不该被登录、提链")
        self.assertEqual(res["tried"], [])
        self.assertIn("轮级前置闸门", res["reason"])
        self.assertIn("7.28", res["reason"])
        self.assertTrue(meta.get(sched._ATTEMPT_KEY), "要落尝试时间戳，按 15 分钟间隔复查")
        self.assertIsNone(meta.get(sched._DONE_SLOT_KEY), "不占用整点，充值后本小时还能接着订")
        self.assertEqual(_status()["funds_gate"]["detail"]["account_balance"], 7.28)

    def test_refill_resumes_within_the_same_slot(self):
        """16:00 那种槽：充值之后不用等下个整点，下一轮复查就接着订。"""
        meta, calls = _Meta(), []
        _run(meta, calls, {368: OK}, AT_18, shortage=SHORT)
        _backdate_attempt(meta)
        res = _run(meta, calls, {368: OK}, AT_18 + dt.timedelta(minutes=16))
        self.assertTrue(res["ok"])
        self.assertEqual([c[0] for c in calls], [368])
        self.assertEqual(meta.get(sched._DONE_SLOT_KEY), SLOT_18)
        self.assertTrue(_status(AT_18 + dt.timedelta(minutes=16))["funds_gate"]["ok"])

    def test_short_round_still_waits_for_the_retry_interval(self):
        """复查也守 15 分钟间隔：别每分钟去查一次 VCC。"""
        meta, calls = _Meta(), []
        _run(meta, calls, {368: OK}, AT_18, shortage=SHORT)
        res = _run(meta, calls, {368: OK}, AT_18 + dt.timedelta(minutes=5), shortage=None)
        self.assertFalse(res["acted"])
        self.assertIn("间隔", res["reason"])
        self.assertEqual(calls, [])

    def test_gate_failure_lets_the_round_through(self):
        """闸门自己出故障不能卡死订阅：照旧走候选级的 ensure_funds。"""
        meta, calls = _Meta(), []
        res = _run(meta, calls, {368: OK}, AT_18, gate_error=True)
        self.assertTrue(res["ok"])
        self.assertEqual([c[0] for c in calls], [368])

    def test_force_round_is_gated_too(self):
        meta, calls = _Meta(), []
        res = _run(meta, calls, {368: OK}, AT_18, force=True, shortage=SHORT)
        self.assertFalse(res["ok"])
        self.assertEqual(calls, [])
        self.assertIsNone(meta.get(sched._ATTEMPT_KEY))

    def test_status_exposes_gate_and_hot_cards(self):
        src = inspect.getsource(sched.status)
        self.assertIn('"funds_gate"', src)
        self.assertIn('"hot_cards"', src)


class HotCardTest(unittest.TestCase):
    """本小时支付阶段失败过的卡，换候选时先避开。"""

    CARD_1588 = "537872713****1588"
    PAY_FAILED = {"ok": False, "error": "支付会话失败（卡 537872713****1588）："
                                        "提交后页面报错：payment was not approved",
                  "card": "537872713****1588", "card_failed": True}

    def setUp(self):
        _reset_state()
        self.addCleanup(_reset_state)

    def test_tail_from_mask(self):
        self.assertEqual(sched._card_tail("537872713****1588"), "1588")
        self.assertEqual(sched._card_tail(""), "")
        self.assertEqual(sched._card_tail(None), "")

    def test_noted_by_slot_and_old_hours_cleared(self):
        sched._note_hot_card("2026-12-08T22", self.CARD_1588)
        self.assertEqual(sched._hot_cards("2026-12-08T22"), {"1588"})
        sched._note_hot_card("2026-12-08T22", "537872713****2309")
        self.assertEqual(sched._hot_cards("2026-12-08T22"), {"1588", "2309"})
        sched._note_hot_card("2026-12-08T23", self.CARD_1588)
        self.assertEqual(sched._hot_cards("2026-12-08T22"), set(), "换小时清空")
        self.assertEqual(sched._hot_cards("2026-12-08T23"), {"1588"})
        sched._note_hot_card("2026-12-08T23", "")
        self.assertEqual(sched._hot_cards("2026-12-08T23"), {"1588"}, "没有卡尾就不记")

    def test_failed_card_is_avoided_for_the_next_candidate(self):
        """#359 在 1588 上失败 → 同一轮换 #360 时带上避让名单。"""
        meta, calls = _Meta(), []
        res = _run(meta, calls, {368: self.PAY_FAILED, 369: OK}, AT_18)
        self.assertTrue(res["ok"])
        self.assertEqual(calls, [(368, "", set()), (369, "", {"1588"})])
        self.assertEqual(_status()["hot_cards"], ["1588"])

    def test_list_survives_rounds_within_the_hour(self):
        """22:10 那轮记下的卡，22:26 的下一轮（15 分钟后）也不能再用。"""
        meta, calls = _Meta(), []
        _run(meta, calls, {368: self.PAY_FAILED, 369: ENV_FAIL, 371: ENV_FAIL}, AT_18)
        self.assertFalse(meta.get(sched._DONE_SLOT_KEY))
        _backdate_attempt(meta)
        _run(meta, calls, {372: OK}, AT_18 + dt.timedelta(minutes=16))
        self.assertEqual(calls[-1], (372, "", {"1588"}))

    def test_new_hour_starts_clean(self):
        meta, calls = _Meta(), []
        _run(meta, calls, {368: self.PAY_FAILED, 369: OK}, AT_18)
        calls.clear()
        _backdate_attempt(meta)
        later = AT_18 + dt.timedelta(hours=2)        # 20 点也在计划内
        _run(meta, calls, {371: OK}, later)
        self.assertEqual(calls, [(371, "", set())])
        self.assertEqual(_status(later)["hot_cards"], [])

    def test_no_failed_card_no_new_keyword(self):
        """老调用方式不变：没有避让名单时不传 avoid_card_tails。"""
        seen = []

        def strict_start(acc_id, *, exclude_card_tail=""):
            seen.append((acc_id, exclude_card_tail))
            return OK

        meta = _Meta()
        with _patch_meta(meta), \
             patch.object(sched, "is_enabled", return_value=True), \
             patch.object(sched, "_now_sgt", return_value=AT_18), \
             patch.object(sched, "_busy", return_value=""), \
             patch.object(sched, "find_candidates", return_value=[{"id": 368, "email": "x@t"}]), \
             patch.object(sched, "_funds_shortage", return_value=None), \
             patch.object(sched, "start_subscription", side_effect=strict_start), \
             patch("core.team_checkout_service.reclaim_stale_promo_codes",
                   return_value={"count": 0}), \
             patch("core.team_checkout_service.get_promo_stats",
                   return_value={"unused": 34}):
            self.assertTrue(sched.run_once()["ok"])
        self.assertEqual(seen, [(368, "")])

    def test_failures_before_the_pay_session_do_not_mark(self):
        """提链失败、闸门拦下（没提交）都不算支付阶段失败。"""
        cases = (
            ENV_FAIL,
            {"ok": False, "card": self.CARD_1588,
             "error": "金额闸门拦截（应付金额 EGP 1048.80 超过上限），未提交"},
            # 2026-12-09 20:00 #347 的真实形态：出口连不上 Stripe 表单，卡没事
            {"ok": False, "card": self.CARD_1588, "card_failed": False,
             "error": "支付会话失败（卡 537872713****1588）：VccPayError: 填写卡片失败："
                      "等不到 Stripe Elements iframe（轮询 120 轮 / 60s，候选 0 个）"},
        )
        for res_in in cases:
            _reset_state()
            meta, calls = _Meta(), []
            _run(meta, calls, {368: res_in, 369: OK}, AT_18)
            self.assertEqual(calls[1][2], set(), res_in["error"][:20])

    def test_only_submit_failures_flag_the_card(self):
        src = inspect.getsource(sched.start_subscription)
        self.assertEqual(src.count('"card_failed": _is_submit_failure(reason)'), 1)
        i = src.index('"card_failed": _is_submit_failure(reason)')
        self.assertIn("record_card_block(card_mask, reason)", src[max(0, i - 300):i])


class SubmitFailureClassifierTest(unittest.TestCase):
    """_is_submit_failure：只有点了付款之后才可能出现的失败才算。"""

    def test_after_the_pay_click(self):
        for msg in (
            "提交后页面报错：payment was not approved",
            "提交后页面报错：Your card was declined",
            "提交后页面长时间停在处理中，结果未知；请到 VCC 后台核对该卡是否产生扣款",
            "自动打码失败（自动订阅无人值守，不等待人工接管）",
            "人机验证连续 3 轮未通过，支付未完成",
            "页面要求人机验证，但远程交互未开启，无法完成",
            "优惠码在确认支付时被拒（This offer can't be applied）：未扣款、码未消耗",
            "支付会话失败（卡 537872713****1588）：提交后页面报错：payment was not approved",
        ):
            self.assertTrue(sched._is_submit_failure(msg), msg)

    def test_before_the_pay_click(self):
        for msg in (
            "VccPayError: 填写卡片失败：等不到 Stripe Elements iframe（轮询 120 轮 / 60s，候选 0 个）",
            "第 2/3 次填卡失败：候选 iframe 里还没有卡号字段",
            "等待确认超时（1800秒），未提交",
            "已取消，未提交",
            "拿不到 EG 出口，无法保证结算国家一致",
            "金额闸门拦截，未提交",
            "",
            None,
        ):
            self.assertFalse(sched._is_submit_failure(msg), str(msg))


class StartSubscriptionAvoidTest(unittest.TestCase):
    """start_subscription(avoid_card_tails=...)：软避让。"""

    def _base_cfg(self):
        return types.SimpleNamespace(
            VCC_1024PROXY_MINUTES=90, VCC_FUNDING_USD=18.0, VCC_MIN_CARD_BALANCE=0.0,
            VCC_USD_RATE=56.0, VCC_BALANCE_BUFFER=0.5, VCC_AUTO_RECHARGE=True,
            VCC_RECHARGE_AMOUNT=20.0, VCC_CARD_ID="", VCC_MAX_CHARGE=0.0,
            VCC_EXPECTED_CURRENCY="", VCC_AUTO_CONFIRM=False,
        )

    def _run_start(self, *, cards, avoid=(), exclude_tail=""):
        from core.vcc_pay_session import ST_DONE

        client = MagicMock()
        client.list_cards.return_value = list(cards)
        client.account_balance.return_value = 50.0
        chosen = []

        def fake_start_session(**kw):
            chosen.append(kw["cfg"].VCC_CARD_ID)
            return types.SimpleNamespace(sid="s1", state=ST_DONE, message="ok", gate_error="")

        cfg_map = {"AUTO_SUBSCRIBE_COUNTRY": "EG", "AUTO_SUBSCRIBE_MAX_AMOUNT": 920.0,
                   "AUTO_SUBSCRIBE_CARD_BLACKLIST": "", "AUTO_SUBSCRIBE_LOW_BALANCE_USD": 18.0}
        with patch.object(sched, "_vcc_cfg", return_value=self._base_cfg()), \
             patch.object(sched, "_cfg", side_effect=lambda k, d=None: cfg_map.get(k, d)), \
             _patch_meta(_Meta()), \
             patch.object(sched, "card_usage", return_value={}), \
             patch.object(sched, "note_card_used"), \
             patch.object(sched, "_addr_is_payable", return_value=True), \
             patch.object(sched, "_verified_proxies_in_country", return_value=["http://1.1.1.1:1"]), \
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
                   return_value={"ok": True, "url": "https://x/oaics_1", "seats": 1,
                                 "promo_used": "P1", "proxy_used": "http://1.1.1.1:1"}), \
             patch("core.vcc_pay_session.start_session", side_effect=fake_start_session):
            res = sched.start_subscription(10, exclude_card_tail=exclude_tail, avoid_card_tails=avoid)
        return res, chosen

    def test_hot_card_is_skipped_while_others_exist(self):
        cards = [_card("1588", 19.48), _card("2309", 25.0), _card("0111", 25.0)]
        for _ in range(10):
            res, chosen = self._run_start(cards=cards, avoid={"1588"})
            self.assertTrue(res["ok"])
            self.assertIn(chosen, (["cid-2309"], ["cid-0111"]))

    def test_falls_back_when_only_hot_cards_remain(self):
        """避开之后一张不剩：退回去照常选，总比没卡强。"""
        cards = [_card("1588", 19.48)]
        res, chosen = self._run_start(cards=cards, avoid={"1588"})
        self.assertTrue(res["ok"])
        self.assertEqual(chosen, ["cid-1588"])

    def test_hard_exclusion_still_wins_over_the_fallback(self):
        """软避让让得出的卡，硬排除照旧不给。"""
        cards = [_card("1588", 19.48)]
        res, chosen = self._run_start(cards=cards, avoid={"1588"}, exclude_tail="1588")
        self.assertFalse(res["ok"])
        self.assertIn("没有可用的 VCC 卡", res["error"])
        self.assertEqual(chosen, [])

    def test_unknown_tails_and_empty_lists_are_tolerated(self):
        cards = [_card("2222", 30.0)]
        res, chosen = self._run_start(cards=cards, avoid={"0000"})
        self.assertTrue(res["ok"])
        self.assertEqual(chosen, ["cid-2222"])
        res, chosen = self._run_start(cards=cards)
        self.assertTrue(res["ok"])


if __name__ == "__main__":
    unittest.main()
