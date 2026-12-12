# -*- coding: utf-8 -*-
"""
注册后处理模块：
    1. 拉取 /api/auth/session，从中抽取 accessToken / user 信息
    2. 设置 2FA（TOTP），返回 secret
    3. 把账号信息（邮箱 + accessToken + TOTP secret）保存到 SQLite

整体复用注册阶段的 BrowserSession（同一 cookie jar / 同一 IP / 同一 UA），
避免再起新会话被风控关联或缺失登录态。
"""
import json
import logging
import random
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import pyotp

from core.session import BrowserSession
from core.humanize import delay as human_delay
from core.http_diagnostics import response_summary
from core.openai_auth import _check_stop_requested, _interruptible_sleep

logger = logging.getLogger(__name__)


def _checkpoint_totp(session, *, secret=None, pending=None) -> None:
    callback = getattr(session, "_registration_credential_checkpoint", None)
    # MagicMock/旧会话没有显式安装的回调，不应意外执行动态属性。
    if "_registration_credential_checkpoint" in vars(session) and callable(callback):
        callback(totp_secret=secret, pending=pending)


def _clear_twofa_session_circuit(
    session: BrowserSession, *, source: str = "可选预热"
) -> None:
    """清理 2FA 可恢复步骤产生的熔断状态。

    登录态 bootstrap 会访问若干非关键前端接口；其中任意一个接口的 403 都会
    触发 BrowserSession 的通用熔断器。预热本身允许失败，因此不能让该熔断继续
    拦截后面的正式重认证请求（尤其是 ``/api/auth/csrf``）。
    """
    blocked_reason = str(getattr(session, "blocked_reason", "") or "")
    reset = getattr(session, "reset_circuit_breaker", None)
    if callable(reset):
        reset()
    elif getattr(session, "blocked_until", 0.0):
        # 兼容测试桩或旧版 BrowserSession。
        session.blocked_until = 0.0
        session.blocked_reason = ""
    if blocked_reason:
        logger.info("[2FA] 已清理%s产生的熔断状态：%s", source, blocked_reason)


_RETRYABLE_REAUTH_HINTS = (
    "403", "408", "425", "429", "500", "502", "503", "504",
    "proxy", "socks", "timeout", "timed out", "connection", "closed",
    "reset", "temporarily unavailable", "熔断冷却",
)


def _is_cf_challenge_response(response) -> bool:
    """区分 Cloudflare 质询和业务拒绝。

    两者都是 403，但含义完全不同：质询是出口 IP 被风控拦下，换会话重试有意义；
    业务拒绝（如 token 失效）重试多少次都一样。Cloudflare 用 `cf-mitigated:
    challenge` 明确标注质询，正文是 HTML 而不是 JSON。
    """
    if response is None:
        return False
    headers = {str(k).lower(): str(v) for k, v in (getattr(response, "headers", {}) or {}).items()}
    if headers.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return content_type == "text/html" and bool(headers.get("cf-ray"))


def _is_retryable_reauth_error(exc: BaseException) -> bool:
    """仅重试限流、服务端错误和传输故障，不重试普通业务 4xx。"""
    from core.registration_service import StopRequested
    if isinstance(exc, StopRequested):
        return False
    response = getattr(exc, "response", None)
    try:
        status = int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    if status:
        return status in (403, 408, 425, 429) or status >= 500
    text = str(exc or "").lower()
    return any(hint in text for hint in _RETRYABLE_REAUTH_HINTS)


def _trigger_reauth_with_retry(
    session: BrowserSession,
    email: str,
    *,
    on_challenge=None,
) -> str:
    """对 CSRF + signin 阶段的临时故障执行有限指数退避重试。

    on_challenge 可选，撞到 Cloudflare 质询时调用，返回一个新的 BrowserSession
    则改用新出口重试。被质询的是出口 IP，换 IP 比在原出口上空转有效。
    """
    from config import twofa as _twofa_cfg

    max_attempts = max(1, min(8, int(
        getattr(_twofa_cfg, "TWOFA_REAUTH_MAX_ATTEMPTS", 3) or 3
    )))
    base_delay = max(0.0, min(60.0, float(
        getattr(_twofa_cfg, "TWOFA_REAUTH_RETRY_DELAY", 3.0) or 0.0
    )))
    last_exc: BaseException | None = None

    for attempt in range(1, max_attempts + 1):
        _check_stop_requested()
        try:
            auth_url = _trigger_reauth(session, email)
            if attempt > 1:
                logger.info("[2FA] 重认证发起重试成功：attempt=%s/%s", attempt, max_attempts)
            return auth_url
        except Exception as exc:
            last_exc = exc
            retryable = _is_retryable_reauth_error(exc)
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            # CSRF/signin 的明确业务拒绝不通过清除本地熔断反复重放；但 Cloudflare
            # 质询同样是 403，它只说明当前出口被拦截，退避后重试是有意义的。
            is_403 = str(status) == "403" or (status is None and re.search(r"\b403\b", str(exc)))
            if is_403:
                retryable = _is_cf_challenge_response(response)
            if attempt >= max_attempts or not retryable:
                logger.warning(
                    "[2FA] 重认证发起失败且不再重试：attempt=%s/%s retryable=%s error=%s: %s",
                    attempt, max_attempts, retryable, type(exc).__name__, str(exc)[:200],
                )
                raise
            if is_403:
                logger.info(
                    "[2FA] 识别为 Cloudflare 质询而非业务拒绝，退避后重试：attempt=%s/%s",
                    attempt, max_attempts,
                )
                if on_challenge is not None:
                    try:
                        replacement = on_challenge(attempt)
                    except Exception as swap_exc:
                        replacement = None
                        logger.warning(
                            "[2FA] 切换代理出口失败，继续沿用当前出口：%s: %s",
                            type(swap_exc).__name__, str(swap_exc)[:160],
                        )
                    if replacement is not None:
                        session = replacement

            # 403/429 已开启 BrowserSession 熔断；不清理会导致下一轮在本地直接失败。
            _clear_twofa_session_circuit(session, source="重认证请求")
            delay = min(120.0, base_delay * (2 ** (attempt - 1)))
            logger.warning(
                "[2FA] 重认证发起临时失败：attempt=%s/%s error=%s: %s；%.1fs 后重试",
                attempt, max_attempts, type(exc).__name__, str(exc)[:200], delay,
            )
            if delay > 0:
                _interruptible_sleep(delay)

    assert last_exc is not None
    raise last_exc


