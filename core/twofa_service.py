# -*- coding: utf-8 -*-
"""账号 2FA/TOTP 后台设置队列。"""
from __future__ import annotations

import logging
import json
import threading
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from config import email as _email_cfg
from config import twofa as _twofa_cfg
from core import db
from core.account_export import setup_2fa
from core.session import BrowserSession, close_browser_session
from core.proxy_utils import mask_proxy_url

logger = logging.getLogger(__name__)


def _int_setting(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(getattr(_twofa_cfg, name, default) or default)
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


_MAX_WORKERS = 16
_WORKERS = _int_setting("TWOFA_WORKERS", 4, 1, _MAX_WORKERS)
_QUEUE_LIMIT = _int_setting("TWOFA_QUEUE_LIMIT", 200, _WORKERS, 5000)
_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="twofa")
_RUNNING: set[int] = set()
_OUTSTANDING = 0
_LOCK = threading.Condition()
_LOG_DIR = Path(__file__).resolve().parent.parent / "注册日志"


def apply_settings() -> dict:
    """Apply freshly loaded config values to the live queue service."""
    global _WORKERS, _QUEUE_LIMIT
    workers = _int_setting("TWOFA_WORKERS", 4, 1, _MAX_WORKERS)
    queue_limit = _int_setting("TWOFA_QUEUE_LIMIT", 200, workers, 5000)
    with _LOCK:
        _WORKERS = workers
        _QUEUE_LIMIT = queue_limit
        _LOCK.notify_all()
        return {
            "workers": _WORKERS,
            "queue_limit": _QUEUE_LIMIT,
            "running": len(_RUNNING),
            "outstanding": _OUTSTANDING,
        }


def _release_outstanding() -> None:
    global _OUTSTANDING
    with _LOCK:
        _OUTSTANDING = max(0, _OUTSTANDING - 1)
        _LOCK.notify_all()


def log_path(email: str) -> Path:
    safe = str(email or "").replace("/", "_").replace("\\", "_").replace(":", "_")
    return _LOG_DIR / f"twofa-{safe}.log"


def _normalize_proxy(proxy: str | None) -> str | None:
    """
    2FA 入口只接受真实代理地址。

    注册流程里有些 `proxy_used` 字段保存的是环境标签，例如 `skyvern:jp`、
    `browser_use:jp`，这类不是 curl_cffi 可用代理，会导致 Unsupported proxy syntax。
    """
    text = str(proxy or "").strip()
    if not text:
        return None
    low = text.lower()
    if low.startswith(("http://", "https://", "socks5://", "socks5h://", "socks4://", "socks4a://")):
        return text
    return None


def _resolve_twofa_proxy(proxy: str | None):
    """按 TWOFA_PROXY_MODE 解析传输代理。"""
    mode = str(getattr(_twofa_cfg, "TWOFA_PROXY_MODE", "saved") or "saved").strip().lower()
    if mode not in {"saved", "pool"}:
        raise ValueError(f"TWOFA_PROXY_MODE={mode!r} 无效，可选 saved / pool")
    if mode == "pool":
        from core.proxy_chain import open_proxy_pool_proxy
        transport, relay = open_proxy_pool_proxy(None)
        return transport or None, relay, "pool"
    target = _normalize_proxy(proxy)
    if not target:
        # 没有可复用的目标代理时交给 BrowserSession 从代理池选择；
        # BrowserSession 会自行管理代理池链式中继生命周期。
        return None, None, "pool"
    from core.proxy_chain import open_proxy_pool_proxy

    transport, relay = open_proxy_pool_proxy(target)
    return transport, relay, "saved"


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


