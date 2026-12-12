# -*- coding: utf-8 -*-
"""注册出口分流（代理池 / 1024proxy 逐次交替）的测试。全 mock：不碰生产库、网络、节点。

覆盖五段：
- db.cycle_meta：读当前值并翻到下一个，多线程下不重号；
- pick_registration_proxy：三种模式各自选哪边、1024 取不到时回代理池；
- 1024 出口在节点上取、在节点上验（接口白名单只认节点的 IP）；
- run_ant_registration：1024 注册的号入库即换成代理池出口，来源记录不落代理账号密码；
- 界面名称：「1024·US→池出口名」「池·池出口名」，老号不受影响。

运行: python tests/test_ant_register_exit_split.py
"""
import contextlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest import mock

for _root in ("/app", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if os.path.isdir(os.path.join(_root, "core")) and _root not in sys.path:
        sys.path.insert(0, _root)

import config.antbrowser as ant_cfg  # noqa: E402
import core.account_export as account_export  # noqa: E402
import core.ant_registration_bridge as bridge  # noqa: E402
import core.db as db  # noqa: E402
import core.email_provider as email_provider  # noqa: E402

POOL_PROXY = "http://user:secret@192.0.2.58:6611"
PROXY_1024 = "http://203.0.113.7:8080"
EXIT_1024 = {"ok": True, "proxy": PROXY_1024, "country": "US", "exit": "203.0.113.7:8080",
             "detail": "HTTP 200", "tried": ["203.0.113.7:8080"]}


def _temp_db(test):
    """把 core.db 指到一个临时目录（库文件、各 JSON 都落那里），不污染正式库。"""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    paths = {name: root / (name + ".missing") for name in (
        "_OUTLOOK_JSON", "_GENERIC_API_EMAIL_JSON", "_DOMAIN_EMAIL_JSON", "_JOBS_JSON",
        "_LEGACY_ACCOUNTS_JSON", "_LEGACY_OUTLOOK_JSON", "_LEGACY_JOBS_JSON",
        "_LEGACY_SQLITE", "_LEGACY_CODEX_EXPORT_STATE", "_CODEX_DIR", "_CODEX_AGENT_DIR",
        "_TOKENS_TXT", "_ACCOUNTS_TXT")}
    paths.update(_ACCOUNTS_JSON=root / "accounts.json", _SQLITE_READY=False, _SQLITE_READY_PATH=None)
    patcher = mock.patch.multiple(db, **paths)
    patcher.start()
    test.addCleanup(patcher.stop)


class CycleMetaTests(unittest.TestCase):
    def setUp(self):
        _temp_db(self)

    def test_reads_current_and_flips_to_next(self):
        db.set_meta("k", "proxy_pool")
        self.assertEqual(db.cycle_meta("k", ["proxy_pool", "1024proxy"]), "proxy_pool")
        self.assertEqual(db.get_meta("k"), "1024proxy")
        self.assertEqual(db.cycle_meta("k", ["proxy_pool", "1024proxy"]), "1024proxy")
        self.assertEqual(db.get_meta("k"), "proxy_pool")

    def test_missing_or_unknown_value_uses_default(self):
        self.assertEqual(db.cycle_meta("never-set", ["proxy_pool", "1024proxy"], default="proxy_pool"), "proxy_pool")
        self.assertEqual(db.get_meta("never-set"), "1024proxy")
        db.set_meta("odd", "something-else")
        self.assertEqual(db.cycle_meta("odd", ["proxy_pool", "1024proxy"]), "proxy_pool")

    def test_threads_never_get_the_same_turn_twice(self):
        got = []
        lock = threading.Lock()

        def worker():
            for _ in range(25):
                value = db.cycle_meta("turns", ["proxy_pool", "1024proxy"])
                with lock:
                    got.append(value)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(got), 100)
        self.assertEqual(got.count("proxy_pool"), 50)
        self.assertEqual(got.count("1024proxy"), 50)


class PickRegistrationProxyTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(bridge, "pick_ant_proxy", return_value=POOL_PROXY))
        self.acquire = self.stack.enter_context(
            mock.patch.object(bridge, "_acquire_1024_exit_via_node", return_value=dict(EXIT_1024)))
        self.claim = self.stack.enter_context(
            mock.patch.object(bridge, "claim_registration_exit_kind", return_value="proxy_pool"))

    def _mode(self, value):
        return mock.patch.object(ant_cfg, "ANT_REGISTER_EXIT_MODE", value)

    def test_explicit_proxy_is_untouched(self):
        self.acquire.side_effect = AssertionError("显式传了代理就不该再去取 1024 出口")
        with self._mode("alternate"):
            proxy, info = bridge.pick_registration_proxy("http://u:p@198.51.100.1:9")
        self.assertEqual(proxy, "http://u:p@198.51.100.1:9")
        self.assertEqual(info, {"kind": "explicit", "exit": "198.51.100.1:9"})

    def test_pool_mode_keeps_old_behaviour(self):
        with self._mode("pool"):
            proxy, info = bridge.pick_registration_proxy(None)
        self.assertEqual(proxy, POOL_PROXY)
        self.assertEqual(info, {"kind": "proxy_pool", "exit": "192.0.2.58:6611"})
        self.acquire.assert_not_called()
        self.claim.assert_not_called()

    def test_1024_mode_records_the_real_country_but_never_credentials(self):
        with self._mode("1024proxy"):
            proxy, info = bridge.pick_registration_proxy(None)
        self.assertEqual(proxy, PROXY_1024)
        self.assertEqual(info, {"kind": "1024proxy", "region": "US", "exit": "203.0.113.7:8080"})
        self.assertNotIn("secret", json.dumps(info))

    def test_alternate_follows_the_claimed_turn(self):
        with self._mode("alternate"):
            self.claim.return_value = "proxy_pool"
            self.assertEqual(bridge.pick_registration_proxy()[1]["kind"], "proxy_pool")
            self.claim.return_value = "1024proxy"
            self.assertEqual(bridge.pick_registration_proxy()[1]["kind"], "1024proxy")
        self.assertEqual(self.acquire.call_count, 1)

    def test_1024_unavailable_falls_back_to_pool_and_says_so(self):
        self.acquire.return_value = {"ok": False, "proxy": "", "detail": "试了 4 个出口在节点上都不通"}
        with self._mode("1024proxy"):
            proxy, info = bridge.pick_registration_proxy(None)
        self.assertEqual(proxy, POOL_PROXY)
        self.assertEqual((info["kind"], info["fallback_from"]), ("proxy_pool", "1024proxy"))

    def test_1024_raising_falls_back_to_pool(self):
        self.acquire.side_effect = RuntimeError("节点接口抽风")
        with self._mode("1024proxy"):
            proxy, info = bridge.pick_registration_proxy(None)
        self.assertEqual((proxy, info["kind"]), (POOL_PROXY, "proxy_pool"))

    def test_unknown_mode_means_pool(self):
        for bad in ("", None, "whatever"):
            with self.subTest(mode=bad), self._mode(bad):
                self.assertEqual(bridge.pick_registration_proxy()[1]["kind"], "proxy_pool")


class _FakePage:
    """按顺序回放每次 goto：("ok", 状态码, 正文) 或 ("raise", 异常)。"""

    def __init__(self, steps):
        self.steps = list(steps)
        self.urls = []
        self.body = ""

    def goto(self, url, **kw):
        self.urls.append(url)
        step = self.steps.pop(0)
        if step[0] == "raise":
            raise step[1]
        self.body = step[2]
        return SimpleNamespace(status=step[1])

    def inner_text(self, selector):
        return self.body