def _follow_reauth_with_retry(session: BrowserSession, auth_url: str) -> str:
    """重试跨站 authorize 导航；首个 403 下发的 CF Cookie 可供下一轮复用。"""
    from config import twofa as _twofa_cfg

    max_attempts = max(1, min(8, int(
        getattr(_twofa_cfg, "TWOFA_REAUTH_MAX_ATTEMPTS", 3) or 3
    )))
    base_delay = max(0.0, min(60.0, float(
        getattr(_twofa_cfg, "TWOFA_REAUTH_RETRY_DELAY", 3.0) or 0.0
    )))

    # 新建协议会话此前会从 ChatGPT 直接命中复杂 authorize URL，auth 域没有
    # document/locale/CF Cookie 上下文。先用简单页面做 best-effort 预热；预热
    # 和正式 authorize 仍严格复用同一个 BrowserSession/deviceId/Cookie Jar。
    _warm_auth_document_for_reauth(session)

    for attempt in range(1, max_attempts + 1):
        _check_stop_requested()
        try:
            result = _follow_reauth(session, auth_url)
            if attempt > 1:
                logger.info("[2FA] authorize 导航重试成功：attempt=%s/%s", attempt, max_attempts)
            return result
        except Exception as exc:
            retryable = _is_retryable_reauth_error(exc)
            if attempt >= max_attempts or not retryable:
                logger.warning(
                    "[2FA] authorize 导航失败且不再重试：attempt=%s/%s retryable=%s error=%s: %s",
                    attempt, max_attempts, retryable, type(exc).__name__, str(exc)[:200],
                )
                raise

            # 403 响应通常会刷新 __cf_bm。清理本地熔断但保留 Cookie Jar，
            # 下一轮继续使用同一 OAuth state 和新 Cookie 导航。
            _clear_twofa_session_circuit(session, source="authorize 导航")
            delay = min(120.0, base_delay * (2 ** (attempt - 1)))
            logger.warning(
                "[2FA] authorize 导航临时失败：attempt=%s/%s error=%s: %s；"
                "%.1fs 后复用 CF Cookie 重试",
                attempt, max_attempts, type(exc).__name__, str(exc)[:200], delay,
            )
            if delay > 0:
                _interruptible_sleep(delay)

    raise RuntimeError("authorize 导航重试耗尽")


def _warm_auth_document_for_reauth(session: BrowserSession) -> None:
    """预热 auth.openai.com 顶层文档；403 时保留新 Cookie 后有限重试。"""
    from core.registration_service import StopRequested
    get_headers = getattr(session, "get_auth_navigate_headers", None)
    request_get = getattr(session, "get", None)
    if not callable(get_headers) or not callable(request_get):
        return
    headers = get_headers(referer="", user_initiated=False)
    for attempt in range(1, 3):
        _check_stop_requested()
        try:
            resp = request_get(
                "https://auth.openai.com/log-in",
                headers=headers,
                allow_redirects=True,
            )
            status = int(getattr(resp, "status_code", 0) or 0)
            if status < 400:
                logger.info("[2FA] Auth document 预热完成")
                return
            logger.info("[2FA] Auth document 预热返回 HTTP %s，保留响应 Cookie", status)
        except StopRequested:
            raise
        except Exception as exc:
            logger.debug("[2FA] Auth document 预热异常：%s: %s", type(exc).__name__, str(exc)[:160])
        _clear_twofa_session_circuit(session, source="Auth document 预热")
        if attempt < 2:
            _interruptible_sleep(float(attempt))
    logger.info("[2FA] Auth document 预热未通过，继续正式 authorize 重试链")


def _post_register_dwell_seconds(seconds_range: str | None = None) -> float:
    if seconds_range is None:
        try:
            from config import register as _register_cfg

            raw = str(getattr(_register_cfg, "POST_REGISTER_DWELL_SECONDS_RANGE", "5,15") or "0,0").strip()
        except Exception:
            raw = "0,0"
    else:
        raw = str(seconds_range or "0,0").strip()
    try:
        parts = [float(x.strip()) for x in raw.replace(";", ",").replace("|", ",").split(",") if x.strip()]
        if not parts:
            lo = hi = 0.0
        elif len(parts) == 1:
            lo = hi = parts[0]
        else:
            lo, hi = parts[0], parts[1]
    except Exception:
        lo = hi = 0.0
    lo, hi = max(0.0, lo), max(0.0, hi)
    if hi < lo:
        lo, hi = hi, lo
    seconds = random.uniform(lo, hi) if hi > lo else lo
    return max(0.0, min(300.0, seconds))


def post_register_dwell(
    email: str,
    *,
    label: str = "注册后",
    seconds_range: str | None = None,
) -> None:
    """注册成功后随机停留一段时间；供不同浏览器驱动复用。"""
    seconds = _post_register_dwell_seconds(seconds_range)
    if seconds <= 0:
        return
    logger.info("[%s] 注册成功后随机停留 %.1fs：%s", label, seconds, email)
    _interruptible_sleep(seconds)


def _account_material_line(email: str, row: dict | None = None) -> str:
    """优先输出 Outlook 原始素材；没有素材时退回邮箱地址。"""
    if row:
        base = row.get("original_email_line") or row.get("email") or email
        password = ""
        if isinstance(row.get("extra_json"), str) and row.get("extra_json"):
            try:
                extra = json.loads(str(row.get("extra_json") or ""))
                password = str(extra.get("registration_password") or "").strip()
            except Exception:
                password = ""
        if not password:
            password = str(row.get("password") or "").strip()
        parts = [p for p in str(base or "").split("----") if p != ""]
        if password:
            if not parts:
                base = password
            elif len(parts) == 1:
                if parts[0] != password:
                    parts.insert(1, password)
                base = "----".join(parts)
            elif parts[1] != password:
                looks_like_material = (
                    parts[1].startswith("M.")
                    or parts[1].startswith("m.")
                    or (len(parts[1]) >= 32 and parts[1].count("-") >= 4)
                    or any(ch in parts[1] for ch in ("@", ":", "/", "\\"))
                )
                if looks_like_material:
                    parts.insert(1, password)
                    base = "----".join(parts)
        return base
    return email


def _account_copy_line(
    material_line: str,
    access_token: str,
    gpt_password: str | None = None,
    totp_secret: str | None = None,
) -> str:
    """生成包含 token 的整行归档，方便从批次汇总文件里复制。"""
    parts = [material_line, access_token]
    if gpt_password or totp_secret:
        parts.append(str(gpt_password or ""))
    if totp_secret:
        parts.append(totp_secret)
    return "----".join(parts)


def create_batch_archive_dir(count: int, workers: int = 1) -> None:
    """兼容旧调用方；批次数据现在直接保存到 SQLite，不创建归档目录。"""
    return None


def _append_batch_archive(
    *,
    row_id: int,
    email: str,
    access_token: str,
    totp_secret: str | None,
    email_source: str | None,
    proxy_used: str | None,
    extra: dict,
    batch_dir: Path | None,
) -> None:
    """兼容旧调用方；注册账号已经由 db.insert_account 保存到 SQLite。"""
    from core import db
    # 参数保留是为了兼容注册驱动；不再读取 batch_dir 或写入任何归档文件。
    _ = (db, row_id, email, access_token, totp_secret, email_source, proxy_used, extra, batch_dir)
    return None


