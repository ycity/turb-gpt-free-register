# -*- coding: utf-8 -*-
import json
import unittest
from unittest.mock import Mock, patch

import core.account_export as account_export


class _CircuitSession:
    def __init__(self):
        self.blocked_until = 0.0
        self.blocked_reason = ""
        self.reset_count = 0

    def reset_circuit_breaker(self):
        self.reset_count += 1
        self.blocked_until = 0.0
        self.blocked_reason = ""


class _Response:
    def __init__(self, status, payload=None, headers=None, text="", url=""):
        self.status_code = status
        self.payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.text = text
        self.url = url

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            exc = RuntimeError(f"HTTP {self.status_code}")
            exc.response = self
            raise exc


class _OtpSession(_CircuitSession):
    def __init__(self, responses):
        super().__init__()
        self.responses = iter(responses)
        self.calls = []

    def get_auth_headers(self, **kwargs):
        return {"referer": kwargs["referer"]}

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if response.status_code in (403,429):
            self.blocked_until = 9999999999.0
        return response


class AccountExportTwofaTests(unittest.TestCase):
    def test_otp_temporary_403_reuses_same_code_session_and_backs_off(self):
        session = _OtpSession([_Response(403), _Response(403), _Response(200, {"continue_url":"https://chatgpt.com/callback"})])
        with patch("config.twofa.TWOFA_REAUTH_RETRY_DELAY", 2), \
             patch("config.twofa.TWOFA_REAUTH_MAX_ATTEMPTS", 3), \
             patch.object(account_export, "_interruptible_sleep") as sleep, \
             patch("core.openai_auth.send_email_otp") as resend:
            result = account_export._validate_twofa_otp_with_retry(session, "012345")
        self.assertEqual(result, "https://chatgpt.com/callback")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2,4])
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(session.calls[0], session.calls[1])
        self.assertEqual(session.reset_count, 2)
        resend.assert_not_called()

    def test_otp_403_exhaustion_has_diagnostics_without_secrets(self):
        session = _OtpSession([_Response(403, headers={"CF-Ray":"abc123-NRT"}) for _ in range(2)])
        with patch("config.twofa.TWOFA_REAUTH_MAX_ATTEMPTS", 2), \
             patch("config.twofa.TWOFA_REAUTH_RETRY_DELAY", 0), \
             self.assertLogs(account_export.logger, level="INFO") as captured:
            with self.assertRaises(account_export.TwofaOtpRequestError) as caught:
                account_export._validate_twofa_otp_with_retry(session, "012345")
        self.assertIn("HTTP 403", str(caught.exception))
        self.assertIn("abc123-NRT", str(caught.exception))
        self.assertNotIn("012345", str(caught.exception) + str(captured.output))
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.reset_count, 1)

    def test_otp_business_403_and_interactive_challenge_are_not_retried(self):
        responses = [
            _Response(403, {"error":{"code":"account_deactivated"}}),
            _Response(403, {"error":{"message":"permission denied"}}),
            _Response(403, {"error":"access_denied"}),
            _Response(403, headers={"cf-mitigated":"challenge"}),
            _Response(403, text="<html>cf-chl-platform</html>"),
        ]
        for response in responses:
            with self.subTest(payload=response.payload, headers=response.headers, text=response.text):
                session = _OtpSession([response])
                with patch.object(account_export, "_interruptible_sleep") as sleep:
                    with self.assertRaises(account_export.TwofaOtpRequestError):
                        account_export._validate_twofa_otp_with_retry(session, "012345")
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(session.reset_count, 0)
                sleep.assert_not_called()

    def test_otp_rate_limit_respects_retry_after_and_does_not_shorten_long_cooldown(self):
        session = _OtpSession([_Response(429, headers={"Retry-After":"10"}), _Response(200, {"continue_url":"ok"})])
        with patch("config.twofa.TWOFA_REAUTH_RETRY_DELAY", 1), patch.object(account_export, "_interruptible_sleep") as sleep:
            self.assertEqual(account_export._validate_twofa_otp_with_retry(session, "012345"), "ok")
        sleep.assert_called_once_with(10)
        for retry_after in ("900", "Wed, 21 Oct 2030 07:28:00 GMT", "9"*100):
            session = _OtpSession([_Response(429, headers={"Retry-After":retry_after})])
            with patch.object(account_export, "_interruptible_sleep") as sleep:
                with self.assertRaises(account_export.TwofaOtpRequestError):
                    account_export._validate_twofa_otp_with_retry(session, "012345")
            sleep.assert_not_called()
            self.assertEqual(session.reset_count, 0)

    def test_otp_unknown_transport_outcome_and_401_are_not_replayed(self):
        for response in (_Response(401), TimeoutError("post timed out")):
            session = _OtpSession([response])
            with self.assertRaises(Exception):
                account_export._validate_twofa_otp_with_retry(session, "012345")
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(session.reset_count, 0)

    def test_setup_uses_bounded_otp_retry_without_resending_mail(self):
        session = _OtpSession([_Response(403), _Response(200, {"continue_url":"https://chatgpt.com/callback"})])
        with patch.object(account_export, "_trigger_reauth_with_retry", return_value="auth-url"), \
             patch.object(account_export, "_follow_reauth_with_retry"), \
             patch("core.openai_auth.send_email_otp") as send, \
             patch.object(account_export, "human_delay"), \
             patch.object(account_export, "_exchange_new_token", return_value="token"), \
             patch.object(account_export, "_enroll_totp", return_value=("secret", "session")), \
             patch.object(account_export, "_activate_totp") as activate, \
             patch("config.twofa.TWOFA_REAUTH_RETRY_DELAY", 0):
            self.assertEqual(account_export.setup_2fa(session, "a@example.test", otp_code="012345"), "secret")
        send.assert_called_once_with(session)
        activate.assert_called_once_with(session, "token", "secret", "session")

    def test_setup_still_fetches_one_fresh_code_after_401(self):
        session = _OtpSession([_Response(401), _Response(200, {"continue_url":"callback"})])
        with patch.object(account_export, "_trigger_reauth_with_retry", return_value="auth-url"), \
             patch.object(account_export, "_follow_reauth_with_retry"), \
             patch("core.openai_auth.send_email_otp"), \
             patch.object(account_export, "human_delay"), \
             patch.object(account_export, "_exchange_new_token", return_value="token"), \
             patch.object(account_export, "_enroll_totp", return_value=("secret", "session")), \
             patch.object(account_export, "_activate_totp"), \
             patch("config.email.USE_EMAIL_SERVICE", True), \
             patch("core.email_provider.wait_for_otp", return_value="654321") as wait:
            self.assertEqual(account_export.setup_2fa(session, "a@example.test", otp_code="012345"), "secret")
        self.assertEqual(len(session.calls), 2)
        wait.assert_called_once()
        self.assertIn('012345', session.calls[0][1]['data'])
        self.assertIn('654321', session.calls[1][1]['data'])
        self.assertEqual(session.reset_count, 0)

    def test_callback_failure_does_not_fetch_or_use_stale_session_token(self):
        session = Mock()
        session.get.return_value = _Response(403)
        with patch.object(account_export, "fetch_session") as fetch:
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                account_export._exchange_new_token(session, "https://chatgpt.com/callback")
        fetch.assert_not_called()

    def test_authorize_403_reuses_cf_cookie_and_retries(self):
        session = _CircuitSession()
        calls = []

        def follow(_session, _auth_url):
            calls.append(1)
            if len(calls) == 1:
                session.blocked_until = 9999999999.0
                session.blocked_reason = "HTTP 403 from authorize"
                raise RuntimeError("HTTP 403 from authorize")
            return "https://auth.openai.com/email-verification"

        with patch.object(account_export, "_follow_reauth", side_effect=follow), patch(
            "config.twofa.TWOFA_REAUTH_MAX_ATTEMPTS", 3
        ), patch("config.twofa.TWOFA_REAUTH_RETRY_DELAY", 0), patch.object(
            account_export, "_interruptible_sleep"
        ) as sleep:
            result = account_export._follow_reauth_with_retry(
                session, "https://auth.openai.com/api/accounts/authorize?state=test"
            )

        self.assertEqual(result, "https://auth.openai.com/email-verification")
        self.assertEqual(len(calls), 2)
        self.assertEqual(session.reset_count, 1)
        sleep.assert_not_called()

    def test_reauth_403_stops_without_circuit_reset(self):
        session = _CircuitSession()
        calls = []

        def trigger(_session, _email):
            calls.append(1)
            if len(calls) < 3:
                session.blocked_until = 9999999999.0
                session.blocked_reason = "HTTP 403 from csrf"
                raise RuntimeError("HTTP 403 from csrf")
            return "https://auth.example/authorize"

        with patch.object(account_export, "_trigger_reauth", side_effect=trigger), patch(
            "config.twofa.TWOFA_REAUTH_MAX_ATTEMPTS", 3
        ), patch("config.twofa.TWOFA_REAUTH_RETRY_DELAY", 0), patch.object(
            account_export, "_interruptible_sleep"
        ) as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                account_export._trigger_reauth_with_retry(
                    session, "user@example.com"
                )

        self.assertEqual(len(calls), 1)
        self.assertEqual(session.reset_count, 0)
        sleep.assert_not_called()

    def test_reauth_business_400_is_not_retried(self):
        session = _CircuitSession()
        with patch.object(
            account_export, "_trigger_reauth", side_effect=RuntimeError("HTTP 400 invalid request")
        ) as trigger, patch("config.twofa.TWOFA_REAUTH_MAX_ATTEMPTS", 3):
            with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
                account_export._trigger_reauth_with_retry(
                    session, "user@example.com"
                )

        trigger.assert_called_once()
        self.assertEqual(session.reset_count, 0)

    def test_optional_bootstrap_403_does_not_block_reauth(self):
        session = _CircuitSession()

        def bootstrap_with_403(*_args, **_kwargs):
            session.blocked_until = 9999999999.0
            session.blocked_reason = (
                "HTTP 403 from https://chatgpt.com/backend-api/accounts/optimized/check"
            )

        def assert_reauth_can_start(_session, _email):
            self.assertEqual(session.blocked_until, 0.0)
            self.assertEqual(session.blocked_reason, "")
            raise RuntimeError("stop-after-assert")

        with patch(
            "core.chatgpt_bootstrap.authenticated_bootstrap",
            side_effect=bootstrap_with_403,
        ), patch.object(account_export, "human_delay"), patch.object(
            account_export, "_trigger_reauth", side_effect=assert_reauth_can_start
        ):
            with self.assertRaisesRegex(RuntimeError, "stop-after-assert"):
                account_export.setup_2fa(
                    session,
                    "user@example.com",
                    access_token="access-token",
                )

        self.assertEqual(session.reset_count, 1)

    def test_bootstrap_exception_also_clears_circuit(self):
        session = _CircuitSession()

        def bootstrap_failure(*_args, **_kwargs):
            session.blocked_until = 9999999999.0
            session.blocked_reason = "HTTP 403 from optional bootstrap"
            raise RuntimeError("bootstrap failed")

        def assert_reauth_can_start(_session, _email):
            self.assertEqual(session.blocked_until, 0.0)
            raise RuntimeError("stop-after-assert")

        with patch(
            "core.chatgpt_bootstrap.authenticated_bootstrap",
            side_effect=bootstrap_failure,
        ), patch.object(account_export, "human_delay"), patch.object(
            account_export, "_trigger_reauth", side_effect=assert_reauth_can_start
        ):
            with self.assertRaisesRegex(RuntimeError, "stop-after-assert"):
                account_export.setup_2fa(
                    session,
                    "user@example.com",
                    access_token="access-token",
                )

        self.assertEqual(session.reset_count, 1)


