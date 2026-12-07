# -*- coding: utf-8 -*-
"""Ant 自动订阅模块的测试。全 mock：不碰数据库、网络、节点。

覆盖 2026-12-02 手动复跑（#148）沉淀的几条对策：
  - 节点渲染子进程反复 Page crashed：等待放本进程、原子操作重试、填卡分块续传；
  - 提交之后结果未知之前不许停实例；
  - 出口逐条试（协议登录/提链都可能撞上对接口 403 的出口）；
  - prep 选卡：余额、黑名单、账单地址、静默拒付记录。

运行: python tests/test_ant_subscribe.py
"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import core.ant_subscribe as sub  # noqa: E402
import core.auto_subscribe_scheduler as sched  # noqa: E402
import core.team_checkout_service as tcs  # noqa: E402
import core.vcc_client as vc  # noqa: E402
import core.vcc_funds as vf  # noqa: E402
import core.vcc_pay_session as ps  # noqa: E402


def _no_sleep(_sec):
    pass


class FakeEl:
    """Stripe Elements 输入框：type 逐块追加；可在第 N 次调用时'崩溃'。"""

    def __init__(self, *, crash_on_call=0, keep=0, extra_on_call=0, extra="9"):
        self.value = ""
        self.calls = self.clears = 0
        self.parts = []
        self.crash_on_call, self.keep = crash_on_call, keep
        self.extra_on_call, self.extra = extra_on_call, extra

    def click(self, timeout=None):
        pass

    def focus(self):
        pass

    def press(self, key):
        if key == "Delete":
            self.value = ""
            self.clears += 1

    def type(self, text, delay=None, timeout=None):
        self.calls += 1
        if self.calls == self.crash_on_call:
            self.value += text[:self.keep]
            self.parts.append(text[:self.keep])
            raise RuntimeError("TargetClosedError: Page crashed")
        self.value += text
        self.parts.append(text)
        if self.calls == self.extra_on_call:
            self.value += self.extra      # 格式化逻辑多补了一位 = 输入乱了

    def input_value(self, timeout=None):
        return self.value


class FakeFrame:
    def __init__(self, el):
        self._el = el

    def locator(self, _sel):
        return self

    @property
    def first(self):
        return self._el


class StoreFrame:
    """地址 iframe：evaluate([sel, val]) 直接存值并回读。"""

    def __init__(self):
        self.store = {}

    def evaluate(self, _expr, arg=None):
        sel, val = arg
        self.store[sel] = val
        return val


class FakePage:
    def __init__(self, urls, text="", crash_first=False):
        self.urls, self.text, self.crash_first = list(urls), text, crash_first
        self.beats = 0

    @property
    def url(self):
        return self.urls.pop(0) if len(self.urls) > 1 else self.urls[0]

    def inner_text(self, _sel, timeout=None):
        if self.crash_first:
            self.crash_first = False
            raise RuntimeError("Page crashed")
        return self.text

    def evaluate(self, js):
        self.beats += 1
        return 1


class CrashRetryTest(unittest.TestCase):
    def test_retry_only_on_page_crashed(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("TargetClosedError: Page crashed")
            return "ok"

        with patch.object(sub.time, "sleep"):
            self.assertEqual(sub._retry(flaky, 5, 0.0), "ok")
        self.assertEqual(len(calls), 3)

    def test_other_errors_raise_immediately(self):
        def boom():
            raise ValueError("真的错了")
        with self.assertRaises(ValueError):
            sub._retry(boom, 5, 0.0)

    def test_gives_up_after_tries(self):
        def always():
            raise RuntimeError("Page crashed")
        with patch.object(sub.time, "sleep"):
            with self.assertRaises(RuntimeError):
                sub._retry(always, 3, 0.0)

    def test_sleep_sends_heartbeat(self):
        """空转等待期间定期发最轻的页面请求（连接空闲约 3 分钟会自己断）。"""
        page = FakePage(["https://chatgpt.com/"])
        # 依次是：起点 end、last、while 判断、sleep 的时长计算、心跳比较、
        # 刷新 last、再次 while（到点退出）
        with patch.object(sub.time, "sleep", _no_sleep), \
             patch.object(sub.time, "time", side_effect=[0, 0, 1, 1, 6, 1, 9]):
            sub._sleep(page, 6, heartbeat=5.0)
        self.assertEqual(page.beats, 1)

    def test_sleep_without_heartbeat_sends_nothing(self):
        page = FakePage(["https://chatgpt.com/"])
        with patch.object(sub.time, "sleep", _no_sleep), \
             patch.object(sub.time, "time", side_effect=[0, 0, 1, 1, 9]):
            sub._sleep(page, 6, heartbeat=0)
        self.assertEqual(page.beats, 0)


class TypeDigitsTest(unittest.TestCase):
    WANT = "1234567890123456"

    def _run(self, el):
        return sub._type_digits(FakeFrame(el), "#number", self.WANT, sleep=_no_sleep)

    def test_clean_input(self):
        el = FakeEl()
        res = self._run(el)
        self.assertTrue(res["ok"])
        self.assertEqual((res["round"], res["crashes"]), (1, 0))
        self.assertEqual(el.value, self.WANT)

    def test_resumes_from_typed_digits_after_crash(self):
        """第 2 块打到一半崩：从已打进去的位置续输，不从头重来。"""
        el = FakeEl(crash_on_call=2, keep=2)
        res = self._run(el)
        self.assertTrue(res["ok"])
        self.assertEqual((res["round"], res["crashes"], el.clears), (1, 1, 1))
        self.assertEqual(el.value, self.WANT)
        self.assertEqual("".join(el.parts), self.WANT)

    def test_retries_same_chunk_when_nothing_typed(self):
        """一个字都没打进去就崩：原地重试同一块。"""
        el = FakeEl(crash_on_call=1, keep=0)
        res = self._run(el)
        self.assertTrue(res["ok"])
        self.assertEqual((res["round"], res["crashes"]), (1, 1))
        self.assertEqual(el.parts[:2], ["", "1234"])
        self.assertEqual("".join(el.parts), self.WANT)

    def test_restarts_when_input_got_corrupted(self):
        el = FakeEl(extra_on_call=1)
        res = self._run(el)
        self.assertTrue(res["ok"])
        self.assertEqual(res["round"], 2)
        self.assertEqual(el.clears, 2)
        self.assertEqual(el.value, self.WANT)


class FillAddressTest(unittest.TestCase):
    BILLING = {"country": "US", "state": "MT", "name": "Paul Johnson",
               "line1": "1 Main St", "city": "Helena", "postal": "59601"}

    def test_fills_every_field(self):
        from core.elements_checkout import SEL_AD_CITY, SEL_AD_COUNTRY, SEL_AD_STATE
        frame = StoreFrame()
        out = sub.fill_address(frame, self.BILLING, sleep=_no_sleep)
        self.assertTrue(all(out.values()), out)
        self.assertEqual(frame.store[SEL_AD_COUNTRY], "US")
        self.assertEqual(frame.store[SEL_AD_STATE], "MT")
        self.assertEqual(frame.store[SEL_AD_CITY], "Helena")

    def test_blank_country_rejected(self):
        with self.assertRaises(RuntimeError):
            sub.fill_address(StoreFrame(), dict(self.BILLING, country=""), sleep=_no_sleep)


class GateAndCleanupTest(unittest.TestCase):
    def test_gate(self):
        self.assertTrue(sub.gate_ok("EGP", 920.0, 920.0))
        self.assertFalse(sub.gate_ok("EGP", 1048.8, 920.0))
        self.assertFalse(sub.gate_ok("USD", 25.0, 920.0))     # 币种不对
        self.assertFalse(sub.gate_ok("EGP", None, 920.0))
        self.assertFalse(sub.gate_ok("EGP", 0, 920.0))

    def test_cleanup_never_stops_instance_after_unknown_submit(self):
        self.assertEqual(sub.cleanup_plan(submitted=True, outcome_known=False, success=False),
                         "keep")
        self.assertEqual(sub.cleanup_plan(submitted=True, outcome_known=True, success=True),
                         "delete")
        self.assertEqual(sub.cleanup_plan(submitted=True, outcome_known=True, success=False),
                         "stop")          # 明确被拒：钱没扣
        self.assertEqual(sub.cleanup_plan(submitted=False, outcome_known=False, success=False),
                         "stop")          # 没提交：留现场排查


class GenLinkTest(unittest.TestCase):
    STATE = {"account_id": 1, "email": "a@b", "promo": "P1", "promo_id": 9,
             "exits": ["http://1.1.1.1:1", "http://2.2.2.2:2"], "exit_hostport": "1.1.1.1:1"}
    ACC = {"access_token": "tok"}

    def test_tries_next_exit_after_403(self):
        ok = {"ok": True, "seats": 1, "url": "https://chatgpt.com/checkout/x"}
        with patch.object(tcs, "generate_team_checkout_link",
                          side_effect=[{"ok": False, "error": "HTTP Error 403"}, ok]) as gen:
            got = sub._gen_link(self.ACC, self.STATE)
        self.assertEqual(got, {"url": "https://chatgpt.com/checkout/x", "exit": "2.2.2.2:2"})
        self.assertEqual(gen.call_count, 2)
        self.assertEqual(gen.call_args.kwargs["proxy_address"], "http://2.2.2.2:2")
        self.assertEqual(gen.call_args.kwargs["promo_assigned"], {"id": 9, "code": "P1"})

    def test_account_level_error_does_not_rotate(self):
        bad = {"ok": False, "error": "访问令牌已过期 [TOKEN_EXPIRED]"}
        with patch.object(tcs, "generate_team_checkout_link", return_value=bad) as gen:
            self.assertIsNone(sub._gen_link(self.ACC, self.STATE))
        self.assertEqual(gen.call_count, 1)

    def test_two_seat_link_rejected(self):
        with patch.object(tcs, "generate_team_checkout_link",
                          return_value={"ok": True, "seats": 2, "url": "u"}) as gen:
            self.assertIsNone(sub._gen_link(self.ACC, self.STATE))
        self.assertEqual(gen.call_count, 1)


class SettleTest(unittest.TestCase):
    def _run(self, page):
        cfg = types.SimpleNamespace()
        with patch.object(sub, "_sleep", lambda *a, **k: None), \
             patch.object(ps, "_detect_captcha", return_value=False), \
             patch.object(ps, "_find_3ds_frame", return_value=(None, "")):
            return sub._settle(page, sub._Shim("s", 1, "a@b", "P1"), cfg, None, "cid")

    def test_success_url(self):
        page = FakePage(["https://chatgpt.com/checkout/x",
                         "https://chatgpt.com/payments/success-team?stripe_session_id=cs_1"])
        self.assertEqual(self._run(page), "success")

    def test_declined_text(self):
        page = FakePage(["https://chatgpt.com/checkout/x"], text="Payment was not approved")
        with patch.object(sub.time, "sleep", _no_sleep), \
             patch.object(sub, "SUBMIT_TIMEOUT", 0.01):
            self.assertEqual(self._run(page), "declined")

    def test_chinese_decline_text(self):
        page = FakePage(["https://chatgpt.com/checkout/x"], text="付款未获批准，请换一张卡")
        with patch.object(sub, "SUBMIT_TIMEOUT", 0.01):
            self.assertEqual(self._run(page), "declined")

    def test_survives_page_crash(self):
        page = FakePage(["https://chatgpt.com/checkout/x",
                         "https://chatgpt.com/payments/success-team?x=1"], crash_first=True)
        with patch.object(sub.time, "sleep", _no_sleep):
            self.assertEqual(self._run(page), "success")

    def test_offer_rejected_modal(self):
        """#236：确认支付时弹 This offer can’t be applied——不跳转、不扣款，别干等超时。"""
        page = FakePage(["https://chatgpt.com/checkout/openai_llc/oaics_x"],
                        text="Offer applied: smb_x Configure your plan Due today EGP 920.00 "
                             "This offer can\u2019t be applied You can still subscribe "
                             "without the offer. Back to plans Review price")
        self.assertEqual(self._run(page), "offer_rejected")

    def test_offer_rejected_straight_apostrophe(self):
        page = FakePage(["https://chatgpt.com/checkout/x"], text="This offer can't be applied")
        self.assertEqual(self._run(page), "offer_rejected")

    def test_offer_applied_banner_is_not_a_rejection(self):
        page = FakePage(["https://chatgpt.com/checkout/x"], text="Offer applied: smb_x Subscribe")
        with patch.object(sub, "SUBMIT_TIMEOUT", 0.01):
            self.assertEqual(self._run(page), "timeout")