def follow_oauth_callback(session: BrowserSession, continue_url: str, referer: str = "https://auth.openai.com/about-you") -> str:
    """
    步骤12.5: 跟随 create_account 返回的 continue_url，完成 OAuth 回调。

    create_account 成功后返回的 continue_url 一般指向
        https://auth.openai.com/authorize/continue?...
    它会再 302 到
        https://chatgpt.com/api/auth/callback/openai?code=...&state=...
    回调请求会让 chatgpt.com 设置 `__Secure-next-auth.session-token` cookie，
    之后 /api/auth/session 才能返回 accessToken。

    Returns:
        重定向链最终落点 URL（一般是 chatgpt.com 站内地址）
    """
    if not continue_url:
        raise ValueError("continue_url 为空，无法完成 OAuth 回调")

    # continue_url 通常是 auth.openai.com/authorize/continue；
    # OTP 后 external_url 分支也可能直接给 chatgpt.com 回调地址。
    # 按目标域名选择导航头，避免 auth step 正确但请求头语义不一致。
    if str(continue_url).startswith("https://chatgpt.com"):
        headers = session.get_chatgpt_navigate_headers(referer=referer)
    else:
        headers = session.get_auth_navigate_headers(referer=referer)

    logger.info(f"[OAuth回调] 跟随 continue_url 完成 OAuth 回调...")
    resp = session.get(continue_url, headers=headers, allow_redirects=True)
    # 必须在本阶段暴露 callback 的 403/429；否则 BrowserSession 虽已熔断，
    # 错误却会延迟到 fetch_session，查活无法针对 callback 原请求重试。
    resp.raise_for_status()
    observe = getattr(session, "observe_chatgpt_document", None)
    if callable(observe):
        observe(resp)
    log_cookies = getattr(session, "log_cookie_names", None)
    if callable(log_cookies):
        log_cookies("oauth_callback_complete")
    logger.info(f"[OAuth回调] 完成, 最终落点: {resp.url}")
    return resp.url


def fetch_session(session: BrowserSession) -> dict:
    """
    GET https://chatgpt.com/api/auth/session
    注册成功后立刻调用，拿到 accessToken / user / account / expires。

    Returns:
        完整 session JSON，包含字段:
            - accessToken: str (Bearer token, 用于 backend-api 调用)
            - user: {id, name, email, idp, iat, mfa}
            - account: {id, planType, structure, ...}
            - expires: ISO 时间字符串
    """
    url = "https://chatgpt.com/api/auth/session"
    headers = session.get_nextauth_headers(referer="https://chatgpt.com/")

    logger.info("[Session] 拉取 ChatGPT session 信息...")
    resp = session.get(url, headers=headers)
    resp.raise_for_status()
    if resp.status_code != 200:
        raise RuntimeError(f"session 返回非预期状态: {resp.status_code}")
    data = resp.json()

    if not isinstance(data, dict):
        raise RuntimeError("session 返回非对象 JSON")
    token = data.get("accessToken") or data.get("access_token")
    if token and not isinstance(token, str):
        raise RuntimeError("session 返回无效 accessToken 类型")
    if data.get("error") or data.get("success") is False:
        raise RuntimeError("session 返回业务失败")
    if token:
        data["accessToken"] = token

    if not data.get("accessToken"):
        logger.error(f"[Session] 响应中没有 accessToken: {data}")
        raise RuntimeError("未拿到 accessToken，登录态可能未建立")

    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    data["user"], data["account"] = user, account
    logger.info(
        f"[Session] 成功，user_id={user.get('id')}, email={user.get('email')}, "
        f"plan={account.get('planType')}, mfa={user.get('mfa')}"
    )
    return data


def _trigger_reauth(session: BrowserSession, email: str) -> str:
    """
    步骤2-3: 发起密码重认证，返回 OpenAI authorize URL。
    重定向链会自动触发邮箱发送一份新的 OTP（用于 2FA 重认证）。
    """
    # 重新拿一次 csrf（旧的可能已过期）
    csrf_url = "https://chatgpt.com/api/auth/csrf"
    csrf_resp = session.get(csrf_url, headers=session.get_nextauth_headers(referer="https://chatgpt.com/"))
    if csrf_resp.status_code >= 400:
        logger.warning("[2FA] CSRF 请求被拒绝：%s", response_summary(csrf_resp))
    csrf_resp.raise_for_status()
    data = csrf_resp.json()
    csrf_token = data.get("csrfToken") if isinstance(data, dict) else None
    if csrf_resp.status_code != 200 or not isinstance(csrf_token, str) or not csrf_token.strip():
        raise RuntimeError("重认证 CSRF 响应缺少有效 csrfToken")
    logger.info(f"[2FA] 重认证 CSRF: {csrf_token[:20]}...")

    # POST /api/auth/signin/openai 带 reauth 参数
    query = {
        "connection": "password",
        "login_hint": email,
        "reauth": "password",
        "max_age": "0",
        "ext-oai-did": session.device_id,
    }
    signin_url = "https://chatgpt.com/api/auth/signin/openai?" + urlencode(query)

    headers = session.get_nextauth_headers(referer="https://chatgpt.com/")
    headers["content-type"] = "application/x-www-form-urlencoded"
    headers["origin"] = "https://chatgpt.com"

    body = urlencode({
        "callbackUrl": "https://chatgpt.com/?action=enable&factor=totp",
        "csrfToken": csrf_token,
        "json": "true",
    })

    logger.info("[2FA] 发起重认证 signin/openai...")
    resp = session.post(signin_url, headers=headers, data=body)
    if resp.status_code >= 400:
        logger.warning("[2FA] signin 请求被拒绝：%s", response_summary(resp))
    resp.raise_for_status()
    data = resp.json()
    auth_url = data.get("url") if isinstance(data, dict) else None
    if not auth_url:
        raise RuntimeError(f"未拿到 reauth authorize URL: {resp.text}")
    from core.openai_auth import _auth_page_url
    return _auth_page_url(auth_url)


def _follow_reauth(session: BrowserSession, auth_url: str) -> str:
    """
    步骤3: 跟随 authorize URL 触发邮箱 OTP 发送。
    auth.openai.com 会重定向到 /email-verification 页面，期间发送 OTP 邮件。
    """
    headers = session.get_auth_navigate_headers(referer="https://chatgpt.com/")
    logger.info("[2FA] 跟随 authorize URL，触发 OTP 发送...")
    resp = session.get(auth_url, headers=headers, allow_redirects=True)
    resp.raise_for_status()
    logger.info(f"[2FA] 落点 URL: {resp.url}")
    return str(getattr(resp, "url", "") or "")


class TwofaOtpRequestError(RuntimeError):
    """保留响应供上层识别，但不将响应体、OTP 或凭证写入错误日志。"""
    def __init__(self, response, *, code: str, challenge: bool, business_error: bool = False):
        self.response = response
        self.status_code = int(response.status_code)
        self.error_code = code
        self.challenge = challenge
        self.business_error = business_error
        headers = {str(k).lower(): str(v) for k, v in (getattr(response, "headers", {}) or {}).items()}
        request_id = headers.get("cf-ray") or headers.get("x-request-id") or ""
        request_id = re.sub(r"[^a-zA-Z0-9_-]", "", request_id)[:80]
        hint = ("服务端要求交互验证，自动重试已停止，可在官方页面完成设置" if challenge else
                "服务端明确拒绝重认证，请检查账号或登录权限" if code or business_error else
                "重认证 OTP 请求被拒绝，未返回明确错误码")
        super().__init__(f"{hint}（HTTP {self.status_code}，阶段=OTP 验证" +
                         (f"，error_code={code}" if code else "") +
                         (f"，request_id={request_id}" if request_id else "") + "）")


