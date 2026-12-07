# -*- coding: utf-8 -*-
"""一键换绑支付卡后台队列。

流程（2026-11-19 实测定型）：
  协议登录取 cookie → CloakBrowser 注入 → admin.openai.com 工作区账单页
  （SSO 状态机穿越）→ 「添加支付方式」Stripe Elements 填卡（复用
  elements_checkout）→ 提交（hCaptcha 阻拦时 2Captcha 自动打码）→
  新卡设默认 → 删旧卡 → 回读校验 → force 覆盖 pay_card_label。

默认换绑目标 = AUTO_SUBSCRIBE_CARD_BLACKLIST 黑名单里的 VCC 牺牲卡
（用户点名拉黑的卡，如 5931/8361）；也可指定卡 ID（VCC id 或 local:N）。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from config import card_rebind as _cfg
from core import db
from core.proxy_utils import mask_proxy_url

logger = logging.getLogger(__name__)


def _int_setting(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(getattr(_cfg, name, default) or default)
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


_MAX_WORKERS = 4
_WORKERS = _int_setting("CARD_REBIND_WORKERS", 3, 1, _MAX_WORKERS)
_QUEUE_LIMIT = _int_setting("CARD_REBIND_QUEUE_LIMIT", 50, _WORKERS, 5000)
_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="card-rebind")
_RUNNING: set[int] = set()
_ACTIVE_PROXIES: set[str] = set()
_PENDING: list[dict] = []
_OUTSTANDING = 0
_LOCK = threading.Condition()
# 仅保护 CloakBrowser 启动瞬间，避免首次 patch_browser/ensure_binary 并发竞争
_CLOAK_LAUNCH_LOCK = threading.Lock()
_LOG_DIR = Path(__file__).resolve().parent.parent / "注册日志"


def _dispatch_locked() -> None:
    """在持有 _LOCK 时拉起可运行的待处理任务：不同代理并行，同一代理串行。"""
    while len(_RUNNING) < _WORKERS and _PENDING:
        pick_idx = -1
        for i, job in enumerate(_PENDING):
            pkey = job["proxy_key"]
            if not pkey or pkey not in _ACTIVE_PROXIES:
                pick_idx = i
                break
        if pick_idx < 0:
            break
        job = _PENDING.pop(pick_idx)
        acc_id = int(job["account_id"])
        pkey = job["proxy_key"]
        _RUNNING.add(acc_id)
        if pkey:
            _ACTIVE_PROXIES.add(pkey)
        try:
            _EXECUTOR.submit(_run_card_rebind_job, job)
        except Exception as exc:  # noqa: BLE001
            _RUNNING.discard(acc_id)
            if pkey:
                _ACTIVE_PROXIES.discard(pkey)
            global _OUTSTANDING
            _OUTSTANDING = max(0, _OUTSTANDING - 1)
            err = f"{type(exc).__name__}: {exc}"
            try:
                db.update_account_card_rebind(
                    acc_id, {"ok": False, "status": "failed", "error": err})
            except Exception:  # noqa: BLE001
                pass
            if not job["future"].done():
                job["future"].set_result({"ok": False, "status": "failed", "error": err})


def apply_settings() -> dict:
    global _WORKERS, _QUEUE_LIMIT
    workers = _int_setting("CARD_REBIND_WORKERS", 3, 1, _MAX_WORKERS)
    queue_limit = _int_setting("CARD_REBIND_QUEUE_LIMIT", 50, workers, 5000)
    with _LOCK:
        _WORKERS = workers
        _QUEUE_LIMIT = queue_limit
        _dispatch_locked()
        _LOCK.notify_all()
        return {
            "workers": _WORKERS,
            "queue_limit": _QUEUE_LIMIT,
            "running": len(_RUNNING),
            "pending": len(_PENDING),
            "outstanding": _OUTSTANDING,
            "active_proxies": sorted(_ACTIVE_PROXIES),
        }


def _release_outstanding() -> None:
    global _OUTSTANDING
    with _LOCK:
        _OUTSTANDING = max(0, _OUTSTANDING - 1)
        _LOCK.notify_all()


def log_path(email: str) -> Path:
    safe = str(email or "").replace("/", "_").replace("\\", "_").replace(":", "_")
    return _LOG_DIR / f"rebind-{safe}.log"


def is_running(acc_id: int) -> bool:
    with _LOCK:
        return int(acc_id) in _RUNNING


def _append_log(email: str, line: str, *, clear: bool = False) -> None:
    p = log_path(email)
    p.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%H:%M:%S")
    mode = "w" if clear else "a"
    with p.open(mode, encoding="utf-8") as f:
        f.write(f"{stamp} [INFO] {line}\n")


def _normalize_proxy(proxy: str | None) -> str | None:
    text = str(proxy or "").strip()
    if not text:
        return None
    low = text.lower()
    if low.startswith(("http://", "https://", "socks5://", "socks5h://", "socks4://", "socks4a://")):
        return text
    return None


def _parse_proxy_replacements() -> dict[str, str]:
    raw = str(getattr(_cfg, "CARD_REBIND_PROXY_REPLACEMENTS", "") or "").strip()
    if not raw:
        return {}
    out: dict[str, str] = {}
    for item in raw.replace("，", ",").split(","):
        part = item.strip()
        if not part or "=" not in part:
            continue
        src, dst = part.split("=", 1)
        src, dst = src.strip(), dst.strip()
        if src and dst:
            out[src.lower()] = dst
    return out


def _apply_proxy_replacement(url: str | None) -> str | None:
    """按代理池名称替换失效代理（CARD_REBIND_PROXY_REPLACEMENTS），并自动刷新同主机最新端口。"""
    if not url:
        return url
    try:
        from config.proxy import normalize_proxy_url, split_proxy_pool_line
        from webui import proxy_pool as pp
    except Exception:  # noqa: BLE001
        return url

    replacements = _parse_proxy_replacements()
    try:
        saved_host = (urlsplit(url).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        saved_host = ""

    # 1) 优先按完整 URL 反查代理名，查不到时按同 host 匹配（兼容端口更新）
    name = ""
    try:
        name = pp.name_of_proxy(url) or ""
    except Exception:  # noqa: BLE001
        name = ""

    host_enabled_url = ""
    host_name = ""
    try:
        for raw_line in pp._current_lines():
            item_url, item_name, enabled = split_proxy_pool_line(raw_line)
            if not item_url:
                continue
            norm_item = normalize_proxy_url(item_url)
            item_host = (urlsplit(norm_item).hostname or "").strip().lower()
            if saved_host and item_host == saved_host:
                if not host_name and item_name:
                    host_name = item_name.strip()
                if enabled and not host_enabled_url:
                    host_enabled_url = norm_item
    except Exception:  # noqa: BLE001
        pass

    effective_name = name or host_name
    if effective_name and replacements:
        target_name = replacements.get(effective_name.lower())
        if target_name:
            try:
                resolved = pp.resolve_by_name(target_name)
                if resolved:
                    return _normalize_proxy(resolved) or url
            except Exception:  # noqa: BLE001
                pass

    # 2) 无显式替换规则时，若同主机在代理池里已有启用的新端口则自动升级
    if host_enabled_url and host_enabled_url != url:
        return _normalize_proxy(host_enabled_url) or url
    return url


def _target_proxy(proxy: str | None) -> str | None:
    mode = str(getattr(_cfg, "CARD_REBIND_PROXY_MODE", "saved") or "saved").strip().lower()
    if mode not in {"saved", "pool"}:
        raise ValueError(f"CARD_REBIND_PROXY_MODE={mode!r} 无效，可选 saved / pool")
    if mode == "pool":
        return None
    norm = _normalize_proxy(proxy)
    return _apply_proxy_replacement(norm) if norm else None


def _proxy_concurrency_key(proxy: str | None) -> str:
    """提取代理互斥键（host:port）：同代理串行、不同代理并行。"""
    try:
        target = _target_proxy(proxy)
    except Exception:  # noqa: BLE001 - 非法模式交由执行期抛出
        return ""
    if not target:
        return ""
    parsed = urlsplit(target)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return target.lower()
    return f"{host}:{parsed.port}" if parsed.port else host


def _normalize_last4_set(values) -> set[str]:
    if not values:
        return set()
    parts = values.replace("，", ",").split(",") if isinstance(values, str) else list(values)
    out: set[str] = set()
    for p in parts:
        digits = "".join(ch for ch in str(p or "") if ch.isdigit())
        if len(digits) >= 4:
            out.add(digits[-4:])
    return out


def _blacklist_last4s() -> set[str]:
    try:
        from config import auto_subscribe
        raw = str(getattr(auto_subscribe, "AUTO_SUBSCRIBE_CARD_BLACKLIST", "") or "")
    except Exception:  # noqa: BLE001
        return set()
    return {p.strip() for p in raw.split(",") if p.strip()}


def resolve_target_card(card_id: str = "") -> dict:
    """解析换绑目标卡；缺省取黑名单里第一张可用 VCC 卡。

    返回 {card_id, label, number, exp_month, exp_year(2位), cvv, last4}。
    """
    want = str(card_id or getattr(_cfg, "CARD_REBIND_CARD_ID", "") or "").strip()
    from core.custom_card_store import get_secrets, is_custom_id, local_id_of

    if want and is_custom_id(want):
        s = get_secrets(local_id_of(want))
        label = str(s.get("label") or f"VCC-{s['card_number'][-4:]}")
        return {"card_id": want, "label": label, "number": s["card_number"],
                "exp_month": s["exp_month"], "exp_year": str(s["exp_year"])[-2:],
                "cvv": s["cvv"], "last4": s["card_number"][-4:]}

    from core.vcc_client import build_client_from_config
    client = build_client_from_config()
    cards = client.list_cards() or []
    if want:
        match = next((c for c in cards if str(c.get("cardId") or "") == want), None)
        if not match:
            raise ValueError(f"VCC 里找不到卡 {want}")
        if not client._is_active(match):
            raise ValueError(f"卡 {want} 状态不可用：cardStatus={match.get('cardStatus')}")
    else:
        bl = _blacklist_last4s()
        if not bl:
            raise ValueError("未指定卡且黑名单为空：请在 AUTO_SUBSCRIBE_CARD_BLACKLIST 配置牺牲卡")
        actives = [c for c in cards if client._is_active(c)]
        match = next((c for c in actives if str(c.get("last4") or "") in bl), None)
        if not match:
            raise ValueError(f"黑名单 {sorted(bl)} 里没有可用（ACTIVE）的 VCC 卡")
    card_id = str(match.get("cardId") or "")
    last4 = str(match.get("last4") or str(match.get("cardNoMask") or "")[-4:])
    secrets = client.card_secrets(card_id)
    return {"card_id": card_id, "label": f"VCC-{last4}",
            "number": secrets["number"], "exp_month": secrets["exp_month"],
            "exp_year": str(secrets["exp_year"])[-2:], "cvv": secrets["cvc"],
            "last4": last4}


def _billing_address_for(card_number: str) -> dict:
    """账单地址：卡的关联地址 → ssr.im 按卡号取 → VCC_BILLING 默认。"""
    try:
        from core.billing_address_store import last_address_for_card
        linked = last_address_for_card(card_number)
        if linked:
            return linked
    except Exception:  # noqa: BLE001
        pass
    try:
        from core.card_address import fetch_card_address
        addr = fetch_card_address(card_number)
        if addr:
            return addr
    except Exception as exc:  # noqa: BLE001
        logger.warning("[换绑] 按卡号取地址失败：%s", str(exc)[:120])
    from config import vcc as vcc_cfg
    name = str(getattr(vcc_cfg, "VCC_BILLING_NAME", "") or "")
    if not name:
        raise ValueError("账单地址缺失：卡没有关联地址且 VCC_BILLING_NAME 未配置")
    return {
        "name": name,
        "country": str(getattr(vcc_cfg, "VCC_BILLING_COUNTRY", "") or "US"),
        "state": str(getattr(vcc_cfg, "VCC_BILLING_STATE", "") or ""),
        "city": str(getattr(vcc_cfg, "VCC_BILLING_CITY", "") or ""),
        "line1": str(getattr(vcc_cfg, "VCC_BILLING_LINE1", "") or ""),
        "line2": "",
        "postal": str(getattr(vcc_cfg, "VCC_BILLING_POSTAL", "") or ""),
    }


def _domain_aware_cookies(session) -> list[dict]:
    """从协议会话 jar 提取带域名的 cookie（__Host-/__Secure- 规则）。"""
    out = []
    jar = getattr(getattr(session, "session", None), "cookies", None)
    for c in jar.jar:
        if not c.value:
            continue
        ck = {"name": c.name, "value": c.value, "secure": bool(c.secure), "sameSite": "Lax"}
        if c.name.startswith("__Host-"):
            ck["url"] = f"https://{(c.domain or 'chatgpt.com').lstrip('.')}/"
        else:
            ck["domain"] = c.domain or ".chatgpt.com"
            ck["path"] = c.path or "/"
        out.append(ck)
    return out


def _resolve_workspace_id(acc: dict, token: str, proxy: str | None) -> str:
    """workspace_id：账号字段优先，缺失时用 AT 调 accounts/check 找团队工作区。"""
    ws = str(acc.get("paid_workspace_account_id") or "").strip()
    if ws:
        return ws
    from core.session import BrowserSession
    session = BrowserSession(proxy=_normalize_proxy(proxy), fingerprint_seed="rebind:ws")
    try:
        resp = session.get(
            "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27?timezone_offset_min=-480",
            headers={"authorization": f"Bearer {token}", "accept": "application/json"},
        )
        data = resp.json() or {}
        accounts = data.get("accounts") or {}
        best = ""
        for ws_id, entry in accounts.items():
            ent = (entry or {}).get("entitlement") or {}
            plan = str((entry or {}).get("account", {}).get("plan_type") or "")
            if ent.get("has_active_subscription") or "team" in plan.lower():
                best = ws_id
                break
        if not best:
            raise ValueError("accounts/check 里没有活跃的团队工作区")
        return best
    finally:
        try:
            from core.session import close_browser_session
            close_browser_session(session)
        except Exception:  # noqa: BLE001
            pass


def _make_captcha_solver(ua: str):
    """构造 2Captcha hCaptcha(Enterprise, invisible) 求解回调。"""
    from config import vcc as vcc_cfg
    if not bool(getattr(vcc_cfg, "CAPTCHA_SOLVER_ENABLED", False)):
        return None
    api_key = str(getattr(vcc_cfg, "CAPTCHA_2CAPTCHA_KEY", "") or "").strip()
    if not api_key:
        return None

    def _solve(sitekey: str, pageurl: str) -> str:
        from core.captcha_solver import solve_hcaptcha
        return solve_hcaptcha(
            api_key=api_key, sitekey=sitekey, pageurl=pageurl,
            user_agent=ua, enterprise=True, invisible=True,
            timeout=float(getattr(vcc_cfg, "CAPTCHA_SOLVE_TIMEOUT", 180.0) or 180.0),
            poll_interval=float(getattr(vcc_cfg, "CAPTCHA_POLL_INTERVAL", 5.0) or 5.0),
        )

    return _solve


def _run_card_rebind_job(job: dict) -> dict:
    """工作线程入口：执行单个换绑任务并在结束时释放代理互斥键和 worker 槽位。"""
    global _OUTSTANDING
    acc_id = int(job["account_id"])
    pkey = job["proxy_key"]
    fut: Future = job["future"]
    try:
        res = _run_card_rebind(
            account_id=acc_id,
            email=job["email"],
            card_id=job["card_id"],
            proxy=job["proxy"],
            trigger=job["trigger"],
            skip_last4s=job.get("skip_last4s"),
        )
        if not fut.done():
            fut.set_result(res)
        return res
    except Exception as exc:  # noqa: BLE001 - 兜底防 future 悬空
        res = {"ok": False, "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        if not fut.done():
            fut.set_result(res)
        return res
    finally:
        with _LOCK:
            _RUNNING.discard(acc_id)
            if pkey:
                _ACTIVE_PROXIES.discard(pkey)
            _OUTSTANDING = max(0, _OUTSTANDING - 1)
            _dispatch_locked()
            _LOCK.notify_all()


def _run_card_rebind(*, account_id: int, email: str, card_id: str,
                     proxy: str | None, trigger: str,
                     skip_last4s=None) -> dict:
    fh: logging.FileHandler | None = None
    browser = None
    ant_page_cm = None
    root_logger = logging.getLogger()
    thread_name = threading.current_thread().name
    try:
        if not db.mark_account_card_rebind_running(account_id):
            return {"ok": False, "status": "failed", "error": "账号已删除或换绑状态已被重置"}
        log_file = log_path(email)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("", encoding="utf-8")
        fh = logging.FileHandler(str(log_file), encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
        fh.addFilter(lambda record: record.threadName == thread_name)
        root_logger.addHandler(fh)
        skip_set = _normalize_last4_set(skip_last4s)
        logger.info("[换绑] 开始：email=%s card=%s trigger=%s skip=%s",
                    email, card_id or "黑名单默认", trigger, sorted(skip_set) or "-")

        acc = db.get_account(account_id) or {}
        if skip_set:
            existing_label = str(acc.get("pay_card_label") or "").strip()
            existing_digits = "".join(ch for ch in existing_label if ch.isdigit())
            existing_tail = existing_digits[-4:] if len(existing_digits) >= 4 else ""
            if existing_tail and existing_tail in skip_set:
                msg = f"当前卡已是 {existing_label}，按规则跳过换绑"
                db.update_account_card_rebind(account_id, {
                    "ok": True, "status": "success", "card_label": existing_label,
                    "message": msg,
                    "checked_at": datetime.now().isoformat(timespec="seconds")})
                _append_log(email, f"[换绑] {msg}")
                return {"ok": True, "status": "success", "skipped": True, "card_label": existing_label}

        token = str(acc.get("access_token") or "").strip()
        if not token:
            raise ValueError("账号没有 access_token，无法定位工作区")
        from core.db import _extract_registration_password
        password = _extract_registration_password(acc)
        if not password:
            raise ValueError("账号没有登录密码：换绑走浏览器 SSO 需要密码，请先执行「补密码」")
        totp = bool(acc.get("totp_secret"))
        from core.codex_oauth import _account_totp_code

        target_proxy = _target_proxy(proxy)
        _append_log(email, f"[换绑] 出口：{mask_proxy_url(target_proxy) or '代理池随机'}")

        # 1) 解析目标卡与账单地址
        card = resolve_target_card(card_id)
        billing = _billing_address_for(card["number"])
        _append_log(email, f"[换绑] 目标卡：{card['label']}（尾号 {card['last4']}）")
        logger.info("[换绑] %s 目标卡 %s", email, card["label"])

        # 2) 协议登录取 cookie（密码+TOTP，不依赖邮箱 OTP）
        from core.account_liveness import _login_via_full_web_flow
        from core.session import close_browser_session
        psession, info = _login_via_full_web_flow(
            email, target_proxy, email_source=str(acc.get("email_source") or ""),
            fingerprint_state={})
        try:
            cookies = _domain_aware_cookies(psession)
            profile = getattr(psession, "browser_profile", None) or {}
            ua = str(profile.get("user_agent") or "")
        finally:
            try:
                close_browser_session(psession)
            except Exception:  # noqa: BLE001
                pass
        _append_log(email, f"[换绑] 登录完成，注入 {len(cookies)} 个 cookie")

        # 3) 定位工作区账单页
        ws = _resolve_workspace_id(acc, token, target_proxy)
        ws_name = str(acc.get("paid_workspace_name") or "myteam") or "myteam"
        from core.admin_billing import (
            billing_url, sso_into_admin, wait_billing_section, read_payment_methods,
            open_add_card_form, fill_add_card_form, click_add_submit,
            wait_card_list_change, set_default_card, remove_card,
            solve_and_resubmit, has_hcaptcha_challenge,
        )
        url = billing_url(ws, ws_name)

        # 4) 浏览器 + cookie 注入 + SSO
        #    CARD_REBIND_DRIVER=ant 时用 Ant 节点浏览器（经隧道 CDP）；
        #    默认 cloak（CloakBrowser 本地有头/无头）。
        from config import vcc as vcc_cfg
        from core import vcc_pay_session as vps
        try:
            from config import antbrowser as _ant_cfg
            driver = str(getattr(_ant_cfg, "CARD_REBIND_DRIVER", "cloak")).strip().lower()
        except Exception:  # noqa: BLE001
            driver = "cloak"

        class _S:
            sid = f"rebind-{account_id}"

        if driver == "ant":
            from core.ant_node_bridge import ant_rebind_page

            _append_log(email, "[换绑] 浏览器=ant：节点实例 + cookie 注入")
            ant_page_cm = ant_rebind_page(target_proxy, cookies, email=email)
            page = ant_page_cm.__enter__()
        else:
            with _CLOAK_LAUNCH_LOCK:
                browser = vps._try_cloak_browser(vcc_cfg, target_proxy, _S())
            if browser is None:
                raise RuntimeError("CloakBrowser 不可用（admin.openai.com 必须真浏览器指纹）")
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            ctx.add_cookies(cookies)
            page = ctx.new_page()
            page.set_default_timeout(int(getattr(_cfg, "CARD_REBIND_PAGE_TIMEOUT", 60) * 1000))

        totp_cb = ((lambda: _account_totp_code(email)) if totp else None)
        sso_into_admin(page, email, password=password, totp_code=totp_cb, target_url=url)
        wait_billing_section(page)
        before = read_payment_methods(page)
        _append_log(email, f"[换绑] 当前卡：{json.dumps(before, ensure_ascii=False)}")

        # 若页面上已全部属于跳过名单（如已是 8361/5762 且为默认卡），直接落库并跳过换绑
        if (
            skip_set
            and before
            and all(c["last4"] in skip_set for c in before)
            and any(c["default"] for c in before)
        ):
            keep = next((c for c in before if c["default"]), before[0])
            keep_label = f"VCC-{keep['last4']}"
            msg = f"当前卡已是 {keep_label}（无其它卡），按规则跳过换绑"
            db.update_account_card_rebind(account_id, {
                "ok": True, "status": "success", "card_label": keep_label,
                "message": msg,
                "checked_at": datetime.now().isoformat(timespec="seconds")})
            _append_log(email, f"[换绑] {msg}")
            return {"ok": True, "status": "success", "skipped": True, "card_label": keep_label}

        # 5) 加新卡（幂等：已在列表则跳过）
        if any(c["last4"] == card["last4"] for c in before):
            _append_log(email, f"[换绑] 尾号 {card['last4']} 已在列表，跳过添加")
        else:
            open_add_card_form(page)
            fill_add_card_form(page, card={
                "number": card["number"], "exp_month": card["exp_month"],
                "exp_year": card["exp_year"], "cvc": card["cvv"],
            }, billing=billing)
            click_add_submit(page)
            now = wait_card_list_change(page, before, want_last4=card["last4"], max_rounds=10)
            if not any(c["last4"] == card["last4"] for c in now):
                # 迟迟不出现且存在挑战帧 → 自动打码重提交（最多 2 轮）
                solver = _make_captcha_solver(ua)
                for _attempt in range(2):
                    if not (has_hcaptcha_challenge(page) and solver):
                        break
                    _append_log(email, "[换绑] 加卡疑似被 hCaptcha 阻拦，2Captcha 解码重提交")
                    if not solve_and_resubmit(page, email=email, solve_captcha=solver):
                        break
                    now = wait_card_list_change(page, before, want_last4=card["last4"], max_rounds=8)
                    if any(c["last4"] == card["last4"] for c in now):
                        break
                if not any(c["last4"] == card["last4"] for c in now):
                    try:
                        page.screenshot(path=str(log_path(email).with_suffix(".png")), full_page=True)
                    except Exception:  # noqa: BLE001
                        pass
                    raise RuntimeError(
                        f"新卡 {card['last4']} 提交后未出现在支付方式列表（可能被拒或需人工，截图见日志目录）")
            _append_log(email, f"[换绑] 新卡 {card['last4']} 已添加")

        # 6) 新卡设默认
        if not any(c["last4"] == card["last4"] and c["default"] for c in read_payment_methods(page)):
            set_default_card(page, card["last4"], email=email)
            _append_log(email, f"[换绑] 已把 {card['last4']} 设为默认")
        # 设默认会触发整页刷新+toast，等稳定再操作旧卡菜单
        page.wait_for_timeout(5000)

        # 7) 删旧卡
        for old in read_payment_methods(page):
            if old["last4"] == card["last4"]:
                continue
            remove_card(page, old["last4"], email=email)
            _append_log(email, f"[换绑] 已删除旧卡 {old['last4']}")

        # 8) 回读校验（删除后页面会重渲染+toast，轮询到列表只含新卡为止）
        final_cards = []
        for _ in range(8):
            page.wait_for_timeout(5000)
            final_cards = read_payment_methods(page)
            if final_cards and all(c["last4"] == card["last4"] for c in final_cards):
                break
        ok_new = any(c["last4"] == card["last4"] for c in final_cards)
        ok_default = any(c["last4"] == card["last4"] and c["default"] for c in final_cards)
        ok_old_gone = not any(c["last4"] != card["last4"] for c in final_cards)
        _append_log(email, f"[换绑] 最终卡列表：{json.dumps(final_cards, ensure_ascii=False)}")
        if not (ok_new and ok_default and ok_old_gone):
            raise RuntimeError(
                f"回读校验未通过：新卡在={ok_new} 默认={ok_default} 旧卡清空={ok_old_gone}")

        db.update_account_card_rebind(account_id, {
            "ok": True, "status": "success", "card_label": card["label"],
            "message": f"已换绑到 {card['label']}（默认，旧卡已删）",
            "checked_at": datetime.now().isoformat(timespec="seconds")})
        _append_log(email, f"[换绑] 完成：{card['label']}")
        return {"ok": True, "status": "success", "card_label": card["label"]}
    except Exception as exc:
        result = {"ok": False, "status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
        try:
            db.update_account_card_rebind(account_id, result)
        except Exception:
            logger.exception("[换绑] 写回失败状态失败: account_id=%s", account_id)
        try:
            _append_log(email, f"[换绑] 失败：{result['error']}")
        except Exception:
            pass
        logger.exception("[换绑] 后台异常: %s", email)
        return result
    finally:
        if ant_page_cm is not None:
            try:
                ant_page_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        if fh is not None:
            try:
                root_logger.removeHandler(fh)
                fh.close()
            except Exception:  # noqa: BLE001
                pass


def queue_settings() -> dict:
    apply_settings()
    with _LOCK:
        return {
            "workers": _WORKERS,
            "queue_limit": _QUEUE_LIMIT,
            "running": len(_RUNNING),
            "pending": len(_PENDING),
            "outstanding": _OUTSTANDING,
            "active_proxies": sorted(_ACTIVE_PROXIES),
        }


def enqueue_account_card_rebind(
    *, account_id: int, email: str, card_id: str = "",
    trigger: str = "manual", proxy: str | None = None,
    skip_last4s=None,
) -> dict:
    global _OUTSTANDING
    apply_settings()
    account_id = int(account_id)
    email = str(email or "").strip()
    if not email:
        return {"accepted": False, "busy": False, "error": "email 为空"}
    with _LOCK:
        if _OUTSTANDING >= _QUEUE_LIMIT:
            return {"accepted": False, "busy": False, "queue_full": True, "error": "换绑队列已满，请稍后重试"}
        _OUTSTANDING += 1
    if not db.claim_account_card_rebind(acc_id=account_id, trigger=trigger):
        _release_outstanding()
        return {"accepted": False, "busy": True, "error": "该账号正在换绑"}

    proxy_key = _proxy_concurrency_key(proxy)
    _append_log(
        email,
        f"[换绑] 已入队 account_id={account_id} card={card_id or '黑名单默认'} trigger={trigger} proxy_key={proxy_key or 'pool'}",
        clear=True,
    )
    fut: Future = Future()
    job = {
        "account_id": account_id,
        "email": email,
        "card_id": str(card_id or ""),
        "proxy": proxy,
        "proxy_key": proxy_key,
        "trigger": str(trigger or "manual"),
        "skip_last4s": _normalize_last4_set(skip_last4s),
        "future": fut,
    }
    with _LOCK:
        _PENDING.append(job)
        _dispatch_locked()
    return {"accepted": True, "busy": False, "future": fut, "log_path": str(log_path(email))}