def _card(cid, tail, balance, status="ACTIVE"):
    return {"cardId": cid, "cardNoMask": f"537872****{tail}", "balance": balance,
            "cardStatus": status}


class PickPrepCardTest(unittest.TestCase):
    CARDS = [_card("bl", "9999", 50), _card("low", "1111", 5), _card("off", "2222", 50, "FROZEN"),
             _card("dirty", "3333", 50), _card("c1", "4444", 50), _card("c2", "5555", 50)]
    DECLINES = {"3333": 1}

    def _pick(self, payable_ids, min_balance=18.0):
        client = types.SimpleNamespace(list_cards=lambda **_: self.CARDS)
        with patch.object(sched, "_card_blacklist", return_value={"9999"}), \
             patch.object(sched, "_card_balance", side_effect=lambda c: c["balance"]), \
             patch.object(sub.random, "shuffle", lambda pool: None):   # 固定顺序，结果可断言
            return sub._pick_prep_card(client, self.DECLINES, min_balance,
                                       lambda _cl, c: c["cardId"] in payable_ids)

    def test_prefers_clean_payable_card(self):
        pick, skipped = self._pick({"c2", "dirty"})
        self.assertEqual(pick["cardId"], "c2")
        self.assertEqual(skipped, ["4444"])          # c1 地址不可付，被跳过

    def test_falls_back_to_declined_card_only_if_nothing_clean(self):
        pick, _ = self._pick({"dirty"})
        self.assertEqual(pick["cardId"], "dirty")

    def test_filters_blacklist_frozen_and_low_balance(self):
        pick, _ = self._pick({"c1", "c2"})
        self.assertIn(pick["cardId"], {"c1", "c2"})

    def test_nothing_payable(self):
        pick, skipped = self._pick(set())
        self.assertIsNone(pick)
        self.assertEqual(sorted(skipped), ["3333", "4444", "5555"])

    def test_balance_not_required_when_account_can_recharge(self):
        pick, _ = self._pick({"low"}, min_balance=0.0)
        self.assertEqual(pick["cardId"], "low")

    def _pick_kw(self, payable_ids, **kw):
        client = types.SimpleNamespace(list_cards=lambda **_: self.CARDS)
        with patch.object(sched, "_card_blacklist", return_value={"9999"}), \
             patch.object(sched, "_card_balance", side_effect=lambda c: c["balance"]), \
             patch.object(sub.random, "shuffle", lambda pool: None), \
             patch.object(sub, "log", lambda *a: None):
            return sub._pick_prep_card(client, self.DECLINES, 18.0,
                                       lambda _cl, c: c["cardId"] in payable_ids, **kw)

    def test_preferred_card_wins(self):
        pick, skipped = self._pick_kw({"c1", "c2"}, prefer="5555")
        self.assertEqual(pick["cardId"], "c2")
        self.assertEqual(skipped, [])

    def test_preferred_card_must_be_payable(self):
        """指定的卡地址不可付：不硬用，退回随机。"""
        pick, _ = self._pick_kw({"c1"}, prefer="5555")
        self.assertEqual(pick["cardId"], "c1")

    def test_excluded_tails_sit_out(self):
        """换卡再试：刚被拒过的卡这次不参与。"""
        pick, skipped = self._pick_kw({"c1", "c2", "dirty"}, exclude={"5555", "4444"})
        self.assertEqual(pick["cardId"], "dirty")     # 两张干净卡都被排除，只剩它
        self.assertEqual(skipped, [])

    def test_card_knobs_from_env(self):
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_CARD_TAIL": "537872713****9516",
                                     "ANT_SUBSCRIBE_EXCLUDE_TAILS": "5290，1022, abc, "}):
            prefer, exclude = sub._card_knobs()
        self.assertEqual((prefer, exclude), ("9516", {"5290", "1022"}))

    def test_attach_knob_from_env(self):
        """ANT_SUBSCRIBE_ATTACH=<profileId>：drive 接到在跑实例上，不新开、有登录态就跳过登录。"""
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_ATTACH": " 1fe19634-x "}):
            self.assertEqual(sub._attach_profile(), "1fe19634-x")
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_ATTACH": ""}):
            self.assertEqual(sub._attach_profile(), "")

    def test_funded_cards_honor_exclusion(self):
        cards = [_card("a", "1111", 30), _card("b", "2222", 30), _card("c", "3333", 3)]
        client = types.SimpleNamespace(list_cards=lambda **_: cards)
        with patch.object(sched, "_card_blacklist", return_value=set()), \
             patch.object(vf, "required_usd", return_value=18.0):
            self.assertEqual([c["cardId"] for c in sub._funded_cards(client, "537872****1111")],
                             ["b"])
            self.assertEqual(sub._funded_cards(client, "537872****1111", exclude_tails={"2222"}), [])