def _otp_request_error(response) -> TwofaOtpRequestError:
    try:
        payload = response.json()
    except Exception:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    code = (error.get("code") or error.get("type") or "") if isinstance(error, dict) else ""
    if not code and isinstance(payload, dict):
        code = payload.get("code") or payload.get("error_code") or ""
    # 仅允许短错误标识，避免把服务端回显的敏感内容混入日志。
    code = str(code)
    code = code if re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", code) else ""
    headers = {str(k).lower(): str(v) for k, v in (getattr(response, "headers", {}) or {}).items()}
    body = str(getattr(response, "text", "") or "")[:8192].lower()
    challenge = (headers.get("cf-mitigated", "").lower() == "challenge" or
                 any(marker in body for marker in ("cf-chl-", "challenge-platform", "captcha")))
    return TwofaOtpRequestError(response, code=code, challenge=challenge, business_error=bool(error))


def _validate_twofa_otp_with_retry(session: BrowserSession, code: str) -> str:
    """只重试无业务拒绝的 403/429；不重发邮件，不重放结果未知的超时 POST。"""
    from config import twofa as cfg
    attempts = max(1, min(8, int(getattr(cfg, "TWOFA_REAUTH_MAX_ATTEMPTS", 3) or 3)))
    delay = max(0.0, min(60.0, float(getattr(cfg, "TWOFA_REAUTH_RETRY_DELAY", 3.0) or 0.0)))
    for attempt in range(1, attempts + 1):
        _check_stop_requested()
        try:
            return _validate_reauth_otp(session, code)
        except TwofaOtpRequestError as exc:
            if exc.challenge or exc.error_code or exc.business_error or attempt >= attempts:
                raise
            headers = {str(k).lower(): str(v) for k, v in (getattr(exc.response, "headers", {}) or {}).items()}
            retry_after = headers.get("retry-after", "").strip()
            # 非数字（HTTP-date）或较长冷却交回用户，不能提前重试违反服务端冷却。
            if retry_after and (not retry_after.isdigit() or len(retry_after) > 3 or int(retry_after) > 120):
                raise
            wait = max(min(120.0, delay * 2 ** (attempt - 1)), int(retry_after or 0))
            logger.warning("[2FA] OTP 请求临时拒绝 HTTP %s，%.1fs 后复用原会话重试（%s/%s），不重新发码",
                           exc.status_code, wait, attempt, attempts)
            if wait:
                _interruptible_sleep(wait)
            _clear_twofa_session_circuit(session, source="OTP 临时拒绝")
    raise RuntimeError("2FA OTP 重试耗尽")


def _validate_reauth_otp(session: BrowserSession, code: str) -> str:
    """
    步骤4: 提交邮箱 OTP 验证。
    返回 continue_url（带 code 参数的 callback URL，用于跳回 chatgpt.com）。
    """
    url = "https://auth.openai.com/api/accounts/email-otp/validate"
    headers = session.get_auth_headers(referer="https://auth.openai.com/email-verification")
    body = json.dumps({"code": code})

    logger.info("[2FA] 提交邮箱重认证 OTP（验证码已隐藏）")
    resp = session.post(url, headers=headers, data=body)
    if resp.status_code in (403, 429):
        raise _otp_request_error(resp)
    resp.raise_for_status()
    data = resp.json()
    continue_url = data.get("continue_url")
    if not continue_url:
        raise RuntimeError(f"OTP 验证响应缺少 continue_url: {data}")
    return continue_url


def _select_workspace_or_raise(session: BrowserSession, final_url: str, workspace_id: str = "") -> None:
    """落在 workspace 选择页（已开通 Team 的账号重认证后会这样）：选中工作区并跟随回调。

    workspace_id 优先用调用方传进来的——账号库里的 paid_workspace_account_id 最可靠。
    2026-12-12 #280 的教训：ChatGPT 登录链路不下发 oai-client-auth-session cookie，
    选择页的 HTML 里也只有导航 / 请求 id。以前从 HTML 抓第一个 UUID 当工作区 id 提交，
    被拒后不吭声地往下走，最后在 fetch_session 报"未拿到 accessToken，登录态可能
    未建立"——真正的原因（提交的是页面里的随机 UUID、或是被风控拒了）全丢了。
    """
    ws_id = str(workspace_id or "").strip() or None
    if not ws_id:
        try:
            from core.codex_oauth import _get_workspace_id
            ws_id = _get_workspace_id(session)
        except Exception:  # noqa: BLE001 - 这条链路常常没有那个 cookie，换下一种取法
            pass
    if not ws_id:
        ws_id = getattr(session, "_default_workspace_id", None)
    if not ws_id:
        raise RuntimeError("停在 Workspace 选择页但取不到 workspace_id（账号库里没有 "
                           "paid_workspace_account_id）：%s" % final_url[:100])

    logger.info("[2FA] 检测到 Workspace 选择页 (%s)，选择 workspace_id=%s 继续回调...", final_url[:80], ws_id)
    post_headers = session.get_auth_headers(referer=final_url)
    try:
        from core.openai_auth import build_sentinel_header, request_sentinel_token
        sentinel_resp = request_sentinel_token(session, "authorize_continue")
        sh, soh = build_sentinel_header(session, sentinel_resp, "authorize_continue")
        if sh:
            post_headers["openai-sentinel-token"] = sh
        if soh:
            post_headers["openai-sentinel-so-token"] = soh
    except Exception:  # noqa: BLE001 - sentinel 失败也先试一把
        pass
    post_resp = session.post(
        "https://auth.openai.com/api/accounts/workspace/select",
        headers=post_headers,
        data=json.dumps({"workspace_id": ws_id}),
        allow_redirects=False,
    )
    next_u = post_resp.headers.get("location") or post_resp.headers.get("Location")
    if not next_u:
        try:
            p_data = post_resp.json()
            next_u = (p_data.get("continue_url") or p_data.get("redirect_url")
                      or p_data.get("url") or p_data.get("location") or p_data.get("next"))
        except Exception:  # noqa: BLE001
            next_u = None
    if not next_u:
        raise RuntimeError("Workspace 选择没通过（workspace_id=%s…）：%s，响应 %s" % (
            ws_id[:8], response_summary(post_resp),
            str(getattr(post_resp, "text", "") or "").strip()[:160]))
    if next_u.startswith("/"):
        next_u = "https://auth.openai.com" + next_u
    logger.info("[2FA] Workspace 选择成功，继续跟随回调: %s", next_u[:120])
    callback = session.get(next_u, headers=session.get_auth_navigate_headers(referer=final_url), allow_redirects=True)
    logger.info("[2FA] Workspace 回调最终落点: %s", str(getattr(callback, "url", "") or "")[:140])


def _exchange_new_token(session: BrowserSession, continue_url: str, workspace_id: str = "") -> str:
    """
    步骤5: 跟随 continue_url 完成回调，再次拉 /api/auth/session 拿到新 accessToken
    （此时 token 内嵌的 pwd_auth_time 是新鲜的，2FA enroll 才会接受）。
    若重认证返回的是 Workspace 选择页（已开通 Team 的账号会这样），先选中工作区再回调；
    workspace_id 传账号库里的 paid_workspace_account_id。
    """
    headers = session.get_auth_navigate_headers(referer="https://auth.openai.com/email-verification")
    logger.info("[2FA] 跟随 continue_url (%s)，刷新 session-token cookie...", continue_url[:100])
    callback = session.get(continue_url, headers=headers, allow_redirects=True)
    callback.raise_for_status()
    final_url = str(getattr(callback, "url", "") or "")
    logger.info("[2FA] continue_url 最终落点: %s", final_url[:140])

    # 个人号直接落到 chatgpt.com；还停在 auth.openai.com 就是 Team 号的 /workspace 选择页
    if "chatgpt.com" not in final_url and "auth.openai.com" in final_url:
        _select_workspace_or_raise(session, final_url, workspace_id)

    # 拿新的 accessToken
    last_err = None
    for _attempt in range(3):
        try:
            new_session = fetch_session(session)
            new_token = new_session["accessToken"]
            session._latest_authenticated_session = new_session
            pending = getattr(session, "_pending_totp_enrollment", None)
            _checkpoint_totp(session, pending=pending if isinstance(pending, dict) else None)
            logger.info("[2FA] 已获取重认证后的新 accessToken")
            return new_token
        except Exception as exc:
            last_err = exc
            time.sleep(1.5)
    raise last_err