class NodeExitTests(unittest.TestCase):
    """1024proxy 的出口在节点上取、在节点上验：接口白名单只认节点的 IP，服务器调不了。"""
    API = "https://white.1024proxy.com/premium/white/api?region=Rand&num=9&time=20&format=n&type=txt"

    def _page(self, steps):
        """装一个假的 _ant_page，返回 (假页面, 记下的调用列表)。"""
        page, calls = _FakePage(steps), []

        @contextlib.contextmanager
        def fake_ant_page(proxy_url, email=None, **kw):
            calls.append((proxy_url, email, kw))
            yield page, mock.Mock(), SimpleNamespace(profile_id="tmp-1")

        patcher = mock.patch.object(bridge, "_ant_page", fake_ant_page)
        patcher.start()
        self.addCleanup(patcher.stop)
        return page, calls

    def test_fetch_runs_from_the_node_and_only_changes_the_count(self):
        page, calls = self._page([("ok", 200, "198.51.100.1:8080\n198.51.100.2:8080\n")])
        with mock.patch.object(ant_cfg, "ANT_REGISTER_1024_API_URL", self.API):
            self.assertEqual(bridge._node_fetch_1024_exits(2), ["198.51.100.1:8080", "198.51.100.2:8080"])
        self.assertEqual(calls, [(None, None, {"temp": True})], "不带代理 = 节点直连；临时实例")
        query = parse_qs(urlsplit(page.urls[0]).query)
        self.assertEqual(query["num"], ["2"])
        self.assertEqual((query["region"], query["time"], query["format"], query["type"]),
                         (["Rand"], ["20"], ["n"], ["txt"]), "会话类型、时长、国家原样沿用配置")

    def test_fetch_can_ask_for_a_specific_region(self):
        page, _ = self._page([("ok", 200, "198.51.100.1:8080")])
        with mock.patch.object(ant_cfg, "ANT_REGISTER_1024_API_URL", self.API):
            bridge._node_fetch_1024_exits(1, region="840")
        self.assertEqual(parse_qs(urlsplit(page.urls[0]).query)["region"], ["840"])

    def test_fetch_reports_the_api_text_when_no_exit_is_returned(self):
        self._page([("ok", 200, "155.117.188.90 not added to whitelist")])
        with mock.patch.object(ant_cfg, "ANT_REGISTER_1024_API_URL", self.API), self.assertRaises(RuntimeError) as cm:
            bridge._node_fetch_1024_exits(2)
        self.assertIn("not added to whitelist", str(cm.exception))

    def test_fetch_without_configuration_fails_clearly(self):
        with mock.patch.object(ant_cfg, "ANT_REGISTER_1024_API_URL", ""), self.assertRaises(RuntimeError) as cm:
            bridge._node_fetch_1024_exits(2)
        self.assertIn("ANT_REGISTER_1024_API_URL", str(cm.exception))

    def test_region_is_picked_from_the_configured_list(self):
        with mock.patch.object(ant_cfg, "ANT_REGISTER_1024_REGIONS", " US, JP ,"):
            self.assertIn(bridge._pick_1024_region(), {"US", "JP"})
        with mock.patch.object(ant_cfg, "ANT_REGISTER_1024_REGIONS", ""):
            self.assertEqual(bridge._pick_1024_region(), "")

    def test_check_compares_the_ip_then_opens_the_login_page(self):
        page, calls = self._page([
            ("ok", 200, "h=chatgpt.com\nip=90.1.160.193\nloc=FR\nts=1\n"),
            ("ok", 200, "h=www.cloudflare.com\nip=90.1.160.193\nloc=FR\n"),
            ("ok", 200, "")])
        self.assertEqual(bridge._node_check_exit("203.0.113.7:8080"),
                         {"ok": True, "country": "FR", "detail": "HTTP 200"})
        self.assertEqual(calls, [("http://203.0.113.7:8080", None, {"temp": True})])
        self.assertEqual(page.urls, ["https://chatgpt.com/cdn-cgi/trace",
                                     "https://www.cloudflare.com/cdn-cgi/trace",   # 另一个域名，用来对出口 IP
                                     "https://chatgpt.com/auth/login"])

    def test_check_treats_any_login_page_response_as_reachable(self):
        self._page([("raise", RuntimeError("trace 没出来")), ("raise", RuntimeError("trace 没出来")),
                    ("ok", 403, "")])
        self.assertEqual(bridge._node_check_exit("203.0.113.7:8080"), {"ok": True, "country": "", "detail": "HTTP 403"})

    def test_check_rejects_an_exit_that_changes_ip_per_site(self):
        """动态模式的出口：每个目标站点一个 IP，注册不能用它；对不上就不用再去等注册页。"""
        page, _ = self._page([
            ("ok", 200, "h=chatgpt.com\nip=38.43.88.221\nloc=MX\n"),
            ("ok", 200, "h=www.cloudflare.com\nip=92.39.221.140\nloc=RU\n")])
        result = bridge._node_check_exit("203.0.113.7:8080")
        self.assertFalse(result["ok"])
        self.assertEqual(result["country"], "MX")
        self.assertIn("按目标站点换 IP", result["detail"])
        self.assertEqual(len(page.urls), 2, "判定是动态出口后不该再去打开注册页")

    def test_check_still_accepts_when_the_other_site_cannot_be_read(self):
        """对不出来（另一个站点打不开）不冤枉出口：能打开注册页就算通。"""
        self._page([("ok", 200, "h=chatgpt.com\nip=90.1.160.193\nloc=US\n"),
                    ("raise", RuntimeError("net::ERR_TIMED_OUT")), ("ok", 200, "")])
        self.assertEqual(bridge._node_check_exit("203.0.113.7:8080"),
                         {"ok": True, "country": "US", "detail": "HTTP 200"})

    def test_check_reports_an_exit_that_cannot_reach_the_login_page(self):
        dead = ("raise", RuntimeError("Page.goto: net::ERR_TIMED_OUT\nCall log:\n  - navigating"))
        self._page([dead, dead, dead])
        result = bridge._node_check_exit("203.0.113.7:8080")
        self.assertEqual((result["ok"], result["country"]), (False, ""))
        self.assertTrue(result["detail"].startswith("RuntimeError: Page.goto: net::ERR_TIMED_OUT"))
        self.assertNotIn("\n", result["detail"])

    def test_acquire_tries_the_next_exit_then_a_second_round(self):
        fetch = mock.patch.object(bridge, "_node_fetch_1024_exits",
                                  side_effect=[["203.0.113.1:1", "203.0.113.2:2"], ["203.0.113.3:3", "203.0.113.4:4"]])
        check = mock.patch.object(bridge, "_node_check_exit", side_effect=[
            {"ok": False, "country": "", "detail": "HTTP 超时"},
            {"ok": False, "country": "", "detail": "HTTP 超时"},
            {"ok": False, "country": "", "detail": "HTTP 超时"},
            {"ok": True, "country": "JP", "detail": "HTTP 200"}])
        region = mock.patch.object(bridge, "_pick_1024_region", return_value="US")
        with fetch as f, check as c, region:
            result = bridge._acquire_1024_exit_via_node()
        self.assertEqual(result["proxy"], "http://203.0.113.4:4")
        self.assertEqual((result["country"], result["exit"]), ("JP", "203.0.113.4:4"))
        self.assertEqual(result["tried"], ["203.0.113.1:1", "203.0.113.2:2", "203.0.113.3:3", "203.0.113.4:4"])
        self.assertEqual(f.call_args_list, [mock.call(2, "US"), mock.call(2, "US")])
        self.assertEqual(c.call_count, 4)

    def test_acquire_gives_up_after_two_rounds(self):
        check = {"ok": False, "country": "", "detail": "HTTP 超时"}
        with mock.patch.object(bridge, "_node_fetch_1024_exits",
                               side_effect=lambda num, region="": ["203.0.113.1:1", "203.0.113.2:2"]), \
             mock.patch.object(bridge, "_node_check_exit", return_value=check) as c:
            result = bridge._acquire_1024_exit_via_node()
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["tried"]), 4)
        self.assertIn("4 个出口", result["detail"])
        self.assertEqual(c.call_count, 4)

    def test_acquire_reports_an_api_failure_without_checking_any_exit(self):
        with mock.patch.object(bridge, "_node_fetch_1024_exits",
                               side_effect=RuntimeError("1024proxy 接口没给出出口（HTTP 200）：x.x.x.x not added to whitelist")), \
             mock.patch.object(bridge, "_node_check_exit") as c:
            result = bridge._acquire_1024_exit_via_node()
        self.assertFalse(result["ok"])
        self.assertIn("not added to whitelist", result["detail"])
        self.assertEqual((result["tried"], c.call_count), ([], 0))