class PrepTest(unittest.TestCase):
    def _run(self, *, exits, cards, root=None):
        tmp = root or tempfile.mkdtemp()
        released = []
        client = types.SimpleNamespace(list_cards=lambda **_: cards)
        cfg = types.SimpleNamespace()
        acc = {"id": 148, "email": "a@b", "access_token": "tok", "password": "pw"}
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_LOG_ROOT": tmp}), \
             patch.object(sub, "load_account", return_value=acc), \
             patch.object(sub, "slot_conflict", return_value=(False, "")), \
             patch.object(tcs, "claim_next_promo_code", return_value={"code": "P1", "id": 7}), \
             patch.object(tcs, "fetch_1024proxy_ips", return_value=["a", "b"]), \
             patch.object(tcs, "release_promo_code", side_effect=lambda *a: released.append(a) or True), \
             patch.object(sched, "_verified_proxies_in_country", return_value=exits), \
             patch.object(sched, "_account_low_balance_threshold", return_value=20.0), \
             patch.object(sched, "_query_account_balance", return_value=18.87), \
             patch.object(sched, "_meta_json", return_value={}), \
             patch.object(sched, "_addr_is_payable", return_value=True), \
             patch.object(sched, "_card_blacklist", return_value=set()), \
             patch.object(sched, "_card_balance", side_effect=lambda c: c["balance"]), \
             patch.object(vc, "build_client_from_config", return_value=client), \
             patch.object(vf, "required_usd", return_value=18.0), \
             patch.object(vf, "ensure_funds") as fund:
            rc = sub.cmd_prep(148)
        state = None
        f = Path(tmp) / "ant-auto-148" / "state.json"
        if f.exists():
            state = json.loads(f.read_text(encoding="utf-8"))
        return rc, state, released, fund

    def test_prep_writes_state_and_skips_low_balance_card(self):
        cards = [_card("rich", "9516", 23.57), _card("poor", "1111", 3.0)]
        rc, state, released, fund = self._run(
            exits=["http://98.98.177.67:21048", "http://128.1.12.151:36905"], cards=cards)
        self.assertEqual(rc, 0)
        self.assertEqual(state["card_id"], "rich")           # 账户余额 18.87 充不起，只看卡内余额
        self.assertEqual(state["exit_hostport"], "98.98.177.67:21048")
        self.assertEqual(len(state["exits"]), 2)
        self.assertEqual(state["exclude_tails"], [])
        self.assertEqual((state["promo"], state["promo_id"]), ("P1", 7))
        self.assertEqual(released, [])
        fund.assert_not_called()

    def test_prep_releases_code_without_exit(self):
        rc, state, released, _ = self._run(exits=[], cards=[_card("rich", "9516", 50)])
        self.assertEqual(rc, 2)
        self.assertIsNone(state)
        self.assertEqual(len(released), 1)

    def test_prep_refuses_right_before_scheduler_slot(self):
        """离整点槽太近就不领码：领了又订不成，码白卡在 using。"""
        claimed = []
        cards = [_card("rich", "9516", 50)]
        tmp = tempfile.mkdtemp()
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_LOG_ROOT": tmp}), \
             patch.object(sub, "load_account", return_value={"id": 148, "email": "a@b",
                                                             "access_token": "tok"}), \
             patch.object(sub, "slot_conflict", return_value=(True, "20:00 是整点槽")), \
             patch.object(tcs, "claim_next_promo_code",
                          side_effect=lambda *a: claimed.append(a)) as claim, \
             patch.object(sub, "log", lambda *a: None):
            rc = sub.cmd_prep(148)
            self.assertEqual(rc, 2)
            claim.assert_not_called()            # 没领码
            with patch.dict(os.environ, {"ANT_SUBSCRIBE_IGNORE_SLOT": "1"}):
                rc_force = sub.cmd_prep(148)     # 强制启动：越过闸门走到领码
            self.assertEqual(claim.call_count, 1)
            self.assertEqual(rc_force, 2)        # 领码的 mock 返回 None，按"没码"退出

    def test_prep_rotates_browser_exit(self):
        """浏览器入口轮换：上一次用过的排后面，别一天到头打同一个粘性 IP。"""
        exits = ["http://98.98.177.67:21048", "http://98.98.177.67:21049",
                 "http://128.1.12.151:36905"]
        cards = [_card("rich", "9516", 50)]
        root = tempfile.mkdtemp()
        rc1, st1, _, _ = self._run(exits=exits, cards=cards, root=root)
        rc2, st2, _, _ = self._run(exits=exits, cards=cards, root=root)
        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(st1["exit_hostport"], "98.98.177.67:21048")
        self.assertEqual(st2["exit_hostport"], "98.98.177.67:21049")
        self.assertEqual(st2["exits"][0], "http://98.98.177.67:21049")


class _Clock:
    """假时钟：time() 返回 now，sleep(n) 把 now 往前拨 n。"""

    def __init__(self, start=1000.0):
        self.now = start

    def time(self):
        return self.now

    def sleep(self, sec):
        self.now += sec