def _enroll_totp(session: BrowserSession, access_token: str) -> tuple[str, str]:
    """
    步骤6: 注册 TOTP，返回 (secret, session_id)
    """
    url = "https://chatgpt.com/backend-api/accounts/mfa/enroll"
    headers = session.get_chatgpt_headers(referer="https://chatgpt.com/")
    headers["authorization"] = f"Bearer {access_token}"
    headers["oai-device-id"] = session.device_id
    headers["oai-language"] = session.navigator_language()

    body = json.dumps({"factor_type": "totp"})

    logger.info("[2FA] 注册 TOTP...")
    resp = session.post(url, headers=headers, data=body)
    if resp.status_code != 200:
        logger.error(f"[2FA] enroll 失败 {resp.status_code}: {resp.text}")
        resp.raise_for_status()
    from core.openai_auth import parse_auth_step_response
    data = parse_auth_step_response(resp, "mfa/enroll")
    secret = data.get("secret")
    session_id = data.get("session_id")
    if not isinstance(secret, str) or not secret or not isinstance(session_id, str) or not session_id:
        raise RuntimeError(f"enroll 响应字段缺失: {data}")
    factor = data.get("factor")
    session._totp_enrollment_factor_id = factor.get("id", "") if isinstance(factor, dict) else ""
    session._pending_totp_enrollment = {
        "secret": secret, "session_id": session_id,
        "factor_id": session._totp_enrollment_factor_id,
    }
    # secret 仅在 enroll 返回一次；必须先落库再发激活请求。
    _checkpoint_totp(session, pending=session._pending_totp_enrollment)
    logger.info(f"[2FA] TOTP secret 已获取: {secret[:4]}...{secret[-4:]}")
    return secret, session_id


def _activate_totp(
    session: BrowserSession,
    access_token: str,
    secret: str,
    session_id: str,
) -> bool:
    """
    步骤7: 用 secret 生成 6 位 TOTP 码，激活 2FA。
    """
    url = "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"
    headers = session.get_chatgpt_headers(referer="https://chatgpt.com/")
    headers["authorization"] = f"Bearer {access_token}"
    headers["oai-device-id"] = session.device_id
    headers["oai-language"] = session.navigator_language()

    totp_code = pyotp.TOTP(secret).now()
    body = json.dumps({
        "code": totp_code,
        "factor_type": "totp",
        "session_id": session_id,
    })

    logger.info("[2FA] 激活 TOTP enrollment（验证码已隐藏）")
    resp = session.post(url, headers=headers, data=body)
    if resp.status_code != 200:
        logger.error(f"[2FA] activate 失败 {resp.status_code}: {resp.text}")
        resp.raise_for_status()
    from core.openai_auth import parse_auth_step_response
    data = parse_auth_step_response(resp, "mfa/activate_enrollment")
    if not data.get("success"):
        raise RuntimeError(f"激活返回 success=false: {data}")
    session._pending_totp_enrollment = None
    session._registration_totp_secret = secret
    _checkpoint_totp(session, secret=secret)
    # 与目标成功链一致：激活确认并保存后补一次只读复核，失败不丢失 secret。
    from core.registration_service import StopRequested
    try:
        info = _read_totp_info(session, access_token)
        if not info.get("mfa_enabled"):
            logger.warning("[2FA] 激活接口已确认成功，但 mfa_info 尚未显示启用")
    except StopRequested:
        raise
    except Exception:
        logger.warning("[2FA] 激活已确认并保存，mfa_info 可选复核失败")
    return True


def _read_totp_info(session: BrowserSession, access_token: str) -> dict:
    from core.openai_auth import parse_auth_step_response
    headers = session.get_chatgpt_headers(referer="https://chatgpt.com/")
    headers["authorization"] = f"Bearer {access_token}"
    response = session.get("https://chatgpt.com/backend-api/accounts/mfa_info", headers=headers)
    return parse_auth_step_response(response, "mfa_info")


def _totp_factor(info: dict) -> dict:
    factors = info.get("factors")
    factor = factors.get("totp") if isinstance(factors, dict) else None
    return factor if isinstance(factor, dict) else {}


def _try_inline_totp(session: BrowserSession, access_token: str) -> str | None:
    """复用刚完成认证的注册会话；只有 enroll 前的认证不足可回落重认证。"""
    from core.registration_service import StopRequested
    from core.openai_auth import _check_stop_requested
    _check_stop_requested()
    pending = getattr(session, "_pending_totp_enrollment", None)
    pending = pending if isinstance(pending, dict) and pending else None
    if pending and any(not isinstance(pending.get(key), str) or not pending[key] for key in ("secret", "session_id")):
        raise RuntimeError("待恢复的 TOTP enrollment 信息无效，停止自动重绑")
    try:
        info = _read_totp_info(session, access_token)
        factors = info.get("factors")
        if info.get("mfa_enabled") and isinstance(factors, dict) and factors.get("totp"):
            if (pending and pending.get("factor_id") and pending.get("secret")
                    and _totp_factor(info).get("id") == pending["factor_id"]):
                secret = pending["secret"]
                session._pending_totp_enrollment = None
                session._registration_totp_secret = secret
                _checkpoint_totp(session, secret=secret)
                return secret
            # 已开启时 secret 不可再次读取，更不能新 enroll 覆盖未知 secret。
            raise RuntimeError("账号已启用 TOTP，未取得已保存 secret，不重复 enroll")
        if pending:
            secret, enrollment_id = pending.get("secret"), pending.get("session_id")
            if not isinstance(secret, str) or not secret or not isinstance(enrollment_id, str) or not enrollment_id:
                raise RuntimeError("待恢复的 TOTP enrollment 信息无效，停止自动重绑")
            session._totp_enrollment_factor_id = pending.get("factor_id") or ""
        else:
            secret, enrollment_id = _enroll_totp(session, access_token)
    except StopRequested:
        raise
    except Exception as exc:
        response = getattr(exc, "response", None)
        if getattr(response, "status_code", None) == 401:
            logger.info("[2FA] 注册 session 认证不足，回落邮箱重认证")
            return None
        raise
    # enroll 后无论激活结果如何都不能重新 enroll：新 secret 只返回一次。
    _check_stop_requested()
    try:
        _activate_totp(session, access_token, secret, enrollment_id)
    except StopRequested:
        raise
    except Exception:
        # 激活响应丢失时，只能用本次 factor_id 精确确认，不能凭已有 MFA 判成功。
        factor_id = getattr(session, "_totp_enrollment_factor_id", "")
        if not isinstance(factor_id, str) or not factor_id:
            raise
        try:
            info = _read_totp_info(session, access_token)
        except StopRequested:
            raise
        except Exception:
            raise RuntimeError("TOTP 激活未确认，停止自动重绑") from None
        if not (info.get("mfa_enabled") and _totp_factor(info).get("id") == factor_id):
            raise RuntimeError("TOTP 激活未确认，服务端 factor_id 不匹配") from None
        logger.info("[2FA] 激活响应异常，已按本次 factor_id 确认启用")
    logger.info("[2FA] 已使用注册 session 完成 TOTP，无需再次收取邮箱 OTP")
    session._pending_totp_enrollment = None
    session._registration_totp_secret = secret
    _checkpoint_totp(session, secret=secret)
    return secret