class PoolReplacementTests(unittest.TestCase):
    def test_same_country_pool_exit_wins(self):
        with mock.patch("core.region_proxy.pick_pool_exit", return_value=(POOL_PROXY, "同地区 US")):
            self.assertEqual(bridge._pool_replacement_for(PROXY_1024, "1024·US"),
                             (POOL_PROXY, "池·US", "同地区 US"))

    def test_untested_pool_falls_back_to_any_node_reachable_exit(self):
        with mock.patch("core.region_proxy.pick_pool_exit", return_value=("", "代理池未测出地区（请先在代理池页面测速）")), \
             mock.patch.object(bridge, "ant_proxy_candidates", return_value=[POOL_PROXY]):
            self.assertEqual(bridge._pool_replacement_for(PROXY_1024, "1024·JP"),
                             (POOL_PROXY, "池", "代理池未测出地区，随机取节点可达的池出口"))

    def test_nothing_available_keeps_temporary_exit_flagged_as_1024(self):
        """沿用临时出口时地区标签必须保持 1024· 开头：后面的席位探测/查活靠它识别并再换出口。"""
        with mock.patch("core.region_proxy.pick_pool_exit", return_value=("", "代理池未测出地区")), \
             mock.patch.object(bridge, "ant_proxy_candidates", return_value=[]):
            proxy, region, why = bridge._pool_replacement_for(PROXY_1024, "1024·SG")
        self.assertEqual((proxy, region), (PROXY_1024, "1024·SG"))
        self.assertIn("暂时沿用", why)
        from core.region_proxy import is_ephemeral_proxy
        self.assertTrue(is_ephemeral_proxy(proxy, region))


