# -*- coding: utf-8 -*-
"""Ant 实例保留与复用的测试（2026-12-12）。全 mock：不碰数据库、网络、节点。

背景：注册时建的实例（名=邮箱）是账号自己的实例，默认只停窗不删除；登录桥、换绑页
这类后续操作复用它，不再每次新建一个同名实例。覆盖三段：
- 客户端：复用打开的标记、按实例名找实例、cleanup 什么情况删；
- 桥接层：回查账号已有实例的顺序（库里的 ID → 实例名）、_ant_page 何时新建何时复用；
- 调用方：注册总是新建，登录桥复用时先清掉旧会话。

运行: python tests/test_ant_profile_reuse.py
"""
import contextlib
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

# 容器里项目在 /app；在仓库里则用仓库根目录（本文件的上一级）
for _root in ("/app", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if os.path.isdir(os.path.join(_root, "core")) and _root not in sys.path:
        sys.path.insert(0, _root)

import config.antbrowser as ant_cfg  # noqa: E402
import core.ant_browser_client as ant_client  # noqa: E402
import core.ant_node_bridge as nb  # noqa: E402
import core.ant_registration_bridge as bridge  # noqa: E402

PROXY = "http://u:p@192.0.2.10:1"
EMAIL = "ann@x.test"
SESSION = {"debugPort": 9222, "cdpUrl": "http://127.0.0.1:9222", "pid": 4242}


class _Stop(Exception):
    """替身里用来在指定步骤掐断流程。"""


class ClientInstanceTests(unittest.TestCase):
    def _client(self):
        client = ant_client.AntBrowserClient(api_base="http://ant.invalid")
        client.request = mock.Mock()
        client.try_request = mock.Mock(return_value=(False, "not found"))
        client.stop_profile = mock.Mock()
        client.delete_profile = mock.Mock()
        return client

    # ---- 按实例名找 ----

    def test_find_by_name_returns_the_earliest_and_skips_deleted(self):
        client = self._client()
        client.request.return_value = {"items": [
            {"profileId": "retry", "profileName": EMAIL, "createdAt": "2026-12-02T00:00:00"},
            {"profileId": "gone", "profileName": EMAIL, "createdAt": "2026-12-01T00:00:00",
             "deletedAt": "2026-12-03T00:00:00"},
            {"profileId": "first", "profileName": " Ann@X.Test ", "createdAt": "2026-12-01T00:00:00"},
            {"profileId": "other", "profileName": "bob@x.test", "createdAt": "2026-11-01T00:00:00"},
        ]}
        self.assertEqual(client.find_profile_by_name(EMAIL), "first")
        client.request.assert_called_with("GET", "/api/profiles")

    def test_find_by_name_miss_and_blank(self):
        client = self._client()
        client.request.return_value = {"items": [{"profileId": "other", "profileName": "bob@x.test"}]}
        self.assertIsNone(client.find_profile_by_name(EMAIL))
        client.request.reset_mock()
        self.assertIsNone(client.find_profile_by_name("  "))
        client.request.assert_not_called()

    # ---- 打开：谁是复用、谁是本轮新建 ----

    def test_opening_an_existing_instance_marks_it_reused(self):
        client = self._client()
        client.create_profile = mock.Mock()
        client.request.return_value = SESSION
        opened = client.open_profile("acct-1", proxy_url=PROXY)
        self.assertTrue(opened.reused)
        self.assertFalse(opened.created_by_run)
        client.create_profile.assert_not_called()
        body = client.request.call_args.kwargs["json_body"]
        self.assertEqual((body["profileId"], body["proxyConfig"]), ("acct-1", PROXY))

    def test_instance_created_by_this_client_is_not_reused(self):
        client = self._client()
        client.request.return_value = SESSION
        client._created_ids.add("new-1")
        opened = client.open_profile("new-1", proxy_url=PROXY)
        self.assertTrue(opened.created_by_run)
        self.assertFalse(opened.reused)

    def test_auto_created_instance_is_named_by_email_and_not_reused(self):
        client = self._client()
        client.create_profile = mock.Mock(return_value="new-2")
        client.request.return_value = SESSION
        opened = client.open_profile(proxy_url=PROXY, email=EMAIL)
        client.create_profile.assert_called_once_with(name=EMAIL, proxy_url=PROXY)
        self.assertTrue(opened.created_by_run)
        self.assertFalse(opened.reused)

    # ---- 收尾：什么情况删 ----

    def _cleanup(self, opened, *, delete_switch):
        client = self._client()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(ant_cfg, "ANT_KEEP_BROWSER_OPEN", False))
            stack.enter_context(mock.patch.object(ant_cfg, "ANT_DELETE_PROFILE_AFTER_RUN", delete_switch))
            client.cleanup_profile(opened)
        return client

    def test_new_instance_is_only_stopped_when_retention_is_on(self):
        client = self._cleanup(ant_client.AntOpenResult(profile_id="new-1", created_by_run=True),
                               delete_switch=False)
        client.stop_profile.assert_called_once_with("new-1", raise_on_error=False)
        client.delete_profile.assert_not_called()

    def test_reused_account_instance_is_never_deleted(self):
        """把开关拨回"用完即删"也不能删账号自己的实例。"""
        client = self._cleanup(
            ant_client.AntOpenResult(profile_id="acct-1", created_by_run=False, reused=True),
            delete_switch=True)
        client.stop_profile.assert_called_once_with("acct-1", raise_on_error=False)
        client.delete_profile.assert_not_called()

    def test_switch_off_retention_still_deletes_new_instance(self):
        client = self._cleanup(ant_client.AntOpenResult(profile_id="new-1", created_by_run=True),
                               delete_switch=True)
        client.delete_profile.assert_called_once_with("new-1")