def setup_2fa(
    session: BrowserSession,
    email: str,
    otp_code: str | None = None,
    access_token: str | None = None,
    on_challenge=None,
    token_out: dict | None = None,
    workspace_id: str = "",
    *,
    prefer_inline: bool = False,
) -> str:
    """
    完整的 2FA 设置流程。
    默认通过邮箱 OTP 重认证；注册后可用 prefer_inline 优先复用新鲜 session。
    重认证时会触发再发一份邮箱验证码：
        - USE_EMAIL_SERVICE=True 时自动从 Outlook 账号池拉取
        - 否则需要用户手动输入

    Args:
        session: 已完成注册的会话
        email: 账号邮箱（用作 login_hint）
        otp_code: 邮箱验证码（None 则按上述策略获取）
        access_token: 已有 accessToken
        on_challenge: 可选，撞到 Cloudflare 质询时换出口用的回调
        prefer_inline: 注册后优先直接 enroll，仅认证不足且尚未 enroll 时回落
        token_out: 可选的回传容器。重认证会作废调用方手里的旧 accessToken，
            本流程换到的新 token 会写进 token_out["access_token"]，调用方
            必须用它覆盖存档，否则存下来的就是一个已经失效的 token。
        workspace_id: 已开通 Team 的账号重认证后会停在 workspace 选择页，
            传账号库里的 paid_workspace_account_id；个人号不需要。

    Returns:
        TOTP secret（Base32 字符串），可直接用于 pyotp.TOTP() 生成 6 位动态码
    """
    # 用模块属性读，支持 WebUI 热加载
    from config import email as _email_cfg
    from core.chatgpt_bootstrap import authenticated_bootstrap
    from core.registration_service import StopRequested, _THREAD_CTX

    logger.info("=" * 60)
    logger.info("开始设置 2FA")
    logger.info("=" * 60)

    if prefer_inline and access_token:
        secret = _try_inline_totp(session, access_token)
        if secret:
            return secret
        # 快路径已经确认认证不足，不再用该 token 批量预热非关键接口。
        access_token = None

    if access_token:
        try:
            from core.chatgpt_plan import token_claims as _tc
            session._default_workspace_id = (_tc(access_token) or {}).get("account_id")
        except Exception:
            pass
        try:
            logger.info("[2FA] 使用现有 accessToken 预热登录态...")
            authenticated_bootstrap(session, access_token, strict=False)
            human_delay("navigate")
            logger.info("[2FA] accessToken 可选预热流程结束（不代表网页登录态已建立）")
        except StopRequested:
            raise
        except Exception as exc:
            logger.warning("[2FA] accessToken 预热失败，继续按重认证流程执行：%s: %s", type(exc).__name__, str(exc)[:180])
        finally:
            # authenticated_bootstrap(strict=False) 是可选预热。其非关键接口返回
            # 403 时会开启会话级熔断，若不清理，下一步 CSRF 请求甚至不会发出。
            _clear_twofa_session_circuit(session, source="可选预热")

    # 阶段一：重认证
    logger.info("[2FA] 阶段1：发起重认证")
    reauth_otp_after_ts = time.time()
    # 质询换出口后，后续所有步骤必须跟着用新会话，否则 Cookie/指纹对不上。
    swapped: list[BrowserSession] = []

    def _swap(attempt: int):
        if on_challenge is None:
            return None
        replacement = on_challenge(attempt)
        if replacement is not None:
            swapped.append(replacement)
        return replacement

    auth_url = _trigger_reauth_with_retry(
        session, email, on_challenge=_swap if on_challenge else None)
    if swapped:
        session = swapped[-1]
    logger.info("[2FA] 重认证 authorize URL 已获取")
    human_delay("api")
    _follow_reauth_with_retry(session, auth_url)
    logger.info("[2FA] 已跟随重认证 authorize URL")
    # 浏览器登录页在落到 email-verification 后还会显式 GET
    # /api/accounts/email-otp/send；仅跟随 authorize URL 有时只打开页面而不真正
    # 投递邮件，尤其是复用 accessToken 的 reauth 场景。与查活/网页登录保持一致，
    # 显式触发一次发送。
    from core.openai_auth import send_email_otp
    send_email_otp(session)
    logger.info("[2FA] 已显式触发邮箱重认证 OTP 发送")
    human_delay("navigate")

    if otp_code is None:
        if _email_cfg.USE_EMAIL_SERVICE or getattr(_THREAD_CTX, "job_id", None) is not None:
            from core.email_provider import wait_for_otp
            logger.info("[2FA] 自动等待邮箱重认证 OTP...")
            try:
                otp_code = wait_for_otp(email, after_ts=reauth_otp_after_ts)
            except TimeoutError as first_wait_exc:
                # 重认证页本身没有可靠的 resend API；重新发起一次 authorize
                # 流程会让 auth.openai.com 再发送一封新的 OTP。只自动重发一次，
                # 避免邮箱服务异常时无限重复触发验证码。
                logger.warning(
                    "[2FA] 首次等待重认证 OTP 超时，尝试重新发送验证码：%s: %s",
                    type(first_wait_exc).__name__, str(first_wait_exc)[:180],
                )
                reauth_otp_after_ts = time.time()
                resend_auth_url = _trigger_reauth_with_retry(
                    session, email, on_challenge=_swap if on_challenge else None)
                if swapped:
                    session = swapped[-1]
                human_delay("api")
                _follow_reauth_with_retry(session, resend_auth_url)
                send_email_otp(session)
                logger.info("[2FA] 已重新触发重认证 OTP，开始第二轮等待")
                # Remail 的 receivedAt 可能比本地发送时间早几十秒（网关缓存/时钟
                # 偏差），重发后的第二轮放宽时间下界，避免已到邮箱却被 after_ts
                # 过滤掉；若拿到旧码，后面的 401 重试逻辑仍会校验。
                broad_after_ts = max(0.0, reauth_otp_after_ts - 120.0)
                logger.info("[2FA] 第二轮取码启用时间偏差容错：after_ts=%.0f", broad_after_ts)
                otp_code = wait_for_otp(email, after_ts=broad_after_ts)
            logger.info("[2FA] 已收到邮箱重认证 OTP")
        else:
            logger.info("")
            logger.info("[2FA] 请检查邮箱，输入新收到的 6 位验证码")
            otp_code = input(">>> 2FA 验证码: ").strip()
            logger.info("[2FA] 已手动输入邮箱重认证 OTP")

    human_delay("otp_input")
    logger.info("[2FA] 正在提交邮箱重认证 OTP...")
    try:
        continue_url = _validate_twofa_otp_with_retry(session, otp_code)
    except Exception as first_exc:
        # 部分取码接口会短暂返回缓存中的上一封邮件。若服务端拒绝验证码，
        # 重新轮询一次并提交最新候选，避免第一次旧码直接终止整个 2FA 流程。
        status_code = getattr(getattr(first_exc, "response", None), "status_code", None)
        if status_code != 401 or not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
            raise
        logger.warning("[2FA] 首次 OTP 被拒绝，重新获取最新验证码后再试一次")
        from core.email_provider import wait_for_otp
        retry_settle = max(8, int(getattr(_email_cfg, "OTP_SETTLE_SECONDS", 5) or 5))
        fresh_otp = wait_for_otp(
            email,
            after_ts=reauth_otp_after_ts,
            settle_seconds=retry_settle,
        )
        if fresh_otp == otp_code:
            logger.warning("[2FA] 重试仍获取到相同验证码，继续提交以保留原始错误信息")
        else:
            logger.info("[2FA] 已获取新验证码，替换首次候选")
        otp_code = fresh_otp
        continue_url = _validate_twofa_otp_with_retry(session, otp_code)
    logger.info("[2FA] 邮箱重认证 OTP 验证通过")
    human_delay("api")
    logger.info("[2FA] 正在交换新 token...")
    new_token = _exchange_new_token(session, continue_url, workspace_id=workspace_id)
    logger.info("[2FA] 已拿到新 token")
    # 重认证已经作废了调用方手里的旧 token，必须尽早回传：即便后面 enroll
    # 或 activate 失败，存档里的旧 token 也已经不能用了，调用方需要拿新的
    # 覆盖，否则账号看着注册成功、token 却是废的。
    if token_out is not None:
        token_out["access_token"] = new_token
    human_delay("api")

    # 阶段二：enroll + activate
    logger.info("[2FA] 阶段2：开始 enroll TOTP")
    pending = getattr(session, "_pending_totp_enrollment", None)
    if isinstance(pending, dict) and pending:
        secret = _try_inline_totp(session, new_token)
        if not secret:
            raise RuntimeError("重认证后仍无法恢复待确认的 TOTP enrollment")
        return secret
    secret, session_id = _enroll_totp(session, new_token)
    logger.info("[2FA] enroll 成功，session_id=%s", session_id)
    human_delay("form")
    logger.info("[2FA] 正在激活 TOTP enrollment")
    _activate_totp(session, new_token, secret, session_id)
    logger.info("[2FA] TOTP 激活完成")

    logger.info("=" * 60)
    logger.info(f"✅ 2FA 设置完成! Secret: {secret[:4]}...{secret[-4:]}")
    logger.info("=" * 60)
    return secret


