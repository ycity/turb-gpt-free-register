# -*- coding: utf-8 -*-
"""等 callback 期间补做手机验证（2026-12-12 #177）。

出口慢的号，2FA 页在密码阶段的检查窗口之后才出现。主流程里的手机验证那一步
跑在 2FA 之前，那时页面还不是 add-phone，被判成"不需要"跳过；2FA 在
_finish_consent_workspace 里补填通过后，页面到了 add-phone，却没有逻辑处理，
只能等到 callback 超时。#177 连跑两次都是「等待 Codex callback 超时，最后
URL=https://auth.openai.com/add-phone」。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import roxy_codex_oauth as roxy  # noqa: E402

CALLBACK = "http://localhost:1455/auth/callback?code=ac.test"
MFA_URL = "https://auth.openai.com/mfa-challenge/6b06c65d6dec819196c78bdb7c7c57a5"
ADD_PHONE_URL = "https://auth.openai.com/add-phone"
PHONE_CODE_URL = "https://auth.openai.com/phone-verification"
CONSENT_URL = "https://auth.openai.com/oauth/authorize?client_id=app_x"


class _Clock:
    """可控时钟：sleep 直接推进时间，测试不用真等。"""

    def __init__(self):
        self.now = 1_000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += float(seconds)


class _Driver:
    def __init__(self, url):
        self.current_url = url


class FinishConsentWorkspacePhoneTest(unittest.TestCase):
    def _run(self, *, url, add_phone_form=False, phone_code_page=False,
             mfa_page=False, phone_cost=0.0):
        clock = _Clock()
        calls = {"phone": 0, "mfa_fill": 0}
        ready = {"callback": False}

        def phone(_driver):
            calls["phone"] += 1
            clock.now += phone_cost
            ready["callback"] = True  # 手机验证通过后，授权页才跳 callback

        def extract(_driver):
            return CALLBACK if ready["callback"] else ""

        def mfa_fill(_driver, _email, timeout=75):
            calls["mfa_fill"] += 1
            return True

        replacements = {
            "time": clock,
            "_extract_callback_url_from_any_window": extract,
            "_is_mfa_challenge_page": lambda _d: mfa_page,
            "_has_strict_add_phone_form": lambda _d: add_phone_form,
            "_is_phone_code_page": lambda _d: phone_code_page,
            "_do_phone_verification_if_present": phone,
            "_fill_mfa_challenge_if_present": mfa_fill,
            "_click_if_present": lambda _d, _selectors, timeout=3: False,
            "_wait_for_callback": lambda _d, timeout=None: "WAIT_FALLBACK",
        }
        with mock.patch.multiple(roxy, **replacements), \
                mock.patch.object(roxy._roxy_cfg, "ROXY_CODEX_CALLBACK_TIMEOUT", 60, create=True):
            result = roxy._finish_consent_workspace(_Driver(url), email="a@b.com")
        return result, calls

    def test_add_phone_after_late_mfa_runs_phone_step_once(self):
        result, calls = self._run(url=MFA_URL, add_phone_form=True)
        self.assertEqual(result, CALLBACK)
        self.assertEqual(calls["mfa_fill"], 1)
        self.assertEqual(calls["phone"], 1)

    def test_callback_window_restarts_after_phone_step(self):
        """买号加等短信的时间超过原来的等待窗口，也不能刚过手机验证就超时。"""
        result, calls = self._run(url=MFA_URL, add_phone_form=True, phone_cost=500)
        self.assertEqual(result, CALLBACK)
        self.assertEqual(calls["phone"], 1)

    def test_add_phone_without_mfa_is_still_handled(self):
        """没经过补填 2FA、页面只是比主流程的检查晚到，同样要补做。"""
        result, calls = self._run(url=ADD_PHONE_URL, add_phone_form=True)
        self.assertEqual(result, CALLBACK)
        self.assertEqual(calls["mfa_fill"], 0)
        self.assertEqual(calls["phone"], 1)

    def test_consent_page_never_buys_number(self):
        result, calls = self._run(url=CONSENT_URL)
        self.assertEqual(result, "WAIT_FALLBACK")
        self.assertEqual(calls["phone"], 0)
        self.assertEqual(calls["mfa_fill"], 0)

    def test_phone_code_page_alone_is_not_enough(self):
        """验证码页的判断比较宽（页面文案里提到 phone 也算），只在补填过 2FA 后才认。"""
        result, calls = self._run(url=PHONE_CODE_URL, phone_code_page=True)
        self.assertEqual(result, "WAIT_FALLBACK")
        self.assertEqual(calls["phone"], 0)

    def test_phone_failure_propagates(self):
        """手机验证换号重试用尽要照常报失败，不能吞掉后继续等 callback。"""
        clock = _Clock()
        with mock.patch.multiple(
            roxy,
            time=clock,
            _extract_callback_url_from_any_window=lambda _d: "",
            _is_mfa_challenge_page=lambda _d: False,
            _has_strict_add_phone_form=lambda _d: True,
            _is_phone_code_page=lambda _d: False,
            _click_if_present=lambda _d, _s, timeout=3: False,
            _do_phone_verification_if_present=mock.Mock(side_effect=RuntimeError("no numbers")),
        ), mock.patch.object(roxy._roxy_cfg, "ROXY_CODEX_CALLBACK_TIMEOUT", 60, create=True):
            with self.assertRaisesRegex(RuntimeError, "no numbers"):
                roxy._finish_consent_workspace(_Driver(ADD_PHONE_URL), email="a@b.com")


if __name__ == "__main__":
    unittest.main()