def _restore_registration_enrollment(session, account_id: int, email: str, access_token: str) -> bool:
    """手动补跑必须复用注册留下的 enrollment，而不是丢弃 pending 重新绑定。"""
    row = db.get_account(account_id) or {}
    raw = row.get("extra_json")
    try:
        extra = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        extra = {}
    extra = extra if isinstance(extra, dict) else {}
    pending = extra.get("pending_totp_enrollment")
    if not pending:
        return False
    if str(row.get("email") or "").strip().casefold() != email.strip().casefold():
        raise RuntimeError("账号身份已变更，停止恢复旧 TOTP enrollment")
    if not isinstance(pending, dict) or any(not isinstance(pending.get(k), str) or not pending[k]
                                           for k in ("secret", "session_id")):
        raise RuntimeError("已保存的 TOTP enrollment 恢复材料无效，不自动重绑")
    from core.protocol_registration import install_registration_checkpoint
    info = {k: extra.get(k) for k in ("user", "account", "expires")}
    info["accessToken"] = access_token
    checkpoint = install_registration_checkpoint(session, email, info, access_token, None)
    checkpoint(pending=pending)
    logger.info("[2FA] 已恢复注册时的待确认 enrollment，不重新 enroll")
    return True


def _persist_refreshed_token(account_id: int, email: str, refreshed: dict) -> None:
    """把 2FA 重认证换到的新 token 写回账号。

    不写回的话，存档里留的是被 reauth 作废的旧 token，查活和查套餐都会收到
    401 token_revoked——账号本身是好的，看起来却像被封了。
    """
    token = str((refreshed or {}).get("access_token") or "").strip()
    if not token:
        return
    try:
        if db.update_account_access_token(int(account_id), token):
            _append_log(email, "[2FA] 已更新账号 accessToken（重认证后的新 token）")
            logger.info("[2FA] 已回写新 accessToken：email=%s", email)
    except Exception:
        logger.exception("[2FA] 回写新 accessToken 失败: account_id=%s", account_id)


def _probe_single_seat_after_2fa(account_id: int, email: str) -> None:
    """2FA 完成后顺带探测这个账号的 Team 单席位及结账折扣（首月免费 / 具体折扣比例）。

    只创建 checkout session 读限制与结账价格/折扣，不改席位、不支付、不传优惠码，
    所以既不扣款也不消耗码。探测结果写进账号，提链时直接用。

    任何异常都吞掉：2FA 已经成功了，不能因为一个附加探测把结果搞成失败。
    """
    try:
        from config import register as reg_cfg
        if not bool(getattr(reg_cfg, "TEAM_PROBE_SINGLE_SEAT_AFTER_2FA", True)):
            return
    except Exception:  # noqa: BLE001 - 读不到配置按开启处理
        pass

    try:
        acc = db.get_account(int(account_id))
        if not acc:
            return
        from core.single_seat import format_probe_summary, probe_single_seat
        res = probe_single_seat(acc)
        db.update_account_single_seat(int(account_id), res)
        summary = format_probe_summary(res)
        _append_log(email, f"[单席位/折扣] {summary}")
        logger.info("[单席位/折扣] %s：%s", email, summary)
    except Exception:  # noqa: BLE001 - 2FA 已成功，探测失败不能影响它
        logger.exception("[单席位/折扣] 探测异常：account_id=%s", account_id)
        try:
            _append_log(email, "[单席位/折扣] 探测异常，已跳过")
        except Exception:  # noqa: BLE001
            pass