def _maybe_probe_single_seat(account_id: int, email: str,
                             access_token: str, proxy_used: str = "") -> None:
    """注册落库后探测这个账号的 Team 单席位及结账折扣（首月免费 / 具体折扣比例）。

    为什么放在这里：探测只用 access_token 直连 API，和 2FA 没有任何关系。
    但以前它只挂在 2FA 成功之后（core/twofa_service.py 里那一处），于是
    2FA 一关或一失败，席位与折扣信息就永远拿不到——2026-11-17 关掉自动 2FA 做
    对照实验时就撞上了：#103 #104 注册正常、账号活着，却查不出席位。

    这里按"是否已有成功结果"去重：2FA 成功后那条路径仍然保留（它拿的是刚
    刷新的新 token，更准），已经成功探过的账号不会重复探；若上次探测报错，
    允许由本路径补探一次。

    只创建 checkout session 读限制与结账价格/折扣，不改席位、不支付、不传优惠码，
    既不扣款也不消耗优惠码。

    任何异常都吞掉：注册已经成功了，不能因为一个附加探测把结果搞成失败。
    """
    try:
        from config import register as reg_cfg
        if not bool(getattr(reg_cfg, "PROBE_SINGLE_SEAT_AFTER_REGISTER", True)):
            logger.info(f"[单席位/折扣] 注册后自动探测已关闭: id={account_id}, email={email}")
            return
        delay = float(getattr(reg_cfg, "PROBE_SINGLE_SEAT_DELAY", 180.0) or 0.0)
    except Exception:  # noqa: BLE001 - 读不到配置按开启处理
        delay = 180.0

    if not str(access_token or "").strip():
        logger.info(f"[单席位/折扣] 无 access_token，跳过探测: id={account_id}, email={email}")
        return

    def _run() -> None:
        try:
            # 刚注册完立刻探会被判 unusual activity（#105 实测），先等一会儿
            if delay > 0:
                time.sleep(delay)
            from core import db as _db
            acc = _db.get_account(int(account_id))
            if not acc:
                return
            # 2FA 那条路径可能已经成功探过（且无报错），别重复消耗一次请求；
            # 若上次探测失败（single_seat_error 非空），则允许补探一次。
            if acc.get("single_seat_checked_at") and not acc.get("single_seat_error"):
                return
            from core.single_seat import format_probe_summary, probe_single_seat
            res = probe_single_seat(acc)
            if (
                not res.get("ok")
                and delay > 0
                and "access_token" not in str(res.get("error") or "")
            ):
                retry_wait = min(60.0, delay)
                logger.info(
                    "[单席位/折扣] %s 首次探测失败（%s），%ds 后重试一次",
                    email, res.get("error"), int(retry_wait),
                )
                time.sleep(retry_wait)
                acc_retry = _db.get_account(int(account_id)) or acc
                if acc_retry.get("single_seat_checked_at") and not acc_retry.get("single_seat_error"):
                    return
                res = probe_single_seat(acc_retry)
            _db.update_account_single_seat(int(account_id), res)
            logger.info("[单席位/折扣] %s：%s", email, format_probe_summary(res))
        except Exception:  # noqa: BLE001 - 注册已成功，探测失败不能影响它
            logger.exception("[单席位/折扣] 注册后探测异常：account_id=%s", account_id)

    # 放后台线程：要等几分钟再探，更不能占着注册工作线程
    try:
        import threading
        threading.Thread(target=_run, name=f"seat-probe-{account_id}",
                         daemon=True).start()
        logger.info(f"[单席位/折扣] 注册后席位与折扣探测已入队（{int(delay)}s 后执行）: "
                    f"id={account_id}, email={email}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[单席位/折扣] 注册后探测启动失败（不影响注册结果）: "
            f"{email}, {type(exc).__name__}: {str(exc)[:180]}")