class WaitFormTest(unittest.TestCase):
    """#236 首跑：开链后 30s 卡号框才出来，首版 _pay_frame 只等 6s 就判失败。"""

    def _patched(self, clock, logs):
        return (patch.object(sub.time, "time", clock.time),
                patch.object(sub.time, "sleep", clock.sleep),
                patch.object(sub, "log", lambda step, msg: logs.append(msg)))

    def test_pay_frame_keeps_waiting_until_form_shows(self):
        clock, logs, calls = _Clock(), [], []
        frame = object()

        def find(page, timeout_ms=0):
            calls.append(timeout_ms)
            clock.sleep(timeout_ms / 1000.0)     # 每轮真等满
            if len(calls) < 8:
                raise RuntimeError("等不到 Stripe Elements iframe（轮询 12 轮 / 6s，候选 0 个）")
            return frame

        p_time, p_sleep, p_log = self._patched(clock, logs)
        with patch("core.elements_checkout.find_elements_frame", find), \
                p_time, p_sleep, p_log:
            self.assertIs(sub._pay_frame(object()), frame)
        self.assertEqual(calls, [6000] * 8)      # 第 8 轮（≈42s）才出来也照等
        self.assertEqual(len(logs), 2)           # 15s 报一次进度（18s、36s）
        self.assertIn("支付表单", logs[0])

    def test_pay_frame_gives_up_at_deadline(self):
        clock, logs, calls = _Clock(), [], []

        def find(page, timeout_ms=0):
            calls.append(1)
            clock.sleep(6)
            raise RuntimeError("等不到 Stripe Elements iframe")

        p_time, p_sleep, p_log = self._patched(clock, logs)
        with patch("core.elements_checkout.find_elements_frame", find), \
                p_time, p_sleep, p_log:
            with self.assertRaises(RuntimeError):
                sub._pay_frame(object(), wait_sec=60)
        self.assertEqual(len(calls), 10)         # 60s / 6s 一轮

    def test_page_crash_does_not_end_the_wait(self):
        clock, logs, calls = _Clock(), [], []
        frame = object()

        def find(page, timeout_ms=0):
            calls.append(1)
            clock.sleep(6)
            if len(calls) < 3:
                raise RuntimeError("TargetClosedError: Page crashed")
            return frame

        p_time, p_sleep, p_log = self._patched(clock, logs)
        with patch("core.elements_checkout.find_elements_frame", find), \
                p_time, p_sleep, p_log:
            self.assertIs(sub._pay_frame(object()), frame)
        self.assertEqual(len(calls), 3)

    def test_addr_frame_waits_while_none(self):
        clock, logs, calls = _Clock(), [], []
        frame = object()

        def find(page, timeout_ms=0):
            calls.append(timeout_ms)
            clock.sleep(timeout_ms / 1000.0)
            return None if len(calls) < 3 else frame

        p_time, p_sleep, p_log = self._patched(clock, logs)
        with patch("core.elements_checkout.find_address_frame", find), \
                p_time, p_sleep, p_log:
            self.assertIs(sub._addr_frame(object()), frame)
        self.assertEqual(calls, [10000, 10000, 10000])

    def test_addr_frame_raises_after_deadline(self):
        clock, logs, calls = _Clock(), [], []

        def find(page, timeout_ms=0):
            calls.append(1)
            clock.sleep(10)
            return None

        p_time, p_sleep, p_log = self._patched(clock, logs)
        with patch("core.elements_checkout.find_address_frame", find), \
                p_time, p_sleep, p_log:
            with self.assertRaises(RuntimeError):
                sub._addr_frame(object(), wait_sec=25)
        self.assertEqual(len(calls), 3)


class _FakeAnt:
    """节点的 /api/runtime/active：按顺序给出状态，用完后重复最后一个。"""

    def __init__(self, states):
        self._states = list(states)
        self.calls = 0

    def active_profile(self):
        self.calls += 1
        state = self._states.pop(0) if len(self._states) > 1 else self._states[0]
        if isinstance(state, Exception):
            raise state
        return state


class NodeFreeTest(unittest.TestCase):
    """开实例前先等节点上别人的实例（注册/2FA 设置）结束。"""

    def _run(self, ant, wait_sec=180.0):
        clock, logs = _Clock(), []
        with patch.object(sub.time, "time", clock.time), \
                patch.object(sub.time, "sleep", clock.sleep), \
                patch.object(sub, "log", lambda step, msg: logs.append(msg)):
            return sub._wait_node_free(ant, wait_sec=wait_sec), logs

    def test_free_node_opens_immediately(self):
        ant = _FakeAnt([{"running": False}])
        ok, logs = self._run(ant)
        self.assertTrue(ok)
        self.assertEqual(ant.calls, 1)
        self.assertEqual(logs, [])

    def test_waits_for_other_instance_to_finish(self):
        other = {"running": True, "profileId": "b1ba94d1-29bb"}
        ant = _FakeAnt([other, other, {"running": False}])
        ok, logs = self._run(ant)
        self.assertTrue(ok)
        self.assertEqual(ant.calls, 3)
        self.assertEqual(len(logs), 2)
        self.assertIn("b1ba94d1", logs[0])

    def test_gives_up_waiting_after_timeout(self):
        ant = _FakeAnt([{"running": True, "profileId": "b1ba94d1-29bb"}])
        ok, logs = self._run(ant, wait_sec=30)
        self.assertFalse(ok)
        self.assertTrue(any("仍被占用" in m for m in logs))

    def test_status_error_does_not_block(self):
        ant = _FakeAnt([RuntimeError("tunnel down")])
        ok, _ = self._run(ant)
        self.assertTrue(ok)


class SnapshotTest(unittest.TestCase):
    def test_logs_url_and_page_text(self):
        page = FakePage(["https://chatgpt.com/checkout/openai_llc/oaics_abc"],
                        "正在准备您的套餐\n  second line  ")
        shots, logs = [], []
        with patch.object(sub, "_shot", lambda p, d, name: shots.append(name)), \
                patch.object(sub, "log", lambda step, msg: logs.append(msg)):
            sub._snapshot(page, Path("/tmp/x"), "90_fail")
        self.assertEqual(shots, ["90_fail"])
        self.assertIn("url=https://chatgpt.com/checkout/openai_llc/oaics_abc", logs[0])
        self.assertIn("正在准备您的套餐 second line", logs[0])

    def test_survives_dead_page(self):
        class Dead:
            @property
            def url(self):
                raise RuntimeError("Target closed")

            def inner_text(self, _sel, timeout=None):
                raise RuntimeError("Target closed")

        with patch.object(sub, "_shot", lambda p, d, name: None), \
                patch.object(sub, "log", lambda step, msg: None):
            sub._snapshot(Dead(), Path("/tmp/x"), "90_fail")


