# -*- coding: utf-8 -*-
"""验出口时的 Stripe 连通性检查测试。

背景（2026-12-06）：结账页靠 js.stripe.com/basil/stripe.js 挂载支付表单，部分
埃及出口对 chatgpt.com 一切正常、对 *.stripe.com 的 TLS 握手却被线路破坏
（curl 报 wrong version number，页面报 ERR_SSL_PROTOCOL_ERROR），结账页只显示
"Unable to load payment form"。只验国家会选中这种出口：同一出口重填 3 次全
失败，整轮白费（当天 22:00 槽 #176/#199）。

需求：
  - 落区但取不到 Stripe 脚本的出口被跳过；取得到的全部保留、顺序不变
  - 只对落区出口做 Stripe 探测（落错国家的本来就跳过，不必多花时间）
  - AUTO_SUBSCRIBE_VERIFY_STRIPE=False 时退回只验国家
  - 探测自身出错或非 200 按不可用处理，绝不抛异常
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config.auto_subscribe as cfg  # noqa: E402
from config.proxy import normalize_proxy_url  # noqa: E402
from core import auto_subscribe_scheduler as sched  # noqa: E402
from core import session as sess_mod  # noqa: E402

P_BAD = normalize_proxy_url("http://128.1.12.151:7011")     # 落在 EG，但连不上 Stripe
P_GOOD = normalize_proxy_url("http://128.1.12.151:7012")    # 落在 EG，Stripe 正常
P_WRONG = normalize_proxy_url("http://128.1.12.151:7013")   # 落在 BR


class _GeoSession:
    """core.session.BrowserSession 的替身：按出口地址给落区，不发任何请求。"""

    geo = {
        P_BAD: {"ip": "156.221.20.170", "country": "EG"},
        P_GOOD: {"ip": "41.46.12.9", "country": "EG"},
        P_WRONG: {"ip": "177.54.1.2", "country": "BR"},
    }

    def __init__(self, proxy=None, detect_exit_geo=True, fingerprint_seed=None):
        self.exit_geo = dict(self.geo.get(proxy) or {})

    def close(self):
        pass


def _verify(candidates, stripe_results):
    """跑一遍 _verified_proxies_in_country，stripe_results: 出口 -> (可用, 说明)。"""
    probed = []

    def fake(proxy):
        probed.append(proxy)
        return stripe_results[proxy]

    with patch("core.session.BrowserSession", _GeoSession), \
         patch.object(sched, "_stripe_reachable", fake):
        got = sched._verified_proxies_in_country(candidates, "EG")
    return got, probed


class StripeProbeFilterTest(unittest.TestCase):
    def setUp(self):
        sess_mod._GEO_CACHE.clear()
        if hasattr(sess_mod, "_GEO_CACHE_TS"):
            sess_mod._GEO_CACHE_TS.clear()

    def tearDown(self):
        self.setUp()

    def test_stripe_blocked_exit_is_skipped(self):
        got, probed = _verify([P_BAD, P_GOOD, P_WRONG], {
            P_BAD: (False, "SSLError: wrong version number"),
            P_GOOD: (True, "1500ms"),
            P_WRONG: (True, "900ms"),
        })
        self.assertEqual(got, [P_GOOD], "连不上 Stripe 的出口不能进支付出口池")
        self.assertEqual(probed, [P_BAD, P_GOOD], "只对落区出口做 Stripe 探测")

    def test_all_reachable_kept_in_order(self):
        got, _ = _verify([P_BAD, P_GOOD], {P_BAD: (True, "a"), P_GOOD: (True, "b")})
        self.assertEqual(got, [P_BAD, P_GOOD])

    def test_switch_off_restores_country_only(self):
        def must_not_call(proxy):
            raise AssertionError("开关关着时不该探测 Stripe")

        with patch.object(cfg, "AUTO_SUBSCRIBE_VERIFY_STRIPE", False), \
             patch("core.session.BrowserSession", _GeoSession), \
             patch.object(sched, "_stripe_reachable", must_not_call):
            got = sched._verified_proxies_in_country([P_BAD, P_GOOD, P_WRONG], "EG")
        self.assertEqual(got, [P_BAD, P_GOOD])

    def test_default_is_on(self):
        self.assertTrue(cfg.AUTO_SUBSCRIBE_VERIFY_STRIPE)
        self.assertTrue(sched._verify_stripe())


class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code


class _CurlSession:
    """curl_cffi.requests.Session 的替身。类属性由各用例改写。"""
    reply = _Resp(200)
    error = None
    last = None          # (url, timeout)
    last_proxies = None

    def __init__(self, impersonate="chrome", proxies=None):
        type(self).last_proxies = proxies

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def head(self, url, timeout=None, headers=None):
        # 只该发 HEAD：拉完整脚本在慢出口上要 5～8 秒，Range 截半段 brotli 又解不出来
        if _CurlSession.error:
            raise _CurlSession.error
        type(self).last = (url, timeout)
        return _CurlSession.reply


class StripeReachableTest(unittest.TestCase):
    PROXY = "http://128.1.12.151:7011"

    def tearDown(self):
        _CurlSession.reply = _Resp(200)
        _CurlSession.error = None

    def _run(self):
        with patch("curl_cffi.requests.Session", _CurlSession):
            return sched._stripe_reachable(self.PROXY)

    def test_ok_on_200(self):
        _CurlSession.reply = _Resp(200)
        ok, why = self._run()
        self.assertTrue(ok)
        self.assertTrue(why.endswith("ms"))

    def test_probe_is_head_to_stripe_through_the_proxy(self):
        self._run()
        url, timeout = _CurlSession.last
        self.assertEqual(url, "https://js.stripe.com/basil/stripe.js")
        self.assertLessEqual(timeout, 10.0)
        self.assertEqual(_CurlSession.last_proxies,
                         {"http": self.PROXY, "https": self.PROXY})

    def test_non_200_is_unreachable(self):
        for status in (403, 206, 500):
            _CurlSession.reply = _Resp(status)
            ok, why = self._run()
            self.assertFalse(ok, status)
            self.assertIn(str(status), why)

    def test_errors_never_raise(self):
        _CurlSession.error = OSError("SSL routines::wrong version number")
        ok, why = self._run()
        self.assertFalse(ok)
        self.assertIn("wrong version number", why)


if __name__ == "__main__":
    unittest.main()