def recover_pending_register_seat_probes(max_age_hours: float = 24.0) -> int:
    """服务启动时补跑因重启丢失的注册后席位与折扣探测。

    注册后的探测线程在后台 sleep(PROBE_SINGLE_SEAT_DELAY) 期间若遇到服务重启会丢失。
    这里只捞最近 max_age_hours 小时内注册、未归档、未订阅、有有效 AT、尚未探测
    且没有排队跑 2FA 的账号，在后台单线程错峰补探，避免遗漏折扣检测。
    """
    try:
        from config import register as reg_cfg
        if not bool(getattr(reg_cfg, "PROBE_SINGLE_SEAT_AFTER_REGISTER", True)):
            return 0
    except Exception:  # noqa: BLE001
        pass

    try:
        from datetime import datetime, timedelta
        from core import db as _db
        from core.chatgpt_plan import normalize_token, token_claims

        cutoff = datetime.now() - timedelta(hours=max(1.0, float(max_age_hours)))
        candidates: list[dict] = []
        for acc in _db.list_accounts():
            if acc.get("archived"):
                continue
            plan = str(acc.get("current_plan_type") or acc.get("plan_type") or "").strip().lower()
            if acc.get("paid_at") or acc.get("subscription_no") or (plan and plan not in ("free", "unknown", "")):
                continue
            if acc.get("single_seat_checked_at"):
                continue
            if str(acc.get("totp_setup_status") or "").strip().lower() in ("queued", "running"):
                continue
            created_raw = str(acc.get("created_at") or "").strip()
            if not created_raw:
                continue
            try:
                created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                if created_dt.tzinfo is not None:
                    created_dt = created_dt.replace(tzinfo=None)
                if created_dt < cutoff:
                    continue
            except Exception:  # noqa: BLE001
                continue
            tok = normalize_token(str(acc.get("access_token") or ""))
            if not tok or token_claims(tok).get("token_expired") is True:
                continue
            candidates.append(acc)
        if not candidates:
            return 0

        def _worker(items: list[dict]) -> None:
            from core.single_seat import format_probe_summary, probe_single_seat

            for idx, item in enumerate(items):
                aid = int(item["id"])
                em = str(item.get("email") or aid)
                try:
                    if idx > 0:
                        time.sleep(5.0)
                    latest = _db.get_account(aid)
                    if not latest or latest.get("single_seat_checked_at"):
                        continue
                    res = probe_single_seat(latest)
                    _db.update_account_single_seat(aid, res)
                    logger.info("[单席位/折扣] 启动补探 %s：%s", em, format_probe_summary(res))
                except Exception:  # noqa: BLE001
                    logger.exception("[单席位/折扣] 启动补探异常：account_id=%s", aid)

        import threading
        threading.Thread(
            target=_worker,
            args=(candidates,),
            name="seat-probe-recovery",
            daemon=True,
        ).start()
        logger.info("[单席位/折扣] 启动恢复：已排入 %d 个近期注册未探折扣的账号", len(candidates))
        return len(candidates)
    except Exception:  # noqa: BLE001
        logger.exception("[单席位/折扣] 启动恢复查询失败")
        return 0


def save_account_data(
    email: str,
    access_token: str,
    totp_secret: str | None = None,
    extra: dict | None = None,
    output_path: Path | None = None,  # 兼容老接口，已废弃
    email_source: str | None = None,
    proxy_used: str | None = None,
    proxy_region: str | None = None,
    batch_dir: Path | None = None,
    auto_plan_check: bool | None = None,
    auto_twofa: bool | None = None,
) -> int:
    """
    将账号信息保存到 SQLite；output_path 仅为兼容旧调用方保留。
    返回新插入/更新的 row id。
    """
    from core.db import insert_account
    extra = dict(extra or {})
    # 所有注册驱动共享邮箱恢复材料；按供应商决定是否需要专属凭证。
    from core.email_provider import get_email_context_metadata
    metadata = get_email_context_metadata(email, email_source)
    if metadata:
        existing_service = extra.get("email_service")
        # 来源改变时不把旧供应商的 token 混入新的上下文。
        same_source = isinstance(existing_service, dict) and existing_service.get("source") == metadata.get("source")
        extra["email_service"] = {**(existing_service if same_source else {}), **metadata}
    user = extra.get("user") or {}
    account = extra.get("account") or {}
    # 从 extra.codex 抽出顶层 codex 状态/错误，方便 WebUI 直接读账号字段
    codex = extra.get("codex") or {}
    codex_status = codex.get("status")  # success / failed / skipped
    codex_error = None
    if codex_status == "failed":
        codex_error = codex.get("message")

    row_id = insert_account(
        email=email,
        access_token=access_token,
        totp_secret=totp_secret,
        user_id=user.get("id"),
        user_name=user.get("name"),
        plan_type=account.get("planType"),
        expires_at=extra.get("expires"),
        proxy_used=proxy_used,
        proxy_region=proxy_region,
        email_source=email_source,
        extra=extra,
        codex_status=codex_status,
        codex_error=codex_error,
    )
    batch_folder = _append_batch_archive(
        row_id=row_id,
        email=email,
        access_token=access_token,
        totp_secret=totp_secret,
        email_source=email_source,
        proxy_used=proxy_used,
        extra=extra,
        batch_dir=batch_dir,
    )
    logger.info("[Save] 账号及凭证已保存到 SQLite, id=%s, email=%s", row_id, email)

    if auto_twofa is None:
        try:
            from config import twofa as _twofa_cfg
            auto_twofa = bool(getattr(_twofa_cfg, "ENABLE_2FA", False))
        except Exception:
            auto_twofa = False
    if extra.get("pending_totp_enrollment"):
        auto_twofa = False  # 未确认的 enrollment 必须先复核，不能后台重新绑定。
    if auto_twofa and not str(totp_secret or "").strip():
        try:
            from core.twofa_service import enqueue_account_totp_setup

            queued = enqueue_account_totp_setup(
                account_id=row_id,
                email=email,
                access_token=access_token,
                trigger="registration_auto",
                proxy=proxy_used,
            )
            if queued.get("accepted"):
                logger.info(f"[2FA] 注册后自动开启 2FA 已入队: id={row_id}, email={email}")
            elif queued.get("busy"):
                logger.info(f"[2FA] 账号已有 2FA 任务，注册流程不重复入队: id={row_id}, email={email}")
            else:
                logger.warning(f"[2FA] 注册后自动开启 2FA 入队失败（不影响注册结果）: {email}, {queued.get('error')}")
        except Exception as exc:
            logger.warning(
                f"[2FA] 注册后自动开启 2FA 入队异常（不影响注册结果）: "
                f"{email}, {type(exc).__name__}: {str(exc)[:180]}"
            )

    _maybe_probe_single_seat(row_id, email, access_token, proxy_used)

    if auto_plan_check is None:
        try:
            from config import register as _register_cfg

            auto_plan_check = bool(getattr(_register_cfg, "AUTO_PLAN_CHECK_AFTER_REGISTER", False))
        except Exception:
            auto_plan_check = False
    if not auto_plan_check:
        logger.info(f"[Plan] 注册后自动套餐查询已跳过: id={row_id}, email={email}")
        return row_id
    # session 中的 account.planType 不能说明 Plus 试用资格。账号落库后只负责
    # 入队，由专用线程池异步查询并回写，避免占用注册工作线程。
    try:
        from core.plan_check_service import enqueue_account_plan_check

        queued = enqueue_account_plan_check(
            account_id=row_id,
            email=email,
            access_token=access_token,
            trigger="registration_auto",
        )
        if queued.get("accepted"):
            logger.info(f"[Plan] 注册后自动查询已入队: id={row_id}, email={email}")
        elif queued.get("busy"):
            logger.info(f"[Plan] 账号已有套餐查询，注册流程不重复入队: id={row_id}, email={email}")
        else:
            logger.warning(f"[Plan] 注册后自动查询入队失败（不影响注册结果）: {email}, {queued.get('error')}")
    except Exception as exc:
        logger.warning(
            f"[Plan] 注册后自动查询入队异常（不影响注册结果）: "
            f"{email}, {type(exc).__name__}: {str(exc)[:180]}"
        )
    return row_id