class RunDriverSplitTests(unittest.TestCase):
    """run_ant_registration：出口来源不同，落库的注册代理和来源记录不同。"""

    def setUp(self):
        self.saved, self.flow_calls = [], []
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(email_provider, "acquire_email_after_input",
                                                   lambda e: str(e or "").strip() or "ann@x.test"))
        self.stack.enter_context(mock.patch.object(email_provider, "release_email", lambda *a, **kw: None))
        self.stack.enter_context(mock.patch.object(email_provider, "resolve_email_source", lambda e: "outlook"))
        self.stack.enter_context(mock.patch.object(account_export, "save_account_data",
                                                   side_effect=lambda **kw: self.saved.append(kw) or 4242))
        self.stack.enter_context(mock.patch.object(bridge, "ant_register_flow",
                                                   side_effect=lambda email, **kw: self.flow_calls.append(kw) or {
                                                       "access_token": "tok", "user_id": "u1", "user_name": "Ann",
                                                       "profile_id": "p1"}))
        self.stack.enter_context(mock.patch.object(bridge, "pick_ant_proxy", return_value=POOL_PROXY))
        self.stack.enter_context(mock.patch.object(bridge, "_acquire_1024_exit_via_node", return_value=dict(EXIT_1024)))
        self.stack.enter_context(mock.patch.object(ant_cfg, "ANT_REGISTER_EXIT_MODE", "1024proxy"))

    def _run(self):
        return bridge.run_ant_registration(None, "Ann")

    def test_1024_registration_saves_pool_exit_and_keeps_the_origin(self):
        with mock.patch("core.region_proxy.pick_pool_exit", return_value=(POOL_PROXY, "同地区 US")):
            result = self._run()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.flow_calls[0]["proxy"], PROXY_1024, "注册要走 1024 出口")
        saved = self.saved[0]
        self.assertEqual(saved["proxy_used"], POOL_PROXY, "入库的注册代理要换成代理池出口")
        self.assertEqual(saved["proxy_region"], "池·US")
        record = saved["extra"]["registration_exit"]
        self.assertEqual(record["kind"], "1024proxy")
        self.assertEqual((record["region"], record["exit"]), ("US", "203.0.113.7:8080"))
        self.assertEqual(record["pool_exit"], "192.0.2.58:6611")
        self.assertNotIn("secret", json.dumps(record), "来源记录不能带代理账号密码")

    def test_1024_registration_without_pool_exit_keeps_temporary_proxy(self):
        with mock.patch("core.region_proxy.pick_pool_exit", return_value=("", "代理池未测出地区")), \
             mock.patch.object(bridge, "ant_proxy_candidates", return_value=[]):
            self._run()
        saved = self.saved[0]
        self.assertEqual((saved["proxy_used"], saved["proxy_region"]), (PROXY_1024, "1024·US"))
        self.assertEqual(saved["extra"]["registration_exit"]["pool_exit"], "")

    def test_pool_registration_records_pool_and_no_region(self):
        with mock.patch.object(ant_cfg, "ANT_REGISTER_EXIT_MODE", "pool"):
            self._run()
        saved = self.saved[0]
        self.assertEqual((saved["proxy_used"], saved["proxy_region"]), (POOL_PROXY, None))
        self.assertEqual(saved["extra"]["registration_exit"],
                         {"kind": "proxy_pool", "exit": "192.0.2.58:6611"})

    def test_registration_failure_never_saves(self):
        self.stack.enter_context(mock.patch.object(bridge, "ant_register_flow", side_effect=RuntimeError("炸了")))
        result = self._run()
        self.assertFalse(result["success"])
        self.assertEqual(self.saved, [])