class HumanPacingTest(unittest.TestCase):
    """#240：脚本 30–45 秒填完就提交，两张卡都被拒；13 分钟后 Cloak 慢节奏一次就过。"""

    def test_human_typing_is_randomized_but_still_correct(self):
        el = FakeEl()
        with patch.object(sub.random, "randint", side_effect=lambda a, b: a), \
             patch.object(sub.random, "uniform", return_value=0.2):
            res = sub._type_digits(FakeFrame(el), "x", "4111111111111111",
                                   sleep=_no_sleep, human=True)
        self.assertTrue(res["ok"])
        self.assertEqual(el.value, "4111111111111111")
        self.assertEqual(len(el.parts), 6)       # 块长 3：5 个整块 + 1 位

    def test_default_typing_unchanged(self):
        el = FakeEl()
        res = sub._type_digits(FakeFrame(el), "x", "4111111111111111", sleep=_no_sleep)
        self.assertEqual([len(p) for p in el.parts], [4, 4, 4, 4])

    def test_pause_sleeps_random_span_with_heartbeat(self):
        page = FakePage(["https://chatgpt.com/checkout/x"])
        with patch.object(sub.random, "uniform", return_value=3.0), \
             patch.object(sub, "_sleep", return_value=None) as sl:
            self.assertEqual(sub._pause(page, 2, 5), 3.0)
        sl.assert_called_once_with(page, 3.0)

    def test_review_waits_out_the_difference(self):
        clock = _Clock()
        with patch.object(sub.time, "time", clock.time), \
             patch.object(sub.time, "sleep", clock.sleep), \
             patch.object(sub, "_scroll_review", lambda page: None), \
             patch.object(sub, "_sleep", return_value=None) as sl:
            self.assertEqual(sub._review_before_submit(object(), 1000.0, target=120.0), 120.0)
            clock.now = 1130.0
            self.assertEqual(sub._review_before_submit(object(), 1000.0, target=120.0), 0.0)
        sl.assert_called_once()                  # 第二次已经停够了，不再等

    def test_submit_window_is_human_length(self):
        lo, hi = sub.HUMAN_SUBMIT_SEC
        self.assertGreaterEqual(lo, 90.0)
        self.assertGreater(hi, lo)


class SubmitPage:
    """结账页替身：evaluate 依序吐出按钮状态，locator/mouse 记录动作。"""

    def __init__(self, states, *, crash_after_click=False, box=True):
        self.states = list(states)         # 用完后重复最后一个
        self.actions = []
        self.crash_after_click = crash_after_click
        self.has_box = box
        self.mouse = self

    def evaluate(self, _js):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def move(self, x, y, steps=1):
        self.actions.append(("move", steps))

    def down(self):
        pass

    def up(self):
        self.actions.append(("mouse",))
        self.states.append("off||")        # 点上了：按钮转圈
        if self.crash_after_click:
            self.crash_after_click = False
            raise RuntimeError("TargetClosedError: Page crashed")

    def locator(self, _sel):
        return self

    @property
    def first(self):
        return self

    def scroll_into_view_if_needed(self, timeout=None):
        pass

    def bounding_box(self):
        return {"x": 100.0, "y": 200.0, "width": 300.0, "height": 60.0} if self.has_box else None

    def click(self, timeout=None, force=False):
        self.actions.append(("locator",))
        self.states.append("off||")


class ClickSubmitTest(unittest.TestCase):
    """提交必须恰好一次，且点了要确认页面开始处理。"""

    def _click(self, page):
        clock = _Clock()
        with patch.object(sub.time, "time", clock.time), \
             patch.object(sub.time, "sleep", clock.sleep), \
             patch.object(sub.random, "uniform", return_value=0.5), \
             patch.object(sub.random, "randint", return_value=20):
            sub._click_submit(page)
        return clock

    def test_mouse_click_starts_processing(self):
        page = SubmitPage(["on|Subscribe||"])
        self._click(page)
        self.assertEqual(page.actions, [("move", 20), ("mouse",)])

    def test_falls_back_to_locator_when_mouse_click_misses(self):
        class Miss(SubmitPage):
            def up(self):
                self.actions.append(("mouse",))     # 点了但没点上，状态不变
        page = Miss(["on|Subscribe||"])
        clock = self._click(page)
        self.assertEqual(page.actions, [("move", 20), ("mouse",), ("locator",)])
        self.assertGreaterEqual(clock.now - 1000.0, 6.0)   # 先等了 6s 才退回 locator

    def test_crash_after_click_does_not_click_twice(self):
        page = SubmitPage(["on|Subscribe||"], crash_after_click=True)
        self._click(page)
        self.assertEqual(page.actions, [("move", 20), ("mouse",)])

    def test_no_box_uses_locator(self):
        page = SubmitPage(["on|Subscribe||"], box=False)
        self._click(page)
        self.assertEqual(page.actions, [("locator",)])

    def test_uncertain_when_page_never_starts(self):
        class Dead(SubmitPage):
            def up(self):
                self.actions.append(("mouse",))

            def click(self, timeout=None, force=False):
                self.actions.append(("locator",))    # 点了，页面毫无反应
        page = Dead(["on|Subscribe||"])
        with self.assertRaises(sub.SubmitUncertain):
            self._click(page)
        self.assertEqual(page.actions[-1], ("locator",))

    def test_dialog_counts_as_started(self):
        """优惠被拒弹窗：按钮没变禁用，但弹了窗 = 已提交、有结果了。"""
        page = SubmitPage(["on|Subscribe||"])
        page.states.append("on|Subscribe||dialog:This offer can’t be applied")
        self._click(page)
        self.assertEqual(page.actions, [("move", 20), ("mouse",)])