class AccountProfileLookupTests(unittest.TestCase):
    """_account_profile_id：库里的 ID → 实例名；查不到一律 None，不抛。"""

    def _lookup(self, *, account=None, db_error=None, on_node=None, by_name=None,
                node_error=None, reuse=True, email=EMAIL):
        client = mock.Mock(spec=ant_client.AntBrowserClient)
        on_node = on_node or {}
        client.get_profile.side_effect = lambda pid: on_node.get(pid)
        client.find_profile_by_name.return_value = by_name
        if node_error:
            client.find_profile_by_name.side_effect = node_error
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(ant_cfg, "ANT_REUSE_ACCOUNT_PROFILE", reuse))
            stack.enter_context(mock.patch("core.db.get_account_by_email",
                                           side_effect=db_error, return_value=account))
            return nb._account_profile_id(client, email), client

    @staticmethod
    def _account(profile_id, *, as_json=True):
        extra = {"ant_browser": {"profile_id": profile_id}}
        return {"id": 7, "extra_json": json.dumps(extra) if as_json else extra}

    def test_stored_id_still_on_node_wins(self):
        pid, client = self._lookup(account=self._account("pid-old"), on_node={"pid-old": {"profileId": "pid-old"}},
                                   by_name="pid-by-name")
        self.assertEqual(pid, "pid-old")
        client.find_profile_by_name.assert_not_called()

    def test_stored_id_as_dict_is_accepted(self):
        pid, _ = self._lookup(account=self._account("pid-old", as_json=False),
                              on_node={"pid-old": {"profileId": "pid-old"}})
        self.assertEqual(pid, "pid-old")

    def test_stored_id_gone_falls_back_to_the_name(self):
        """老号存的 ID 指向早已删除的实例：按实例名（=邮箱）还能认回来。"""
        pid, client = self._lookup(account=self._account("pid-gone"), by_name="pid-by-name")
        self.assertEqual(pid, "pid-by-name")
        client.find_profile_by_name.assert_called_once_with(EMAIL)

    def test_account_without_stored_id_is_found_by_name(self):
        pid, _ = self._lookup(account={"id": 8, "extra_json": {"imported_seat": True}}, by_name="pid-by-name")
        self.assertEqual(pid, "pid-by-name")

    def test_nothing_on_node_means_new_instance(self):
        pid, _ = self._lookup(account=self._account("pid-gone"))
        self.assertIsNone(pid)

    def test_db_error_still_tries_the_name(self):
        pid, client = self._lookup(db_error=RuntimeError("db locked"), by_name="pid-by-name")
        self.assertEqual(pid, "pid-by-name")
        client.find_profile_by_name.assert_called_once_with(EMAIL)

    def test_node_error_is_swallowed(self):
        pid, _ = self._lookup(node_error=RuntimeError("tunnel down"))
        self.assertIsNone(pid)

    def test_switch_off_or_blank_email_skips_every_lookup(self):
        pid, client = self._lookup(account=self._account("pid-old"), on_node={"pid-old": {}},
                                   by_name="pid-by-name", reuse=False)
        self.assertIsNone(pid)
        client.get_profile.assert_not_called()
        client.find_profile_by_name.assert_not_called()
        pid, client = self._lookup(by_name="pid-by-name", email="  ")
        self.assertIsNone(pid)
        client.find_profile_by_name.assert_not_called()