def _run_twofa(
    *, account_id: int, email: str, access_token: str, proxy: str | None,
    trigger: str,
) -> dict:
    global _OUTSTANDING
    fh: logging.FileHandler | None = None
    session: BrowserSession | None = None
    relay = None
    # 质询换出口时新建的会话/中继，退出前一并回收。
    extra_sessions: list[BrowserSession] = []
    extra_relays: list = []
    root_logger = logging.getLogger()
    thread_name = threading.current_thread().name
    cooldown_note = ""
    try:
        # 注册刚结束时出口 IP 正"热"，立刻复用同一个 IP 做重认证很容易撞 Cloudflare
        # 质询。冷却必须在占用 worker 名额之前，否则会把队列堵住。
        # 只延迟注册后自动触发；手动和批量触发按用户预期立即执行。
        if trigger == "registration_auto":
            delay = max(0.0, min(1800.0, float(
                getattr(_twofa_cfg, "TWOFA_REGISTRATION_DELAY", 180.0) or 0.0
            )))
            if delay > 0:
                # 日志文件稍后会被清空重建，这里先记下来，等清空后再写进去。
                cooldown_note = f"[2FA] 注册后冷却 {delay:.0f}s，等待出口 IP 降温再开始"
                logger.info("[2FA] 注册后冷却 %.0fs：email=%s", delay, email)
                time.sleep(delay)
        with _LOCK:
            while len(_RUNNING) >= _WORKERS:
                _LOCK.wait()
            _RUNNING.add(int(account_id))
        if not db.mark_account_totp_setup_running(account_id):
            return {"ok": False, "status": "failed", "error": "账号已删除或 2FA 状态已被重置"}
        log_file = log_path(email)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("", encoding="utf-8")
        if cooldown_note:
            _append_log(email, cooldown_note)
        fh = logging.FileHandler(str(log_path(email)), encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
        fh.addFilter(lambda record: record.threadName == thread_name)
        root_logger.addHandler(fh)
        logger.info("[2FA] 开始后台设置：email=%s trigger=%s", email, trigger)

        # 1024proxy 注册的号，传进来的是临时出口（保留 120 分钟就失效），
        # 而 2FA 往往在注册后几分钟到几小时才跑。继续用它轻则撞 Cloudflare
        # 403，重则直接连不通（2026-11-17 #114 就是连续 3 次 authorize 403）。
        # 和查活、席位探测统一：换成代理池同地区出口，并固化为注册代理。
        try:
            from core.region_proxy import adopt_pool_exit
            acc_row = db.get_account(int(account_id)) or {}
            picked, why = adopt_pool_exit(
                int(account_id), str(proxy or acc_row.get("proxy_used") or ""),
                str(acc_row.get("proxy_region") or ""), label="2FA")
            if picked and picked != proxy:
                _append_log(email, "[2FA] 注册用的是临时出口，改用代理池：%s" % why)
                proxy = picked
        except Exception:  # noqa: BLE001 - 选路失败沿用原出口，别让 2FA 起不来
            logger.warning("[2FA] 按地区选出口失败，沿用原出口", exc_info=True)

        real_proxy, relay, proxy_source = _resolve_twofa_proxy(proxy)
        identity = email.strip().lower()
        session = BrowserSession(proxy=real_proxy, fingerprint_seed=f"account:{identity}")
        target_label = mask_proxy_url(getattr(session, "proxy_target", None) or session.proxy or "direct") or "direct"
        transport_label = mask_proxy_url(session.proxy or "direct") or "direct"
        _append_log(
            email,
            f"[2FA] 会话创建完成：target={target_label} transport={transport_label} "
            f"source={proxy_source} device_id={session.device_id}",
        )
        _append_log(email, f"[2FA] 指纹摘要：{session.fingerprint_summary_text()}")

        def _switch_proxy(attempt: int):
            """撞到 Cloudflare 质询时换一个代理池出口重开会话。"""
            if not bool(getattr(_twofa_cfg, "TWOFA_SWITCH_PROXY_ON_CHALLENGE", True)):
                return None
            from core.proxy_chain import open_proxy_pool_proxy

            new_transport, new_relay = open_proxy_pool_proxy(None)
            if not new_transport:
                _append_log(email, "[2FA] 代理池没有可用出口，继续沿用当前出口重试")
                return None
            # 每次换出口都换指纹种子，避免新 IP 配旧指纹反而更可疑。
            replacement = BrowserSession(
                proxy=new_transport,
                fingerprint_seed=f"account:{identity}:retry{attempt}",
            )
            extra_sessions.append(replacement)
            if new_relay is not None:
                extra_relays.append(new_relay)
            label = mask_proxy_url(
                getattr(replacement, "proxy_target", None) or replacement.proxy or "direct")
            _append_log(email, f"[2FA] 已切换代理出口重试：attempt={attempt} target={label}")
            return replacement

        prefer_inline = _restore_registration_enrollment(session, account_id, email, access_token)
        # 已开通 Team 的号重认证后会停在 workspace 选择页，要带上库里存的付费工作区 id
        try:
            paid_workspace = str((db.get_account(int(account_id)) or {}).get("paid_workspace_account_id") or "")
        except Exception:  # noqa: BLE001 - 读不到就让流程自己想办法取
            paid_workspace = ""
        # 重认证会作废传进来的旧 token，不论 2FA 成败都要把新 token 写回去。
        refreshed: dict = {}
        try:
            secret = setup_2fa(session, email, access_token=access_token,
                               on_challenge=_switch_proxy, token_out=refreshed,
                               workspace_id=paid_workspace,
                               prefer_inline=prefer_inline)
        finally:
            _persist_refreshed_token(account_id, email, refreshed)
        db.update_account_totp_secret(
            account_id,
            {"ok": True, "status": "success", "totp_secret": secret, "message": "2FA 设置完成"},
        )
        _append_log(email, f"[2FA] 完成：secret={secret[:4]}...{secret[-4:]}")
        logger.info("[2FA] 完成：email=%s secret=%s...%s", email, secret[:4], secret[-4:])
        _probe_single_seat_after_2fa(account_id, email)
        return {"ok": True, "status": "success", "totp_secret": secret, "message": "2FA 设置完成"}
    except Exception as exc:
        result = {"ok": False, "status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
        try:
            db.update_account_totp_secret(account_id, result)
        except Exception:
            logger.exception("[2FA] 写回失败状态失败: account_id=%s", account_id)
        try:
            _append_log(email, f"[2FA] 失败：{result['error']}")
        except Exception:
            pass
        logger.exception("[2FA] 后台异常: %s", email)
        return result
    finally:
        for extra in extra_sessions:
            try:
                close_browser_session(extra)
            except Exception:
                pass
        for extra_relay in extra_relays:
            try:
                extra_relay.close()
            except Exception:
                pass
        if session is not None:
            try:
                close_browser_session(session)
            except Exception:
                pass
        if relay is not None:
            try:
                relay.close()
            except Exception:
                pass
        if fh is not None:
            try:
                root_logger.removeHandler(fh)
                fh.close()
            except Exception:
                pass
        with _LOCK:
            _RUNNING.discard(int(account_id))
            _OUTSTANDING = max(0, _OUTSTANDING - 1)
            _LOCK.notify_all()
        # 自动注册的间隔从 2FA 结束算起；成功和失败都算结束，否则失败会让调度停摆。
        # 只认注册后自动触发的那次：手动/批量开 2FA 不属于自动注册循环，
        # 若也推锚点，批量操作会把下一轮自动注册无限期推后。
        if trigger == "registration_auto":
            try:
                from core.auto_register_scheduler import note_twofa_finished
                note_twofa_finished(email)
            except Exception:
                logger.debug("[2FA] 通知自动注册调度失败", exc_info=True)


def queue_settings() -> dict:
    apply_settings()
    with _LOCK:
        return {
            "workers": _WORKERS,
            "queue_limit": _QUEUE_LIMIT,
            "running": len(_RUNNING),
            "outstanding": _OUTSTANDING,
        }


def enqueue_account_totp_setup(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str = "manual",
    proxy: str | None = None,
) -> dict:
    global _OUTSTANDING
    apply_settings()
    account_id = int(account_id)
    email = str(email or "").strip()
    access_token = str(access_token or "").strip()
    if not email:
        return {"accepted": False, "busy": False, "error": "email 为空"}
    if not access_token:
        return {"accepted": False, "busy": False, "error": "缺少 access_token"}
    if not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
        return {"accepted": False, "busy": False, "error": "启用 2FA 需要先开启 USE_EMAIL_SERVICE 自动收取邮箱验证码"}
    with _LOCK:
        if _OUTSTANDING >= _QUEUE_LIMIT:
            return {"accepted": False, "busy": False, "queue_full": True, "error": "2FA 队列已满，请稍后重试"}
        _OUTSTANDING += 1
    if not db.claim_account_totp_setup(acc_id=account_id, trigger=trigger):
        _release_outstanding()
        return {"accepted": False, "busy": True, "error": "该账号正在设置 2FA"}

    _append_log(email, f"[2FA] 已入队 account_id={account_id} trigger={trigger}", clear=True)
    try:
        future = _EXECUTOR.submit(
            _run_twofa,
            account_id=account_id,
            email=email,
            access_token=access_token,
            proxy=proxy,
            trigger=str(trigger or "manual"),
        )
        return {"accepted": True, "busy": False, "future": future, "log_path": str(log_path(email))}
    except Exception as exc:
        _release_outstanding()
        db.update_account_totp_secret(account_id, {"ok": False, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        return {"accepted": False, "busy": False, "error": f"{type(exc).__name__}: {exc}"}