class ExitAndSlotTest(unittest.TestCase):
    def test_goto_tolerates_navigation_timeout(self):
        """#268：chatgpt.com 已登录页全渲染出来，只是 domcontentloaded 45s 没触发。"""
        class P:
            url = "https://chatgpt.com/"

            def goto(self, url, wait_until=None, timeout=None):
                raise RuntimeError("Page.goto: Timeout 45000ms exceeded.")

        with patch.object(sub.time, "sleep", _no_sleep):
            self.assertEqual(sub._goto(P(), "https://chatgpt.com/"), "https://chatgpt.com/")

    def test_goto_still_raises_real_errors(self):
        class P:
            url = "about:blank"

            def goto(self, url, wait_until=None, timeout=None):
                raise ValueError("真的错了")

        with self.assertRaises(ValueError):
            sub._goto(P(), "https://chatgpt.com/")

    def test_alive_exits_first(self):
        alive = lambda hp, timeout=12.0: hp.endswith(":2") or hp.endswith(":3")  # noqa: E731
        with patch.object(sub, "_exit_alive", alive):
            out = sub._order_exits_by_liveness(
                ["http://1.1.1.1:1", "http://2.2.2.2:2", "http://3.3.3.3:3", "http://4.4.4.4:4"])
        self.assertEqual(out, ["http://2.2.2.2:2", "http://3.3.3.3:3",
                               "http://1.1.1.1:1", "http://4.4.4.4:4"])

    def test_liveness_probe_failure_keeps_order(self):
        with patch.object(sub, "_exit_alive", side_effect=RuntimeError("boom")):
            out = sub._order_exits_by_liveness(["http://1.1.1.1:1", "http://2.2.2.2:2"])
        self.assertEqual(out, ["http://1.1.1.1:1", "http://2.2.2.2:2"])

    def test_browser_exit_rotation_uses_history(self):
        tmp = tempfile.mkdtemp()
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_LOG_ROOT": tmp}):
            sub._remember_browser_exit("98.98.177.67:21048")
            sub._remember_browser_exit("128.1.12.151:36905")
            out = sub._rotate_browser_exit([
                "http://98.98.177.67:21048", "http://98.98.177.67:21049",
                "http://128.1.12.151:36905", "http://128.1.12.151:36906"])
            sub._remember_browser_exit("98.98.177.67:21049")
        self.assertEqual([e.rsplit("//", 1)[-1] for e in out],
                         ["98.98.177.67:21049", "128.1.12.151:36906",
                          "98.98.177.67:21048", "128.1.12.151:36905"])
        self.assertEqual(json.loads((Path(tmp) / sub.EXIT_HISTORY).read_text(encoding="utf-8")),
                         ["98.98.177.67:21048", "128.1.12.151:36905", "98.98.177.67:21049"])

    def test_browser_loc_from_cf_trace(self):
        class P:
            def __init__(self, txt):
                self.txt = txt

            def evaluate(self, _js):
                return self.txt

        self.assertEqual(sub._browser_loc(P("fl=x\nh=chatgpt.com\nip=1.2.3.4\nts=1\nloc=EG\n")), "EG")
        self.assertEqual(sub._browser_loc(P("loc=us\nts=1\n")), "US")
        self.assertEqual(sub._browser_loc(P("")), "")

    def test_session_state_is_bounded(self):
        """#269：出口 36906 上 /api/auth/session 永不返回，evaluate 等 Promise 没有超时，
        drive 挂死。超时必须放在 JS 里，返回 timeout 让上层换出口。"""
        class P:
            def __init__(self, val):
                self.val, self.js = val, ""

            def evaluate(self, js):
                self.js = js
                if isinstance(self.val, Exception):
                    raise self.val
                return self.val

        for val, want in (("ok", "ok"), ("anon", "anon"), ("timeout", "timeout"),
                          (RuntimeError("Target closed"), "anon")):
            self.assertEqual(sub._session_state(P(val)), want)
        p = P("ok")
        sub._session_state(p, timeout_ms=1234)
        self.assertIn("res('timeout'), 1234", p.js)      # 超时值真的传进了页面
        self.assertTrue(sub._session_ok(P("ok")))
        self.assertFalse(sub._session_ok(P("timeout")))

    def test_session_js_is_a_plain_arrow_not_an_iife(self):
        """2026-12-02 #275：`(() => new Promise(...))()` 自执行形态被 Playwright 当成函数体，
        拿到 Promise 又去调用，抛 not a function，_session_state 吞成 anon——好 session 全被
        误判成"为空"。必须是裸箭头函数，由 Playwright 自己调用。"""
        js = (sub._SESSION_JS % 15000).strip()
        self.assertTrue(js.startswith("() => new Promise("))
        self.assertFalse(js.endswith("())"))             # 结尾不能是自执行调用
        self.assertNotIn("})())", js)

    def test_slot_guard(self):
        import datetime as dt
        tz8 = dt.timezone(dt.timedelta(hours=8))
        now = dt.datetime(2026, 12, 2, 19, 55, tzinfo=tz8)
        with patch.object(sched, "is_enabled", return_value=True), \
             patch.object(sched, "next_run_at",
                          side_effect=lambda n=None: (n or now) + dt.timedelta(minutes=5)):
            conflict, why = sub.slot_conflict(now)
            self.assertTrue(conflict)
            self.assertIn("20:00", why)
        with patch.object(sched, "is_enabled", return_value=True), \
             patch.object(sched, "next_run_at",
                          side_effect=lambda n=None: (n or now) + dt.timedelta(minutes=30)):
            self.assertEqual(sub.slot_conflict(now), (False, ""))
        with patch.object(sched, "is_enabled", return_value=False):
            self.assertEqual(sub.slot_conflict(now), (False, ""))


class CaptureConfirmTest(unittest.TestCase):
    """2026-12-02 #274 / 12-03 #273：确认接口的返回体要点击后当场读；点击被吞（连 token
    请求都没发）要能识别出来，让主流程重点一次。"""

    class _Resp:
        request = types.SimpleNamespace(resource_type="fetch")

        def __init__(self, url, status=200, body="{}", text_exc=None):
            self.url, self.status, self._body, self._exc = url, status, body, text_exc

        def text(self):
            if self._exc:
                raise self._exc
            return self._body

    def _cm(self, value=None, raise_on_exit=None):
        class CM:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                if raise_on_exit:
                    raise raise_on_exit
                return False

        cm = CM()
        cm.value = value
        return cm

    def _page(self, cm_factory, seen=None, fire=None):
        page = types.SimpleNamespace(listeners=[])

        def expect_response(pred, timeout=None):
            if seen is not None:
                seen.update(p=pred, t=timeout)
            return cm_factory()

        def on(event, handler):
            page.listeners.append((event, handler))
            if fire is not None:
                fire(handler)                 # 模拟点击过程中来的响应

        page.expect_response = expect_response
        page.on = on
        page.remove_listener = lambda event, handler: page.listeners.remove((event, handler))
        return page

    def _run(self, page, click):
        logs = []
        with patch.object(sub, "log", lambda step, msg: logs.append((step, msg))):
            return sub._capture_confirm(page, click), logs

    CONFIRM = "https://chatgpt.com/backend-api/payments/checkout/confirm"
    TOKEN = "https://api.stripe.com/v1/confirmation_tokens"

    def test_confirm_body_logged_eagerly_with_numbers_masked(self):
        resp = self._Resp(self.CONFIRM, body='{"error":"card_declined","pi":"pi_3Tq1234567890123"}')
        page = self._page(lambda: self._cm(resp))
        clicked = []
        got, logs = self._run(page, lambda: clicked.append(1))
        self.assertEqual(clicked, [1])
        self.assertIs(got, resp)
        self.assertEqual(logs, [("net", '[200] ' + self.CONFIRM + ' :: {"error":"card_declined","pi":"pi_3Tq<num>"}')])
        self.assertEqual(page.listeners, [])              # 监听器摘干净

    def test_predicate_only_matches_confirm_xhr(self):
        seen, fired = {}, {}

        def fire(handler):
            fired["h"] = handler

        page = self._page(lambda: self._cm(None, RuntimeError("Timeout 60000ms exceeded")), seen, fire)
        got, logs = self._run(page, lambda: None)
        self.assertIsNone(got)                            # 什么都没来：点击被吞
        self.assertEqual(seen["t"], 60000)
        r = types.SimpleNamespace(url=self.CONFIRM, request=types.SimpleNamespace(resource_type="fetch"))
        self.assertTrue(seen["p"](r))
        r2 = types.SimpleNamespace(url=self.CONFIRM, request=types.SimpleNamespace(resource_type="document"))
        self.assertFalse(seen["p"](r2))
        r3 = types.SimpleNamespace(url=self.TOKEN, request=types.SimpleNamespace(resource_type="fetch"))
        self.assertFalse(seen["p"](r3))                  # token 不算 confirm

    def test_token_only_means_flow_started(self):
        seen = {}
        page = self._page(lambda: self._cm(None, RuntimeError("Timeout 60000ms exceeded")), seen,
                          fire=lambda h: h(self._Resp(self.TOKEN, body='{"id":"ctoken_1Tq1234567890"}')))
        got, logs = self._run(page, lambda: None)
        self.assertIsNotNone(got)                        # 流程已启动，交给 settle
        self.assertIn("confirmation_tokens", got.url)
        self.assertEqual(logs, [])                       # 不把 token 当确认返回体记

    def test_unreadable_confirm_body_is_logged_not_fatal(self):
        resp = self._Resp(self.CONFIRM, status=500, text_exc=RuntimeError("Target closed"))
        got, logs = self._run(self._page(lambda: self._cm(resp)), lambda: None)
        self.assertIs(got, resp)
        self.assertTrue(any("读不到" in m for _, m in logs))

    def test_submit_uncertain_propagates_and_listener_removed(self):
        page = self._page(lambda: self._cm(None))
        with patch.object(sub, "log", lambda step, msg: None):
            with self.assertRaises(sub.SubmitUncertain):
                sub._capture_confirm(page, lambda: (_ for _ in ()).throw(sub.SubmitUncertain()))
        self.assertEqual(page.listeners, [])

    def test_idle_submit_detection_is_language_agnostic(self):
        """#278：浏览器登录后结账页是中文，按钮文案是"订阅"，按 Subscribe 匹配会漏判。"""
        for st, want in (("on|Subscribe|false|", True), ("on|订阅|false|", True),
                         ("off|Subscribe|true|", False), ("on|订阅|false|dialog:xxx", False),
                         ("gone", False)):
            with patch.object(sub, "_submit_state", lambda p, st=st: st):
                self.assertEqual(sub._idle_submit(None), want, st)

    def test_page_says_outcome_guards_the_not_submitted_verdict(self):
        P = types.SimpleNamespace
        self.assertFalse(sub._page_says_outcome(P(url="https://chatgpt.com/checkout/x",
                                                  inner_text=lambda sel: "Configure your plan 订阅 EGP 920")))
        self.assertTrue(sub._page_says_outcome(P(url="https://chatgpt.com/checkout/x",
                                                 inner_text=lambda sel: "Payment was not approved")))
        self.assertTrue(sub._page_says_outcome(P(url="https://chatgpt.com/payments/success-team?x=1",
                                                 inner_text=lambda sel: "")))
        def boom(sel):
            raise RuntimeError("Target closed")
        self.assertTrue(sub._page_says_outcome(P(url="https://chatgpt.com/checkout/x", inner_text=boom)))

    def test_browser_login_first_knob(self):
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_BROWSER_LOGIN": "1"}):
            self.assertTrue(sub._browser_login_first())
        with patch.dict(os.environ, {"ANT_SUBSCRIBE_BROWSER_LOGIN": "0"}):
            self.assertFalse(sub._browser_login_first())