def _load_webui_app():
    """webui.app 模块。部署前验证时用环境变量 SPLIT_TEST_WEBUI_APP 指向候补文件的路径
    （本机没装 flask 跑不了这些用例，要拿到装了依赖的容器里对着候补文件跑）。"""
    path = os.environ.get("SPLIT_TEST_WEBUI_APP")
    if path:
        import importlib.util

        spec = importlib.util.spec_from_file_location("webui.app_candidate", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["webui.app_candidate"] = module
        spec.loader.exec_module(module)
        return module
    from webui import app as webui_app
    return webui_app


class DisplayNameTests(unittest.TestCase):
    POOL = ["http://user:secret@192.0.2.58:6611#美国家宽 1"]

    def setUp(self):
        self.webui_app = _load_webui_app()
        self.compact = self.webui_app._compact_account_for_list

    def name(self, **row):
        row.setdefault("id", 1)
        row.setdefault("email", "a@b.test")
        extra = row.pop("extra", None)
        if extra is not None:
            row["extra_json"] = json.dumps(extra, ensure_ascii=False)
        with mock.patch.object(self.webui_app.config_editor, "get_field_value", return_value=list(self.POOL)):
            out = self.compact(row)
        return out.get("register_proxy_name"), out

    def test_1024_origin_survives_the_switch_to_a_pool_exit(self):
        name, out = self.name(proxy_used=POOL_PROXY, proxy_region="池·US",
                              extra={"registration_exit": {"kind": "1024proxy", "region": "us"}})
        self.assertEqual(name, "1024·US→美国家宽 1")
        self.assertNotIn("secret", json.dumps(out, ensure_ascii=False))

    def test_pool_origin_gets_a_prefix(self):
        name, _ = self.name(proxy_used=POOL_PROXY,
                            extra={"registration_exit": {"kind": "proxy_pool", "exit": "192.0.2.58:6611"}})
        self.assertEqual(name, "池·美国家宽 1")

    def test_1024_exit_not_yet_replaced_shows_its_region_once(self):
        name, _ = self.name(proxy_used=PROXY_1024, proxy_region="1024·SG",
                            extra={"registration_exit": {"kind": "1024proxy", "region": "SG"}})
        self.assertEqual(name, "1024·SG")

    def test_accounts_without_a_record_are_unchanged(self):
        self.assertEqual(self.name(proxy_used=POOL_PROXY)[0], "美国家宽 1")
        self.assertEqual(self.name(proxy_used=PROXY_1024, proxy_region="1024·US")[0], "1024·US")
        self.assertEqual(self.name(proxy_used="skyvern:jp")[0], "skyvern:jp")

    def test_broken_records_are_ignored(self):
        # 只测现有列表函数自己能扛住的坏数据（JSON 解析失败、记录不是字典、空白）；
        # extra_json 是个列表时 _compact_account_for_list 本来就会崩，不在这里管。
        for bad in ("{not json", json.dumps({"registration_exit": "x"}), json.dumps({"registration_exit": None}), "   "):
            with self.subTest(extra=bad):
                self.assertEqual(self.name(proxy_used=POOL_PROXY, extra_json=bad)[0], "美国家宽 1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
