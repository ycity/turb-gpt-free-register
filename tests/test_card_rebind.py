# -*- coding: utf-8 -*-
"""换绑支付卡（admin.openai.com 账单页）的接口与服务测试。

背景（2026-11-19 实测）：换绑 = 管理后台加新卡（Stripe Elements +
hCaptcha Enterprise 自动打码）→ 设默认 → 删旧卡；默认目标卡取
AUTO_SUBSCRIBE_CARD_BLACKLIST 黑名单牺牲卡。
"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import db  # noqa: E402

SEED = [{
    "id": 9201,
    "email": "rebind-test@outlook.com",
    "access_token": "tok",
    "email_source": "outlook",
    "paid_at": "2026-11-19T00:00:00",
    "pay_card_label": "VCC-5762",
    "paid_workspace_account_id": "ws-1234",
    "registration_password": "Pwd!AlreadySet123",
    "totp_secret": "ABC",
    "extra_json": json.dumps({"user": {"email": "rebind-test@outlook.com"}}),
}]


class _TempDbTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        accounts_path = root / "accounts.json"
        accounts_path.write_text(json.dumps(SEED), encoding="utf-8")
        patches = [
            patch.object(db, "_ACCOUNTS_JSON", accounts_path),
            patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy_accounts.json"),
            patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
            patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
            patch.object(db, "_OUTLOOK_JSON", root / "outlook.json"),
            patch.object(db, "_GENERIC_API_EMAIL_JSON", root / "api_emails.json"),
            patch.object(db, "_GENERIC_API_EMAIL_TXT", root / "api_emails.txt"),
            patch.object(db, "_JOBS_JSON", root / "jobs.json"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.acc_id = 9201
        self.assertIsNotNone(db.get_account(self.acc_id))


class DbRebindStateTest(_TempDbTestCase):
    def test_claim_stale_and_recover(self):
        self.assertTrue(db.claim_account_card_rebind(self.acc_id, "manual"))
        self.assertFalse(db.claim_account_card_rebind(self.acc_id, "manual"))
        self.assertTrue(db.mark_account_card_rebind_running(self.acc_id))
        interrupted = db.recover_interrupted_card_rebinds()
        self.assertEqual(len(interrupted), 1)
        row = db.get_account(self.acc_id)
        self.assertEqual(row["card_rebind_status"], "failed")
        self.assertIn("中断", row["card_rebind_error"])

    def test_success_forces_pay_card_label(self):
        """换绑成功必须覆盖 pay_card_label——换绑后的扣款卡才是对账要看的。"""
        db.claim_account_card_rebind(self.acc_id, "manual")
        ok = db.update_account_card_rebind(self.acc_id, {
            "ok": True, "status": "success", "card_label": "VCC-5931",
            "message": "已换绑到 VCC-5931"})
        self.assertTrue(ok)
        row = db.get_account(self.acc_id)
        self.assertEqual(row["card_rebind_status"], "success")
        self.assertEqual(row["pay_card_label"], "VCC-5931",
                         "换绑成功后 pay_card_label 没有被覆盖")

    def test_first_pay_semantics_still_no_overwrite(self):
        """force 默认 False：首次支付记录的语义不变。"""
        self.assertFalse(db.set_account_pay_card(self.acc_id, "VCC-9999"))
        self.assertEqual(db.get_account(self.acc_id)["pay_card_label"], "VCC-5762")
        self.assertTrue(db.set_account_pay_card(self.acc_id, "VCC-8888", force=True))

    def test_failure_keeps_old_label(self):
        db.claim_account_card_rebind(self.acc_id, "manual")
        db.update_account_card_rebind(self.acc_id, {"ok": False, "status": "failed", "error": "boom"})
        row = db.get_account(self.acc_id)
        self.assertEqual(row["card_rebind_status"], "failed")
        self.assertEqual(row["pay_card_label"], "VCC-5762", "失败不该动扣款卡记录")

    def test_status_projection(self):
        db.claim_account_card_rebind(self.acc_id, "manual")
        snapshot = db.list_account_plan_check_statuses()
        item = next(x for x in snapshot["items"] if x["id"] == self.acc_id)
        self.assertEqual(item.get("card_rebind_status"), "queued")


class TargetCardTest(unittest.TestCase):
    def test_blacklist_default_prefers_active_blacklisted(self):
        """未指定卡时取黑名单里第一张 ACTIVE 的 VCC 卡。"""
        from core import card_rebind_service as svc
        client = MagicMock()
        client._is_active.side_effect = lambda c: c.get("cardStatus") == "ACTIVE"
        client.list_cards.return_value = [
            {"cardId": "c1", "cardNoMask": "****1111", "last4": "1111", "cardStatus": "ACTIVE"},
            {"cardId": "c2", "cardNoMask": "****5931", "last4": "5931", "cardStatus": "ACTIVE"},
            {"cardId": "c3", "cardNoMask": "****8361", "last4": "8361", "cardStatus": "FROZEN"},
        ]
        client.card_secrets.return_value = {
            "number": "5111111111115931", "exp_month": "12", "exp_year": "2030", "cvc": "123"}
        with patch("core.vcc_client.build_client_from_config", return_value=client), \
             patch.object(svc, "_blacklist_last4s", return_value={"5931", "8361"}):
            card = svc.resolve_target_card("")
        self.assertEqual(card["card_id"], "c2")
        self.assertEqual(card["label"], "VCC-5931")
        self.assertEqual(card["last4"], "5931")
        self.assertEqual(card["exp_year"], "30", "Stripe 年份框要两位")

    def test_no_blacklist_card_active_raises(self):
        from core import card_rebind_service as svc
        client = MagicMock()
        client._is_active.return_value = False
        client.list_cards.return_value = []
        with patch("core.vcc_client.build_client_from_config", return_value=client), \
             patch.object(svc, "_blacklist_last4s", return_value={"5931"}):
            with self.assertRaises(ValueError):
                svc.resolve_target_card("")

    def test_target_card_beyond_first_page(self):
        """指定卡落在第 2 页也要找得到（2026-12-11 账户 53 张卡，5290 是最早的一张）。"""
        from core import card_rebind_service as svc
        from core.vcc_client import VccClient
        client = VccClient("k", "s")
        pages = {
            1: {"list": [{"cardId": "c%d" % i, "last4": "%04d" % i, "cardStatus": "ACTIVE"}
                         for i in range(50)], "total": 53},
            2: {"list": [{"cardId": "x1", "last4": "9636", "cardStatus": "ACTIVE"},
                         {"cardId": "x2", "last4": "5762", "cardStatus": "CANCELLED"},
                         {"cardId": "a463", "last4": "5290", "cardStatus": "ACTIVE"}], "total": 53},
        }
        client.post = lambda path, payload=None: dict(pages[(payload or {})["pageNum"]])
        client.card_secrets = lambda card_id: {
            "number": "5111111111115290", "exp_month": "12", "exp_year": "2030", "cvc": "123"}
        with patch("core.vcc_client.build_client_from_config", return_value=client):
            card = svc.resolve_target_card("a463")
        self.assertEqual((card["card_id"], card["label"], card["last4"], card["exp_year"]),
                         ("a463", "VCC-5290", "5290", "30"))


class AdminBillingPageTest(unittest.TestCase):
    def test_billing_url(self):
        from core.admin_billing import billing_url
        self.assertEqual(
            billing_url("ws-1", "MyTeam"),
            "https://admin.openai.com/workspace/ws-1/billing?workspace=MyTeam")
        self.assertEqual(
            billing_url("ws-1"),
            "https://admin.openai.com/workspace/ws-1/billing?workspace=myteam")

    def test_read_payment_methods_parses_text(self):
        from core import admin_billing as ab
        page = MagicMock()
        page.evaluate.return_value = (
            "お支払い方法\n新しく追加\n\nMastercard\n•••• 5762\nデフォルト\n"
            "予備のお支払い方法を使用する\n\nVisa\n•••• 5931\n"
        )
        cards = ab.read_payment_methods(page)
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["last4"], "5762")
        self.assertTrue(cards[0]["default"])
        self.assertEqual(cards[0]["brand"], "Mastercard")
        self.assertEqual(cards[1]["last4"], "5931")
        self.assertFalse(cards[1]["default"])

    def test_sso_requires_password_when_asked(self):
        """SSO 停在密码页而账号没密码时，要明确报错而不是卡住。"""
        from core import admin_billing as ab
        page = MagicMock()
        page.url = "https://auth.openai.com/log-in/password"
        page.goto = MagicMock()
        with self.assertRaises(RuntimeError):
            ab.sso_into_admin(page, "a@b.test", password="",
                              target_url="https://admin.openai.com/x")

    def test_sitekey_from_stripecdn_url(self):
        from core import admin_billing as ab
        page = MagicMock()
        f = MagicMock()
        f.url = ("https://b.stripecdn.com/stripethirdparty-srv/assets/v37.5/"
                 "HCaptchaInvisible.html?id=aeab9d52-8f02-4ed9-abc3-ca16bcde4041&origin=x")
        page.frames = [f]
        page.url = "https://admin.openai.com/workspace/ws/billing"
        sitekey, pageurl = ab._extract_hcaptcha_sitekey(page)
        self.assertEqual(sitekey, "aeab9d52-8f02-4ed9-abc3-ca16bcde4041")
        self.assertIn("admin.openai.com", pageurl)


class EnqueueGuardTest(unittest.TestCase):
    def test_empty_email_rejected(self):
        from core import card_rebind_service as svc
        r = svc.enqueue_account_card_rebind(account_id=1, email="")
        self.assertFalse(r["accepted"])

    def test_busy_when_claimed(self):
        from core import card_rebind_service as svc
        with patch.object(svc, "apply_settings", return_value={}), \
             patch("core.db.claim_account_card_rebind", return_value=False) as claim:
            r = svc.enqueue_account_card_rebind(account_id=7, email="a@b.test", card_id="x")
        self.assertFalse(r["accepted"])
        self.assertTrue(r["busy"])
        claim.assert_called_once()


class PerProxyParallelTest(unittest.TestCase):
    """不同代理并行、同一代理严格串行且不队头阻塞。"""

    def test_different_proxies_parallel_same_proxy_serialized(self):
        import threading
        import time
        from core import card_rebind_service as svc

        active_by_proxy: dict[str, int] = {}
        max_total = 0
        max_per_proxy: dict[str, int] = {}
        both_started = threading.Event()
        release_first_wave = threading.Event()
        mu = threading.Lock()
        running_ids: set[int] = set()

        def fake_run(*, account_id, email, card_id, proxy, trigger, skip_last4s=None):
            pkey = svc._proxy_concurrency_key(proxy)
            with mu:
                running_ids.add(account_id)
                nonlocal max_total
                max_total = max(max_total, len(running_ids))
                active_by_proxy[pkey] = active_by_proxy.get(pkey, 0) + 1
                max_per_proxy[pkey] = max(max_per_proxy.get(pkey, 0), active_by_proxy[pkey])
                if len(running_ids) >= 2:
                    both_started.set()
            if account_id in (101, 103):
                both_started.wait(timeout=3.0)
                release_first_wave.wait(timeout=3.0)
            else:
                time.sleep(0.02)
            with mu:
                running_ids.discard(account_id)
                active_by_proxy[pkey] -= 1
            return {"ok": True, "status": "success", "card_label": "VCC-5762"}

        # 顺序入队：[proxyA #101, proxyA #102, proxyB #103]
        # 期望 #101 和 #103 并行启动（跳过被 proxyA 占用的 #102），#102 等 #101 结束后才跑
        with patch.object(svc._cfg, "CARD_REBIND_WORKERS", 2), \
             patch.object(svc._cfg, "CARD_REBIND_PROXY_MODE", "saved"), \
             patch("core.db.claim_account_card_rebind", return_value=True), \
             patch.object(svc, "_append_log"), \
             patch.object(svc, "_run_card_rebind", side_effect=fake_run):
            r1 = svc.enqueue_account_card_rebind(
                account_id=101, email="a1@test", card_id="c", proxy="http://u:p@1.1.1.1:6611")
            r2 = svc.enqueue_account_card_rebind(
                account_id=102, email="a2@test", card_id="c", proxy="http://u:p@1.1.1.1:6611")
            r3 = svc.enqueue_account_card_rebind(
                account_id=103, email="b1@test", card_id="c", proxy="http://u:p@2.2.2.2:6611")
            self.assertTrue(both_started.wait(timeout=3.0), "不同代理的 #101 和 #103 应当并行启动")
            self.assertEqual(max_per_proxy.get("1.1.1.1:6611", 0), 1, "同一代理不能并发")
            release_first_wave.set()
            res = [r["future"].result(timeout=5.0) for r in (r1, r2, r3)]

        self.assertTrue(all(x["ok"] for x in res))
        self.assertEqual(max_total, 2)
        self.assertEqual(max_per_proxy["1.1.1.1:6611"], 1)
        self.assertEqual(max_per_proxy["2.2.2.2:6611"], 1)

    def test_skip_last4s_db_precheck(_self):
        from core import card_rebind_service as svc

        with patch("core.db.mark_account_card_rebind_running", return_value=True), \
             patch("core.db.get_account", return_value={"id": 18, "pay_card_label": "VCC-8361"}), \
             patch("core.db.update_account_card_rebind") as upd, \
             patch.object(svc, "resolve_target_card") as resolve, \
             patch.object(svc, "log_path", return_value=Path(tempfile.gettempdir()) / "rebind-skip-test.log"):
            res = svc._run_card_rebind(
                account_id=18, email="skip@test", card_id="c5762",
                proxy=None, trigger="manual", skip_last4s=["8361", "5762"],
            )
        _self.assertTrue(res["ok"])
        _self.assertTrue(res.get("skipped"))
        _self.assertEqual(res["card_label"], "VCC-8361")
        resolve.assert_not_called()
        upd.assert_called_once()


class ElementsLocatorFixTest(unittest.TestCase):
    """_fill_frame_field 优先使用 Locator，规避 CloakBrowser ElementHandle.click 报错。"""

    def test_fill_frame_field_prefers_locator(self):
        from core.elements_checkout import _fill_frame_field

        loc = MagicMock()
        loc.first = loc
        loc.input_value.return_value = "5556 5979 0215 5762"
        frame = MagicMock()
        frame.locator.return_value = loc

        got = _fill_frame_field(frame, "#payment-numberInput", "5556597902155762", label="card_number")
        self.assertEqual(got, "5556 5979 0215 5762")
        frame.locator.assert_called_once_with("#payment-numberInput")
        frame.wait_for_selector.assert_not_called()
        loc.wait_for.assert_called_once()
        loc.click.assert_called_once()
        loc.type.assert_called_once_with("5556597902155762", delay=120)


class ProxyReplacementTest(unittest.TestCase):
    """失效代理按名称替换，且同主机旧端口自动升级到代理池启用端口。"""

    def test_replaces_proxy_by_pool_name(self):
        from core import card_rebind_service as svc
        from webui import proxy_pool as pp

        lines = [
            "http://u:p@198.51.100.10:48901#Proxy-Old",
            "http://u:p@203.0.113.20:6611#Proxy-New",
        ]
        with patch.object(svc._cfg, "CARD_REBIND_PROXY_MODE", "saved"), \
             patch.object(svc._cfg, "CARD_REBIND_PROXY_REPLACEMENTS", "Proxy-Old=Proxy-New"), \
             patch.object(pp, "_current_lines", return_value=lines):
            got = svc._target_proxy("http://u:p@198.51.100.10:48901")
            pkey = svc._proxy_concurrency_key("http://u:p@198.51.100.10:48901")
        self.assertEqual(got, "http://u:p@203.0.113.20:6611")
        self.assertEqual(pkey, "203.0.113.20:6611")

    def test_upgrades_stale_port_for_same_host(self):
        from core import card_rebind_service as svc
        from webui import proxy_pool as pp

        lines = ["http://u:p@203.0.113.20:6611#Proxy-New"]
        with patch.object(svc._cfg, "CARD_REBIND_PROXY_MODE", "saved"), \
             patch.object(svc._cfg, "CARD_REBIND_PROXY_REPLACEMENTS", ""), \
             patch.object(pp, "_current_lines", return_value=lines):
            got = svc._target_proxy("http://u:p@203.0.113.20:48901")
        self.assertEqual(got, "http://u:p@203.0.113.20:6611")


class _FakeButton:
    def __init__(self, text, *, visible=True, type_="button", aria="", payment=False):
        self.text, self.visible, self.type, self.aria = text, visible, type_, aria
        self.payment, self.marked = payment, False

    def is_visible(self):
        return self.visible

    def scroll_into_view_if_needed(self):
        pass


class _FakeLocator:
    def __init__(self, buttons):
        self.buttons = list(buttons)

    @property
    def first(self):
        return self.buttons[0]

    def count(self):
        return len(self.buttons)

    def nth(self, i):
        return self.buttons[i]


class _FakeBillingPage:
    """账单页的最小模型：一批页面按钮 + 可选弹窗，认得 admin_billing 用到的几种选择器。"""

    class _Keyboard:
        @staticmethod
        def press(key):
            pass

    keyboard = _Keyboard()

    def __init__(self, buttons, dialog=()):
        self.buttons = list(buttons)
        self.dialog = list(dialog)
        self.clicks = []        # 点过的按钮对象
        self.mark_result = ""   # 模拟 _JS_MARK_ADD_PAYMENT_BUTTON 的返回值

    def evaluate(self, js, arg=None):
        if "addTexts" in js:
            for b in self.buttons + self.dialog:
                b.marked = False
            hit = next((b for b in self.buttons if b.payment), None) if self.mark_result else None
            if hit is not None:
                hit.marked = True
            return self.mark_result
        return []

    def locator(self, selector):
        if selector == "[data-turb-add-pm]":
            return self._locator([b for b in self.buttons + self.dialog if b.marked])
        for scope in ("[role='dialog'] button", "[role='alertdialog'] button", "dialog[open] button"):
            if selector.startswith(scope):
                return self._filter(self.dialog, selector[len(scope):])
        rest = selector[len("button"):] if selector.startswith("button") else selector
        return self._filter(self.buttons, rest)

    def _filter(self, pool, rest):
        aria = re.match(r"\[aria-label\*='(.+?)' i\]", rest)
        if aria:
            pool = [b for b in pool if aria.group(1).lower() in b.aria.lower()]
        text = re.search(r":has-text\('(.+?)'\)", rest)
        if text:
            pool = [b for b in pool if text.group(1) in b.text]
        if "[type='submit']" in rest:
            pool = [b for b in pool if b.type == "submit"]
        return self._locator(pool)

    def _locator(self, pool):
        for b in pool:
            b.click = (lambda timeout=None, _b=b: self.clicks.append(_b))
        return _FakeLocator(pool)

    def wait_for_timeout(self, ms):
        pass

    def wait_for_selector(self, selector, timeout=None):
        return None


class BillingButtonScopeTest(unittest.TestCase):
    """2026-12-11 #84 繁中页：付款方式的添加按钮只写「新增」，和「新增 Premium 席位」、
    用量上限的「新增」撞文案；按文案取第一个会点到横幅按钮，直接跳去成员页。"""

    @staticmethod
    def _zh_tw_page(dialog=()):
        return _FakeBillingPage([
            _FakeButton("新增 Premium 席位"),   # 顶部横幅
            _FakeButton("新增"),                 # 用量上限 ×2
            _FakeButton("新增"),
            _FakeButton("新增", payment=True),   # 付款方式区块
        ], dialog)

    def test_add_button_clicks_the_one_in_payment_section(self):
        from core import admin_billing as ab
        page = self._zh_tw_page()
        page.mark_result = "新增"
        self.assertTrue(ab._click_add_payment_button(page))
        self.assertEqual([b.payment for b in page.clicks], [True])

    def test_add_button_fallback_refuses_ambiguous_text(self):
        """选不出区块按钮时（evaluate 没返回），撞文案的按钮一个都不点。"""
        from core import admin_billing as ab
        page = self._zh_tw_page()
        self.assertFalse(ab._click_add_payment_button(page))
        self.assertEqual(page.clicks, [])

    def test_add_button_fallback_clicks_unique_text(self):
        from core import admin_billing as ab
        page = _FakeBillingPage([_FakeButton("Manage seats"), _FakeButton("Add new")])
        self.assertTrue(ab._click_add_payment_button(page))
        self.assertEqual([b.text for b in page.clicks], ["Add new"])

    def test_submit_stays_inside_dialog(self):
        from core import admin_billing as ab
        page = self._zh_tw_page([_FakeButton("關閉"), _FakeButton("繼續", type_="submit")])
        ab.click_add_submit(page)
        self.assertEqual([b.text for b in page.clicks], ["繼續"])

    def test_submit_without_known_text_uses_dialog_submit(self):
        from core import admin_billing as ab
        page = _FakeBillingPage([_FakeButton("Add new")], [
            _FakeButton("Close"), _FakeButton("Whatever", type_="submit")])
        ab.click_add_submit(page)
        self.assertEqual([b.text for b in page.clicks], ["Whatever"])

    def test_submit_missing_reports_dialog_buttons(self):
        from core import admin_billing as ab
        with self.assertRaisesRegex(RuntimeError, "没找到加卡提交按钮"):
            ab.click_add_submit(_FakeBillingPage([]))

    def test_remove_confirm_only_looks_inside_dialog(self):
        """删除确认键只在弹窗里找：页面上别处的「移除」不碰，没有弹窗就什么都不点。"""
        from core import admin_billing as ab
        with patch.object(ab, "open_card_menu", return_value=True), \
             patch.object(ab, "menu_action", return_value=True):
            page = _FakeBillingPage([_FakeButton("移除")])       # 假设页面上另有「移除」
            ab.remove_card(page, "1771", email="t@b.test")
            self.assertEqual(page.clicks, [])

            confirm = _FakeButton("移除")
            page = _FakeBillingPage([_FakeButton("移除")], [_FakeButton("取消"), confirm])
            ab.remove_card(page, "1771", email="t@b.test")
            self.assertEqual(page.clicks, [confirm])

    def test_card_menu_aria_covers_zh_tw(self):
        from core import admin_billing as ab
        actions = _FakeButton("", aria="付款方式相關動作")
        page = _FakeBillingPage([actions])
        with patch.object(ab, "read_payment_methods",
                          return_value=[{"brand": "萬事達卡", "last4": "1771", "default": True}]):
            self.assertTrue(ab.open_card_menu(page, "1771"))
        self.assertEqual(page.clicks, [actions])


if __name__ == "__main__":
    unittest.main()