class ChatPasswordTest(unittest.TestCase):
    """2026-12-03 #270：浏览器登录链拿邮箱密码去填 ChatGPT 密码页，页面报"密码不正确"。"""

    def test_prefers_registration_password_over_mailbox_password(self):
        acc = {"password": "mailpass12", "totp_secret": "x",
               "extra_json": json.dumps({"registration_password": "gptpass12345678"})}
        self.assertEqual(sub._chat_password(acc), "gptpass12345678")
        acc2 = {"password": "mailpass12", "extra_json": {"registration_password": "  gpt9  "}}
        self.assertEqual(sub._chat_password(acc2), "gpt9")
        self.assertEqual(sub._chat_password({"password": "mailpass12", "extra_json": "bad{"}), "")
        self.assertEqual(sub._chat_password({"password": "mailpass12"}), "")


class NetTapTest(unittest.TestCase):
    """被拒时把确认接口的返回体留进日志——否则只有一句 not approved，没法查原因。"""

    def _resp(self, url, rtype="fetch", status=200, body="{}"):
        class R:
            request = types.SimpleNamespace(resource_type=rtype)

            def __init__(self):
                self.status, self.url = status, url

            def text(self):
                return body
        return R()

    def test_records_payment_calls_and_masks_long_digits(self):
        tap = sub._NetTap()
        page = types.SimpleNamespace(on=lambda ev, h: setattr(page, "h", h))
        tap.attach(page)
        page.h(self._resp("https://chatgpt.com/backend-api/payments/checkout/x/confirm",
                          status=402,
                          body='{"error":{"code":"card_declined"},"pi":"pi_1234567890123456789012"}'))
        page.h(self._resp("https://chatgpt.com/backend-api/me"))              # 不相关
        page.h(self._resp("https://js.stripe.com/v3/x.js", rtype="script"))   # 不是 XHR
        rows = tap.drain()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1]), (402, "https://chatgpt.com/backend-api/payments/checkout/x/confirm"))
        self.assertIn("<num>", rows[0][2])
        self.assertIn("card_declined", rows[0][2])

    def test_unreadable_body_does_not_break(self):
        class R:
            request = types.SimpleNamespace(resource_type="fetch")
            status, url = 500, "https://chatgpt.com/backend-api/payments/x"

            def text(self):
                raise RuntimeError("Target closed")
        tap = sub._NetTap()
        tap._on_response(R())
        self.assertIn("读不到返回体", tap.drain()[0][2])

    def test_dump_logs(self):
        tap = sub._NetTap()
        tap.rows.append((402, "u", "b"))
        logs = []
        with patch.object(sub, "log", lambda step, msg: logs.append(msg)):
            tap.dump("net")
        self.assertIn("[402] u :: b", logs[0])


class _AuthPage:
    """auth.openai.com 的替身：按剧本回放 (url, 探测状态)；每次点击推进一格。"""

    ENTRY = {"email": False, "pwd": False, "otp": False, "pwlink": False, "entry": True}
    EMAIL = {"email": True, "pwd": False, "otp": False, "pwlink": False, "entry": False}

    def __init__(self, plan):
        self.plan = list(plan)          # [(host, path, 状态), ...]
        self.i = 0
        self.typed = []
        self.clicks = 0

    def _cur(self):
        return self.plan[min(self.i, len(self.plan) - 1)]

    @property
    def url(self):
        host, path, _ = self._cur()
        return f"https://{host}{path}"

    def evaluate(self, _js):
        host, path, st = self._cur()
        return dict(st, host=host, path=path)

    def _advance(self):
        self.clicks += 1
        self.i += 1

    def get_by_text(self, _text, exact=False):
        return types.SimpleNamespace(first=types.SimpleNamespace(click=lambda **_k: self._advance()))

    def locator(self, css):
        page = self

        class First:
            def is_visible(self, timeout=None):
                return True

            def fill(self, _v):
                pass

            def type(self, text, delay=None):
                page.typed.append((css, text))

            def click(self, timeout=None, force=False):
                page._advance()

        return types.SimpleNamespace(first=First())

    keyboard = types.SimpleNamespace(press=lambda key: None)