class _LandingSession(_CircuitSession):
    """_exchange_new_token 用的会话替身：GET / POST 按顺序返回预设响应，并记下请求。"""

    def __init__(self, get_responses, post_responses=()):
        super().__init__()
        self.get_responses = iter(get_responses)
        self.post_responses = iter(post_responses)
        self.calls = []
        self._default_workspace_id = None

    def get_auth_navigate_headers(self, **_kwargs):
        return {}

    def get_auth_headers(self, **_kwargs):
        return {}

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return next(self.get_responses)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return next(self.post_responses)


WORKSPACE_PAGE = "https://auth.openai.com/workspace?auth_page=abc"
# 选择页 HTML 里只有导航 / 请求 id，没有工作区 id（2026-12-12 #280 实测）
WORKSPACE_HTML = ('<script>"navigationId":"b8928bd3-4734-4b9f-a788-9bf6fa55743a",'
                  '"initialRouteId":"WORKSPACE_SELECTION"</script>')
PAID_WS = "2a6cecdc-beea-457c-93fd-4387a4d3462f"
CONTINUE = "https://auth.openai.com/authorize/continue?x=0"


class WorkspaceSelectionTests(unittest.TestCase):
    """已开通 Team 的号重认证后停在 workspace 选择页（2026-12-12 #280）。"""

    @staticmethod
    def _no_sentinel():
        return patch("core.openai_auth.request_sentinel_token", side_effect=RuntimeError("no sentinel in tests"))

    def test_team_landing_submits_paid_workspace_then_follows_redirect(self):
        session = _LandingSession(
            [_Response(200, url=WORKSPACE_PAGE, text=WORKSPACE_HTML),
             _Response(200, url="https://chatgpt.com/")],
            [_Response(302, headers={"location": "/authorize/continue?x=1"})])
        with patch.object(account_export, "fetch_session", return_value={"accessToken": "new-token"}) as fetch, \
             self._no_sentinel():
            token = account_export._exchange_new_token(session, CONTINUE, workspace_id=PAID_WS)
        self.assertEqual(token, "new-token")
        method, url, kwargs = session.calls[1]
        self.assertEqual((method, url), ("POST", "https://auth.openai.com/api/accounts/workspace/select"))
        self.assertEqual(json.loads(kwargs["data"]), {"workspace_id": PAID_WS})    # 不是 HTML 里的 UUID
        self.assertEqual(session.calls[2][:2], ("GET", "https://auth.openai.com/authorize/continue?x=1"))
        fetch.assert_called_once_with(session)

    def test_without_any_workspace_id_it_raises_instead_of_guessing_from_html(self):
        session = _LandingSession([_Response(200, url=WORKSPACE_PAGE, text=WORKSPACE_HTML)])
        with patch("core.codex_oauth._get_workspace_id",
                   side_effect=RuntimeError("找不到 oai-client-auth-session cookie")), \
             patch.object(account_export, "fetch_session") as fetch:
            with self.assertRaisesRegex(RuntimeError, "取不到 workspace_id"):
                account_export._exchange_new_token(session, CONTINUE)
        self.assertEqual([call[0] for call in session.calls], ["GET"])     # 没拿页面里的 UUID 去试
        fetch.assert_not_called()

    def test_rejected_selection_reports_status_and_body(self):
        session = _LandingSession([_Response(200, url=WORKSPACE_PAGE)],
                                  [_Response(403, text='{"error":"forbidden"}')])
        with self._no_sentinel(), patch.object(account_export, "fetch_session") as fetch:
            with self.assertRaisesRegex(RuntimeError, "status=403") as caught:
                account_export._exchange_new_token(session, CONTINUE, workspace_id=PAID_WS)
        self.assertIn("forbidden", str(caught.exception))
        fetch.assert_not_called()

    def test_falls_back_to_session_default_workspace(self):
        session = _LandingSession(
            [_Response(200, url=WORKSPACE_PAGE, text=WORKSPACE_HTML),
             _Response(200, url="https://chatgpt.com/")],
            [_Response(200, payload={"next": "/authorize/continue?x=2"})])
        session._default_workspace_id = "11111111-1111-1111-1111-111111111111"
        with patch("core.codex_oauth._get_workspace_id", side_effect=RuntimeError("no cookie")), \
             self._no_sentinel(), \
             patch.object(account_export, "fetch_session", return_value={"accessToken": "new-token"}):
            account_export._exchange_new_token(session, CONTINUE)
        self.assertEqual(json.loads(session.calls[1][2]["data"]),
                         {"workspace_id": "11111111-1111-1111-1111-111111111111"})

    def test_personal_account_landing_never_selects(self):
        session = _LandingSession([_Response(200, url="https://chatgpt.com/")])
        with patch.object(account_export, "fetch_session", return_value={"accessToken": "new-token"}):
            self.assertEqual(account_export._exchange_new_token(session, CONTINUE, workspace_id=PAID_WS), "new-token")
        self.assertEqual([call[0] for call in session.calls], ["GET"])

    def test_setup_2fa_forwards_workspace_id(self):
        session = _OtpSession([_Response(200, {"continue_url": "https://chatgpt.com/callback"})])
        with patch.object(account_export, "_trigger_reauth_with_retry", return_value="auth-url"), \
             patch.object(account_export, "_follow_reauth_with_retry"), \
             patch("core.openai_auth.send_email_otp"), \
             patch.object(account_export, "human_delay"), \
             patch.object(account_export, "_exchange_new_token", return_value="token") as exchange, \
             patch.object(account_export, "_enroll_totp", return_value=("secret", "session")), \
             patch.object(account_export, "_activate_totp"):
            self.assertEqual(
                account_export.setup_2fa(session, "a@example.test", otp_code="012345", workspace_id=PAID_WS),
                "secret")
        exchange.assert_called_once()
        self.assertEqual(exchange.call_args.kwargs.get("workspace_id"), PAID_WS)


if __name__ == "__main__":
    unittest.main()