class _FakeBrowser:
    def __init__(self):
        self.contexts = [mock.Mock()]

    def close(self):
        pass


class PageOpenTests(unittest.TestCase):
    """_ant_page：注册（fresh）总是新建；账号操作先复用。"""

    def _open(self, *, fresh, resolved=None):
        client = mock.Mock(spec=ant_client.AntBrowserClient)
        client.open_profile.return_value = ant_client.AntOpenResult(profile_id="x", cdp_url="http://cdp.invalid")
        pw = mock.Mock()
        pw.start.return_value = pw
        pw.chromium.connect_over_cdp.return_value = _FakeBrowser()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(nb, "AntBrowserClient", lambda: client))
            stack.enter_context(mock.patch("playwright.sync_api.sync_playwright", lambda: pw))
            lookup = stack.enter_context(mock.patch.object(nb, "_account_profile_id", return_value=resolved))
            with nb._ant_page(PROXY, email=EMAIL, fresh=fresh) as (page, ctx, opened):
                seen = opened
                client.cleanup_profile.assert_not_called()      # 流程跑着的时候实例不能被动
        return client, lookup, seen

    def test_registration_always_creates_and_never_looks_up(self):
        client, lookup, opened = self._open(fresh=True, resolved="pid-old")
        lookup.assert_not_called()
        client.open_profile.assert_called_once_with(proxy_url=PROXY, email=EMAIL)

    def test_account_operation_opens_the_existing_instance(self):
        client, lookup, opened = self._open(fresh=False, resolved="pid-old")
        lookup.assert_called_once_with(client, EMAIL)
        client.open_profile.assert_called_once_with("pid-old", proxy_url=PROXY)

    def test_account_operation_creates_when_nothing_to_reuse(self):
        client, _, _ = self._open(fresh=False)
        client.open_profile.assert_called_once_with(proxy_url=PROXY, email=EMAIL)

    def test_instance_is_stopped_after_the_flow(self):
        for fresh in (True, False):
            with self.subTest(fresh=fresh):
                client, _, opened = self._open(fresh=fresh)
                client.cleanup_profile.assert_called_once_with(opened)

    def _open_temp(self, proxy):
        client = mock.Mock(spec=ant_client.AntBrowserClient)
        client.open_profile.return_value = ant_client.AntOpenResult(profile_id="tmp-1", cdp_url="http://cdp.invalid")
        pw = mock.Mock()
        pw.start.return_value = pw
        pw.chromium.connect_over_cdp.return_value = _FakeBrowser()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(nb, "AntBrowserClient", lambda: client))
            stack.enter_context(mock.patch("playwright.sync_api.sync_playwright", lambda: pw))
            lookup = stack.enter_context(mock.patch.object(nb, "_account_profile_id", return_value="pid-old"))
            try:
                with nb._ant_page(proxy, email=EMAIL, temp=True) as (page, ctx, opened):
                    client.delete_profile.assert_not_called()      # 流程跑着的时候实例不能被动
                    raise _Stop()
            except _Stop:
                pass
        return client, lookup

    def test_temp_page_may_run_on_the_node_ip_and_is_deleted_afterwards(self):
        """取 1024proxy 出口要从节点的 IP 发请求：临时实例可以不带代理；用完即删，不占账号实例的名。"""
        client, lookup = self._open_temp(None)
        lookup.assert_not_called()
        client.open_profile.assert_called_once_with(proxy_url=None, email=None)
        client.delete_profile.assert_called_once_with("tmp-1")
        client.cleanup_profile.assert_not_called()

    def test_temp_page_with_a_proxy_is_deleted_even_when_the_flow_fails(self):
        client, _ = self._open_temp("http://203.0.113.7:8080")
        client.open_profile.assert_called_once_with(proxy_url="http://203.0.113.7:8080", email=None)
        client.delete_profile.assert_called_once_with("tmp-1")

    def test_non_temp_page_still_refuses_to_run_without_a_proxy(self):
        with self.assertRaises(RuntimeError):
            with nb._ant_page(None, email=EMAIL, fresh=True):
                pass