class LoginBounceTest(unittest.TestCase):
    """2026-12-02 #269：提交邮箱后被 auth 打回「你的会话已结束」入口页，
    状态机一个分派都不命中，空转到 5 分钟超时。"""

    def _login(self, page, session=None):
        clock = _Clock()
        logs = []
        session = session or (lambda p: "ok" if p.url.startswith("https://chatgpt.com/") else "anon")
        with patch.object(sub.time, "time", clock.time), \
             patch.object(sub.time, "sleep", clock.sleep), \
             patch.object(sub, "_goto", lambda p, u: p.url), \
             patch.object(sub, "_sleep", lambda p, s, **k: clock.sleep(s)), \
             patch.object(sub, "_wait_challenge", lambda p, s: None), \
             patch.object(sub, "_session_state", session), \
             patch.object(sub, "log", lambda step, msg: logs.append(msg)):
            return sub._login(page, "a@b", "pw", "", ""), logs

    def test_bounced_back_to_entry_retries_then_lands(self):
        E, M = _AuthPage.ENTRY, _AuthPage.EMAIL
        page = _AuthPage([("auth.openai.com", "/log-in", E),   # 入口：点「登录」
                          ("auth.openai.com", "/log-in", M),   # 邮箱页：填邮箱提交
                          ("auth.openai.com", "/log-in", E),   # 被打回入口页
                          ("auth.openai.com", "/log-in", M),   # 重来：再填邮箱提交
                          ("chatgpt.com", "/", {})])
        ok, logs = self._login(page)
        self.assertTrue(ok)
        self.assertEqual([t for _, t in page.typed], ["a@b", "a@b"])
        self.assertIn("提交邮箱后被 auth 打回入口页，重来一轮", logs)

    def test_gives_up_after_three_bounces(self):
        E, M = _AuthPage.ENTRY, _AuthPage.EMAIL
        page = _AuthPage([("auth.openai.com", "/log-in", E), ("auth.openai.com", "/log-in", M)]
                         + [("auth.openai.com", "/log-in", E), ("auth.openai.com", "/log-in", M)] * 4)
        ok, logs = self._login(page)
        self.assertFalse(ok)
        self.assertEqual(len(page.typed), 4)          # 首次 + 3 轮重来
        self.assertTrue(any("被打回入口页，登录失败" in m for m in logs))

    def test_password_submitted_once_then_gives_up(self):
        """旧逻辑在密码页每轮重新提交（#269：8 秒一次连交 6 次，再下去就是"尝试次数过多"）。
        现在只交一次，过不去就把页面文字留下并收手。"""
        E, M = _AuthPage.ENTRY, _AuthPage.EMAIL
        PW = {"email": False, "pwd": True, "otp": False, "pwlink": False, "entry": False}
        page = _AuthPage([("auth.openai.com", "/log-in", E),
                          ("auth.openai.com", "/log-in", M),
                          ("auth.openai.com", "/log-in/password", PW)])
        ok, logs = self._login(page)
        self.assertFalse(ok)
        self.assertEqual([t for _, t in page.typed], ["a@b", "pw"])     # 密码只输了一次
        self.assertTrue(any("密码提交后仍停在密码页" in m for m in logs))

    def test_password_then_totp_lands(self):
        E, M = _AuthPage.ENTRY, _AuthPage.EMAIL
        PW = {"email": False, "pwd": True, "otp": False, "pwlink": False, "entry": False}
        OTP = {"email": False, "pwd": False, "otp": True, "pwlink": False, "entry": False}
        page = _AuthPage([("auth.openai.com", "/log-in", E), ("auth.openai.com", "/log-in", M),
                          ("auth.openai.com", "/log-in/password", PW),
                          ("auth.openai.com", "/mfa-challenge", OTP),
                          ("chatgpt.com", "/", {})])
        clock = _Clock()
        with patch.object(sub.time, "time", clock.time), \
             patch.object(sub.time, "sleep", clock.sleep), \
             patch.object(sub, "_goto", lambda p, u: p.url), \
             patch.object(sub, "_sleep", lambda p, s, **k: clock.sleep(s)), \
             patch.object(sub, "_wait_challenge", lambda p, s: None), \
             patch.object(sub, "_session_state", lambda p: "ok" if p.url.startswith("https://chatgpt.com/") else "anon"), \
             patch.object(sub, "log", lambda step, msg: None):
            self.assertTrue(sub._login(page, "a@b", "pw", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", ""))

    def test_landing_session_probed_again_before_giving_up(self):
        """2026-12-02 #275：TOTP 过后落地 chatgpt.com，第一下没探到 session 就回头重登，
        而同一实例事后单步复探 session 是好的。落地后要多探几轮。"""
        probes = []
        def session(p):
            if not p.url.startswith("https://chatgpt.com/"):
                return "anon"
            probes.append(1)
            return ["timeout", "anon", "ok"][min(len(probes) - 1, 2)]
        page = _AuthPage([("chatgpt.com", "/", {})])
        ok, logs = self._login(page, session)
        self.assertTrue(ok)
        self.assertEqual(len(probes), 3)
        self.assertEqual(page.typed, [])                      # 没有回头重登
        self.assertTrue(any("还没就绪（timeout）" in m for m in logs))

    def test_account_picker_page_continues_login(self):
        """回登录页时 auth 记着这个号，弹「选择账号」页：点本账号一下就接着落地。"""
        E = _AuthPage.ENTRY
        land = {"n": 0}
        def session(p):
            if p.url.startswith("https://chatgpt.com/"):
                land["n"] += 1
                return "ok" if land["n"] > 4 else "anon"    # 首次落地 4 探全空，第二次落地才有
            return "anon"
        page = _AuthPage([("chatgpt.com", "/", {}),                       # 开场 goto 的占位
                          ("chatgpt.com", "/", {}),                       # TOTP 后首次落地
                          ("auth.openai.com", "/choose-an-account", E),  # 回登录页 → 选择账号页
                          ("chatgpt.com", "/", {})])                      # 点完账号落地
        def goto(p, u):                       # 导航到登录页 = 剧本推进一格（模拟 auth 弹选择账号页）
            if "auth.openai.com/log-in" in u:
                p._advance()
            return p.url
        clock = _Clock()
        logs = []
        with patch.object(sub.time, "time", clock.time), \
             patch.object(sub.time, "sleep", clock.sleep), \
             patch.object(sub, "_goto", goto), \
             patch.object(sub, "_sleep", lambda p, s, **k: clock.sleep(s)), \
             patch.object(sub, "_wait_challenge", lambda p, s: None), \
             patch.object(sub, "_session_state", session), \
             patch.object(sub, "log", lambda step, msg: logs.append(msg)):
            self.assertTrue(sub._login(page, "a@b", "pw", "", ""))
        self.assertEqual(page.i, 3)                          # 走到了最后一次落地
        self.assertEqual(page.typed, [])                     # 没再输邮箱/密码/OTP
        self.assertTrue(any("已点本账号" in m for m in logs))


class BrowserProxyTest(unittest.TestCase):
    STATE = {"exit_hostport": "98.98.177.67:21048"}

    def test_direct_by_default(self):
        with patch.object(sub, "borrow_mode", return_value=False):
            self.assertEqual(sub.browser_proxy(self.STATE), "http://98.98.177.67:21048")

    def test_borrow_mode(self):
        with patch.object(sub, "borrow_mode", return_value=True):
            self.assertEqual(sub.browser_proxy(self.STATE), sub.BORROW_PROXY)


class LandingGuardTest(unittest.TestCase):
    """落地时的几条硬约束。按模块自身位置找文件——测试文件被 docker cp 到容器的
    /tmp 时，parents[1] 不再是项目根。"""

    CORE = Path(sub.__file__).resolve().parent
    SCRIPT = CORE.parent / "scripts" / "ant_auto_subscribe.sh"

    def test_no_stale_scheduler_import(self):
        # 2026-11-29 调度器的 _pick_balanced 改名成 _pick_card，生产上只存在于 /opt 的
        # 旧版 ant_subscribe.py 还在引用它，prep 一跑就 ImportError。
        src = (self.CORE / "ant_subscribe.py").read_text(encoding="utf-8")
        self.assertNotIn("_pick_balanced", src)

    def test_gpu_disabled_by_default(self):
        self.assertEqual(sub.EXTRA_LAUNCH_ARGS, ["--disable-gpu"])

    def test_orchestration_has_no_ssh_borrow(self):
        if not self.SCRIPT.exists():
            self.skipTest("容器里没有挂载 scripts/（编排脚本只在宿主机）")
        src = self.SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("17004", src)
        self.assertIn("/api/health", src)

    def test_cdp_tool_shot_dir_not_hardcoded(self):
        src = (self.CORE / "ant_cdp_tool.py").read_text(encoding="utf-8")
        self.assertNotIn("ant-manual-153", src)

    def test_scheduler_and_script_share_the_node_lock(self):
        """调度器靠这把锁知道 Ant 在节点上订着（整点槽让行），两边路径必须一致。"""
        self.assertEqual(sched.ANT_LOCK_FILE, sub.LOCK_FILE)


if __name__ == "__main__":
    unittest.main()