class CallerTests(unittest.TestCase):
    def test_registration_passes_fresh(self):
        seen = {}

        @contextlib.contextmanager
        def fake_ant_page(proxy_url, email=None, **kw):
            seen.update(proxy_url=proxy_url, email=email, **kw)
            raise _Stop()
            yield  # noqa: F401 - 有 yield 才是生成器

        with mock.patch.object(bridge, "_ant_page", fake_ant_page), self.assertRaises(_Stop):
            bridge.ant_register_flow(EMAIL, proxy=PROXY, password="Pw12345678")
        self.assertEqual(seen, {"proxy_url": PROXY, "email": EMAIL, "fresh": True})

    def _login(self, *, reused):
        events = []
        ctx = mock.Mock()
        ctx.clear_cookies.side_effect = lambda: events.append("clear_cookies")
        page = mock.Mock()

        def goto(*a, **kw):
            events.append("goto")
            raise _Stop()

        page.goto.side_effect = goto

        @contextlib.contextmanager
        def fake_ant_page(proxy_url, email=None, **kw):
            events.append(("open", email, kw))
            yield page, ctx, SimpleNamespace(profile_id="acct-1", reused=reused)

        with mock.patch.object(nb, "_ant_page", fake_ant_page), self.assertRaises(_Stop):
            nb._ant_login_once(EMAIL, PROXY, lambda after_ts: "123456", "outlook", 1)
        return events

    def test_login_on_reused_instance_clears_the_old_session_first(self):
        """实例里留着注册时的会话：不清掉，打开登录页会直接落到已登录页，等到超时。"""
        self.assertEqual(self._login(reused=True),
                         [("open", EMAIL, {}), "clear_cookies", "goto"])

    def test_login_on_new_instance_keeps_its_cookie_jar(self):
        self.assertEqual(self._login(reused=False), [("open", EMAIL, {}), "goto"])


class FailedAttemptInstanceTests(unittest.TestCase):
    """注册没建成就删掉本轮新建的实例（只按本轮的 ID）；成功、半注册的保留。"""

    def setUp(self):
        self.saved = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch("core.email_provider.acquire_email_after_input",
                                       lambda e: str(e or "").strip() or EMAIL))
        self.release = stack.enter_context(mock.patch("core.email_provider.release_email"))
        stack.enter_context(mock.patch("core.email_provider.resolve_email_source", lambda e: "outlook"))
        stack.enter_context(mock.patch("core.account_export.save_account_data",
                                       side_effect=lambda **kw: self.saved.append(kw) or 4242))
        stack.enter_context(mock.patch.object(
            bridge, "pick_registration_proxy", return_value=(PROXY, {"kind": "proxy_pool", "exit": "192.0.2.10:1"})))
        self.delete = stack.enter_context(mock.patch.object(ant_client, "AntBrowserClient")).return_value.delete_profile

    def _run(self, *, fail=None, advanced=False, profile_id="p-new"):
        """ant_register_flow 的替身：像真流程一样把本轮实例 ID 记进出参 instance，再按参数成功或抛错。"""
        def flow(email, **kw):
            kw["instance"]["profile_id"] = profile_id
            if advanced:
                kw["progress"]["password_submitted"] = True
            if fail is not None:
                raise fail
            return {"access_token": "tok", "user_id": "u1", "user_name": "Ann", "profile_id": profile_id}

        with mock.patch.object(bridge, "ant_register_flow", side_effect=flow):
            return bridge.run_ant_registration(None, "Ann")

    def test_failed_before_any_account_deletes_its_own_instance(self):
        result = self._run(fail=RuntimeError("Page.goto: net::ERR_TIMED_OUT"))
        self.assertFalse(result["success"])
        self.delete.assert_called_once_with("p-new")

    def test_half_registered_attempt_keeps_its_instance(self):
        self._run(fail=RuntimeError("取会话令牌失败"), advanced=True)
        self.delete.assert_not_called()

    def test_successful_registration_keeps_its_instance(self):
        self.assertTrue(self._run()["success"])
        self.assertEqual(len(self.saved), 1)
        self.delete.assert_not_called()

    def test_registration_advanced_keeps_its_instance(self):
        self._run(fail=bridge.RegistrationAdvanced("邮箱验证没走完"))
        self.delete.assert_not_called()

    def test_email_already_registered_deletes_the_instance(self):
        self._run(fail=bridge.EmailAlreadyRegistered("已有账号"))
        self.delete.assert_called_once_with("p-new")

    def test_account_creation_rejected_gives_the_email_back_and_deletes_the_instance(self):
        """提交密码后被 OpenAI 拒了建号：账号不存在，邮箱放回可用，不能当半注册占着。"""
        result = self._run(fail=bridge.AccountCreationRejected("提交密码 9s 后仍停在创建密码页（OpenAI 没有建号）"))
        self.assertFalse(result["success"])
        self.assertTrue(result["error"].startswith("AccountCreationRejected:"), result["error"])
        self.assertEqual(self.release.call_args.kwargs.get("status"), "available")
        self.delete.assert_called_once_with("p-new")

    def test_nothing_to_delete_when_no_instance_was_opened(self):
        """实例还没打开就失败（没记到 ID）：不能按名字去猜一个来删。"""
        self._run(fail=RuntimeError("x"), profile_id="")
        self.delete.assert_not_called()

    def test_keep_browser_open_switch_is_respected(self):
        with mock.patch.object(ant_cfg, "ANT_KEEP_BROWSER_OPEN", True):
            self._run(fail=RuntimeError("Page.goto: net::ERR_TIMED_OUT"))
        self.delete.assert_not_called()

    def test_delete_failure_does_not_change_the_registration_result(self):
        self.delete.side_effect = RuntimeError("节点接口 500")
        result = self._run(fail=RuntimeError("Page.goto: net::ERR_TIMED_OUT"))
        self.assertFalse(result["success"])
        self.assertIn("ERR_TIMED_OUT", result["error"])

    def test_flow_reports_the_instance_it_created(self):
        """真流程一打开实例就把 ID 记进出参，后面失败时才有 ID 可删；progress 的内容不变。"""
        progress, instance, page = {}, {}, mock.Mock()

        def goto(*a, **kw):
            raise _Stop()

        page.goto.side_effect = goto

        @contextlib.contextmanager
        def fake_ant_page(proxy_url, email=None, **kw):
            yield page, mock.Mock(), SimpleNamespace(profile_id="p-flow")

        with mock.patch.object(bridge, "_ant_page", fake_ant_page), self.assertRaises(_Stop):
            bridge.ant_register_flow(EMAIL, proxy=PROXY, password="Pw12345678",
                                     progress=progress, instance=instance)
        self.assertEqual(instance, {"profile_id": "p-flow"})
        self.assertEqual(progress, {}, "progress 里只该有密码提交与否，不加别的")


if __name__ == "__main__":
    unittest.main(verbosity=2)
