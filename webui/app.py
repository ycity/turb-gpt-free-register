# -*- coding: utf-8 -*-
"""
Flask 本地控制台。

复用现有后端：
    core.db                     —— 账号 / 邮箱池 / 任务的 SQLite 持久化与查询
    core.registration_service   —— 线程池批量注册 + 任务日志
    webui.config_editor         —— 安全读写 config/*.py

所有接口返回 JSON；前端是单文件 templates/index.html（原生 JS + fetch）。
默认绑定 127.0.0.1，仅本地访问。
"""
import logging
import gzip
import json
import re
import threading
import time
import uuid
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, make_response, render_template, request
import pyotp

from core import account_inspection_service, codex_retry_service, db, plan_check_service, extract_link_service, codex_agent_service, live_check_service
from webui.auth import init_auth, register_auth_routes
from core import registration_service as svc
from webui import config_editor, proxy_pool

logger = logging.getLogger(__name__)

_POOL_SOURCE_VALUES = frozenset(("all", "outlook", "generic_api", "imap", "akmoz", "cloudflare_domain"))

# 云浏览器注册把 `skyvern:jp` 这类环境标签存进 proxy_used，这种值不含凭据，可直接展示。
_ENV_PROXY_TAG_RE = re.compile(r"[a-z][a-z0-9_]*:[a-z0-9_-]{1,32}", re.IGNORECASE)


def _pool_source_arg(default: str = "outlook") -> str:
    src = str(request.args.get("source") or "").strip().lower()
    if not src and request.method == "POST":
        data = request.get_json(silent=True) or {}
        src = str(data.get("source") or data.get("type") or "").strip().lower()
    return src if src in _POOL_SOURCE_VALUES else default


def _with_pool_source(rows: list[dict], source: str) -> list[dict]:
    out = []
    for r in rows:
        x = dict(r)
        x["source"] = source
        if not x.get("copy_line"):
            x["copy_line"] = x.get("email") or ""
        out.append(x)
    return out




def _matches_query(row: dict, q: str | None) -> bool:
    q = str(q or "").strip().lower()
    if not q:
        return True
    try:
        return q in "\n".join(str(v) for v in row.values()).lower()
    except Exception:
        return False


def _paginate_items(items: list[dict], *, page: int, page_size: int) -> dict:
    page = max(1, int(page or 1))
    page_size = max(1, min(500, int(page_size or 50)))
    total = len(items)
    offset = (page - 1) * page_size
    return {
        "ok": True,
        "items": items[offset:offset + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "offset": offset,
        "limit": page_size,
    }


def _proxy_identity(value: str) -> str:
    """代理地址的规范形式；不是代理地址时返回原文。"""
    from config.proxy import normalize_proxy_url

    text = str(value or "").strip()
    try:
        return proxy_pool.canonical_proxy_url(normalize_proxy_url(text))
    except ValueError:
        return text


def _is_proxy_address(value: str) -> bool:
    from config.proxy import normalize_proxy_url

    try:
        proxy_pool.canonical_proxy_url(normalize_proxy_url(str(value or "").strip()))
    except ValueError:
        return False
    return True


def _proxy_name_map() -> dict[str, str]:
    """代理池里「地址 -> 名称」的映射，只收录已命名的代理。"""
    from config.proxy import proxy_pool_entries

    out: dict[str, str] = {}
    try:
        lines = config_editor.get_field_value("PROXY_POOL") or []
    except Exception:
        logger.warning("读取代理池名称失败", exc_info=True)
        return out
    for entry in proxy_pool_entries(lines):
        name = str(entry.get("name") or "").strip()
        if name:
            out[_proxy_identity(entry["url"])] = name
    return out


def _registration_exit(row: dict) -> dict:
    """账号注册出口的来源记录（extra_json.registration_exit）；老号没有这个记录，返回空字典。"""
    raw = row.get("extra_json")
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    exit_info = raw.get("registration_exit") if isinstance(raw, dict) else None
    return exit_info if isinstance(exit_info, dict) else {}


def _registration_proxy_name(row: dict, proxy_names: dict[str, str]) -> str:
    """账号注册所用代理的展示名。

    只返回名称，不返回代理地址：proxy_used 可能是带账号密码的代理地址，
    也可能是 `1.2.3.4:1080:user:pass` 这类简写。代理已从代理池删除或未命名
    时返回空，只有 `skyvern:jp` 这类云浏览器环境标签才按原文展示。

    优先级：
    1. proxy_used 命中代理池里的命名条目 -> 显示该代理的真名。查活 / 2FA /
       席位探测会把 1024 临时出口固化成代理池出口（adopt_pool_exit），此时
       proxy_used 已是池内带名代理，应当显示它的备注名（如 Zoro-SG），而不是
       泛化的「池·SG」。
    2. 否则用注册时记录的出口地区 proxy_region（形如 1024·US）。1024proxy 的
       出口是现取的临时 IP、不在代理池里、按地址查不到名称，只能靠它。
    3. 都没有时，仅 `skyvern:jp` 这类云浏览器环境标签按原文展示。

    名称前面带注册出口的来源（2026-12-12 起注册的号才有记录）：用 1024proxy 注册的
    是「1024·US→Zoro-SG」——地区是注册时的出口，箭头后面是入库时换成的代理池出口；
    用代理池注册的是「池·Zoro-SG」。固化出口会把地区标签改掉，光看名称分不出是
    哪边注册的，所以单独靠 registration_exit 里的记录。
    """
    raw = str(row.get("proxy_used") or "").strip()
    if raw:
        name = proxy_names.get(_proxy_identity(raw))
        if name:
            return _with_exit_origin(row, name)
    region = str(row.get("proxy_region") or "").strip()
    if region:
        return _with_exit_origin(row, region)
    if not raw:
        return ""
    if _is_proxy_address(raw) or not _ENV_PROXY_TAG_RE.fullmatch(raw):
        return ""
    return _with_exit_origin(row, raw)


def _with_exit_origin(row: dict, name: str) -> str:
    """按账号记录的注册出口来源给名称加前缀；没有记录（老号）原样返回。"""
    exit_info = _registration_exit(row)
    kind = str(exit_info.get("kind") or "")
    if kind == "1024proxy":
        if not name or name.startswith("1024"):
            # 注册代理还没换成池出口：名称本身就是 1024·XX 的地区标签
            return name or "1024proxy"
        return "1024·%s→%s" % (str(exit_info.get("region") or "").upper(), name)
    if kind == "proxy_pool" and name:
        return "池·%s" % name
    return name


def _compact_account_for_list(row: dict, proxy_names: dict[str, str] | None = None) -> dict:
    """账号列表轻量对象：只返回当前表格渲染和按钮判断必需字段。

    原则：
    - 不返回完整 Token / Token 预览 / TOTP Secret / Agent Token。
    - 不返回注册代理地址，只返回代理池里的名称，避免下发代理账号密码。
    - 时间戳、错误原因、提链详情等只在前端确实要展示时返回；空值不返回。
    - 复制/下载敏感内容时再通过 /secret 接口按需读取。
    """
    if proxy_names is None:
        proxy_names = _proxy_name_map()
    out = {
        "id": row.get("id"),
        "email": row.get("email"),
        "has_access_token": bool(str(row.get("access_token") or "").strip()),
        "totp_enabled": bool(row.get("totp_secret")),
        "codex_agent_has_token": bool(str(row.get("codex_agent_token") or "").strip()),
    }

    extra_raw = row.get("extra_json")
    extra = {}
    if isinstance(extra_raw, str) and extra_raw.strip():
        try:
            extra = json.loads(extra_raw)
        except Exception:
            extra = {}
    elif isinstance(extra_raw, dict):
        extra = extra_raw
    if not isinstance(extra, dict):
        extra = {}
    if extra.get("registration_stage"):
        out["registration_stage"] = extra["registration_stage"]
    password = str(
        extra.get("registration_password")
        or row.get("registration_password")
        or ""
    ).strip()
    if password:
        out["password"] = password

    proxy_name = _registration_proxy_name(row, proxy_names)
    if proxy_name:
        out["register_proxy_name"] = proxy_name

    # 这些是列表固定列直接展示字段。
    for key in (
        "user_name", "email_source", "original_email", "note", "archived", "created_at",
        "plan_type", "current_plan_type", "plus_trial_eligible",
        "eligible_promo_campaigns", "plus_trial_discount_percentage",
        "plan_check_status", "codex_status", "codex_agent_status",
        "totp_setup_status",
        "password_backfill_status",
        "card_rebind_status",
    ):
        if key in row:
            out[key] = row.get(key)

    if row.get("plan_check_status") in ("queued", "running") or row.get("plan_check_ok") is False:
        out["plan_check_ok"] = row.get("plan_check_ok")

    # 下面字段仅在有值时返回，避免每行堆满 null/空字符串/内部状态。
    optional_keys = (
        # 多 workspace 套餐：个人 free + 团队 team 时列表要同时展示两个标签。
        "workspace_plans", "personal_plan_type", "paid_workspace_account_id",
        "paid_workspace_name", "account_id", "limit_windows", "limit_checked_at",
        "limit_features",
        # 套餐限额（codex/usage，settings/usage 页上的「每周限额」）
        "plan_limit_windows", "plan_limit_detail", "plan_limit_reached",
        "plan_limit_checked_at",
        # 订阅编号与支付时间
        "subscription_no", "subscription_kind", "paid_at", "paid_at_estimated",
        # 这一单用的是哪张卡（VCC-后四位 或 卡池备注名），对账和排查用
        "pay_card_label",
        # 单席位 / 首月免费 / 折扣 Team 探测结果
        "single_seat_supported", "single_seat_minimum",
        "single_seat_checked_at", "single_seat_error",
        "team_free_trial", "team_checkout_total_minor",
        "team_checkout_total_amount", "team_checkout_currency",
        "team_checkout_subtotal_minor", "team_checkout_subtotal_amount",
        "team_checkout_discount_minor", "team_checkout_discount_amount",
        "team_checkout_discount_pct", "team_checkout_discount_label",
        # 套餐展示补充：付费到期/折扣/失败原因。
        "plan_check_error", "plan_expires_at", "plan_renews_at", "renews_at",
        "billing_period", "billing_currency", "discount_amount", "discount_type",
        "discount_expires_at", "discount_promo_campaign_id",
        "token_expired", "token_expires_at",
        # 查活状态。
        "live_check_status", "live_check_error", "live_checked_at",
        "live_check_proxy_used", "live_check_fingerprint_text",
        # 提链成功/失败时才需要。
        "extract_link_status", "extract_link_type", "extract_link_message", "extract_link_error",
        "extract_link_long_url",
        "team_checkout_url", "team_checkout_created_at", "team_checkout_error", "extract_link_copy_paste", "extract_link_image_url_png",
        "extract_link_image_url_svg", "extract_link_expires_at",
        # Codex / Agent 状态提示。
        "codex_error", "codex_agent_message", "codex_agent_runtime_id",
        "codex_agent_sub2api_url", "codex_agent_sub2api_mode", "codex_agent_sub2api_total",
        "totp_setup_error", "totp_setup_message", "totp_setup_started_at", "totp_setup_completed_at",
        "password_backfill_error", "password_backfill_message",
        "password_backfill_started_at", "password_backfill_completed_at",
        "card_rebind_error", "card_rebind_message",
        "card_rebind_started_at", "card_rebind_completed_at",
        "email_change_status", "email_change_error", "email_change_new_email",
        "email_change_started_at", "email_change_completed_at",
    )
    for key in optional_keys:
        value = row.get(key)
        if value is not None and value != "":
            out[key] = value
    plan = str(row.get("current_plan_type") or row.get("plan_type") or "").lower()
    if any(x in plan for x in ("plus", "pro", "team", "go")):
        expire = row.get("expires_at")
        if expire:
            out["expires_at"] = expire
    return out


# 前端"支付出口"下拉里，让后端按结算国家现取 1024proxy 出口的特殊值。
# 形如 __1024__:US。代理池里未必常备每个国家的节点，而结算货币和出口
# 国家必须同区，所以这条路不能只依赖池子。
_PAY_1024_PREFIX = "__1024__:"


def _first_proxy_in_country(candidates, want_cc: str) -> str:
    """挑第一个真正落在 want_cc 的出口。

    1024proxy 按 region 取，但偶尔会给到别的国家；出口国家和结算货币
    不一致会被 Stripe 直接拒，所以必须逐个验一下真实出口再用。
    """
    import uuid as _uuid

    from config.proxy import normalize_proxy_url
    from core.session import BrowserSession

    want = str(want_cc or "").strip().upper()
    for raw in candidates or []:
        url = normalize_proxy_url(str(raw or "").strip())
        if not url:
            continue
        env = None
        try:
            env = BrowserSession(proxy=url, detect_exit_geo=True,
                                 fingerprint_seed=f"pay:{_uuid.uuid4()}")
            geo = env.exit_geo or {}
            got = str(geo.get("country") or "").strip().upper()
            if got and (not want or got == want):
                logger.info("[pay] 1024proxy 出口 %s 实测在 %s",
                            geo.get("ip"), got)
                return url
            logger.warning("[pay] 1024proxy 出口 %s 在 %s，要的是 %s，换一个",
                           geo.get("ip") or raw, got or "?", want)
        except Exception as exc:  # noqa: BLE001 - 换下一个候选
            logger.debug("[pay] 验 1024proxy 出口失败 %s: %s", raw, exc)
        finally:
            if env is not None:
                try:
                    env.close()
                except Exception:  # noqa: BLE001
                    pass
    return ""


def _exit_country_of(proxy: str, *, timeout: float = 20.0) -> str:
    """实测一个出口的真实国家码；测不出来返回空串。

    只看 geo 探测结果，不猜、不按名称推断——出口国家决定 Stripe 收不收这单。
    """
    import uuid as _uuid

    from config.proxy import normalize_proxy_url
    from core.session import BrowserSession

    url = normalize_proxy_url(str(proxy or "").strip())
    if not url:
        return ""
    env = None
    try:
        env = BrowserSession(proxy=url, detect_exit_geo=True,
                             fingerprint_seed=f"exitcheck:{_uuid.uuid4()}")
        geo = env.exit_geo or {}
        return str(geo.get("country") or "").strip().upper()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[pay] 探测出口国家失败 %s: %s", proxy, exc)
        return ""
    finally:
        if env is not None:
            try:
                env.close()
            except Exception:  # noqa: BLE001
                pass


def _settlement_country() -> str:
    """本单结算国家（决定币种）。自动订阅用它取同区出口。"""
    try:
        from config import auto_subscribe as _asc
        cc = str(getattr(_asc, "AUTO_SUBSCRIBE_COUNTRY", "") or "").strip().upper()
        if cc:
            return cc
    except Exception:  # noqa: BLE001
        pass
    return "EG"


def _exit_country_mismatch(proxy: str, want_cc: str) -> str:
    """出口国家与结算国家不一致时返回错误文案，一致/测不出时返回空串。

    为什么要有这道闸：2026-11-18 #110 手动起支付时没指定出口，用了账号
    记录的 proxy_used，实测出口在加拿大；而结账页按 EGP（埃及）结算，卡
    账单地址在美国。三国错配 → Stripe 直接 "Payment was not approved"，
    **不扣款也不报明确错误**，还被误记成已付款。宁可提前拦住，也不要拿
    真钱去撞风控。
    """
    want = str(want_cc or "").strip().upper()
    if not want:
        return ""
    got = _exit_country_of(proxy)
    if not got:
        # 测不出来不拦：探测失败（出口抖动）不该把正常单挡死，
        # 真正的拒付仍由提交后核验兜住。
        logger.warning("[pay] 出口国家探测失败，跳过一致性校验：%s",
                       str(proxy).split("@")[-1])
        return ""
    got = got.strip().upper()
    if got != want:
        return (f"当前出口在 {got}，而本单按 {want} 结算。出口国家与结算区不一致"
                f"会被 Stripe 拒付（Payment was not approved），已阻止提交。"
                f"请换一个 {want} 出口，或改用自动订阅（它会自动取 {want} 出口）")
    return ""


def _account_secret_value(row: dict, field: str) -> str:
    field = (field or "").strip()
    if field == "access_token":
        return str(row.get("access_token") or "")
    if field == "copy_line":
        try:
            from core.db import _account_line

            return str(_account_line(row) or "")
        except Exception:
            return str(row.get("copy_line") or "")
    if field == "codex_agent_token":
        return str(row.get("codex_agent_token") or "")
    if field == "totp_secret":
        return str(row.get("totp_secret") or "")
    if field == "totp_code":
        secret = str(row.get("totp_secret") or "").strip()
        return pyotp.TOTP(secret).now() if secret else ""
    if field == "login_credentials":
        password = _account_secret_value(row, "password")
        if password == "未设置":
            password = ""
        return "---".join((
            str(row.get("email") or "").strip(), password, str(row.get("totp_secret") or "").strip(),
        ))
    if field == "password":
        extra_raw = row.get("extra_json")
        extra = {}
        if isinstance(extra_raw, str) and extra_raw.strip():
            try:
                extra = json.loads(extra_raw)
            except Exception:
                extra = {}
        elif isinstance(extra_raw, dict):
            extra = extra_raw
        return str(extra.get("registration_password") or row.get("registration_password") or "未设置")
    if field == "full_export":
        try:
            from core.db import _account_full_export_line

            return str(_account_full_export_line(row) or "")
        except Exception:
            return ""
    raise ValueError("field 仅支持 access_token/copy_line/codex_agent_token/totp_secret/totp_code/password/login_credentials/full_export")


def _compact_job_for_list(row: dict) -> dict:
    """注册任务列表轻量对象：只返回表格展示和按钮判断需要的字段。"""
    out = {
        "id": row.get("id"),
        "status": row.get("status"),
    }
    for key in (
        "parent_job_id", "retry_attempt", "email", "started_at", "completed_at",
        "display_status", "retryable", "retry_action", "retry_label",
        "manual_otp_required",
    ):
        value = row.get(key)
        if value is not None and value != "" and value is not False:
            out[key] = value
    err = str(row.get("error_message") or "").strip()
    if err:
        # 列表只需要摘要；完整错误和堆栈看“任务日志”。
        out["error_message"] = err[:240] + ("…" if len(err) > 240 else "")
    traffic = row.get("network_traffic")
    if isinstance(traffic, dict) and traffic.get("available"):
        # 流量统计只包含字节计数，不带 URL/Header/请求体，可直接随任务列表返回。
        out["network_traffic"] = traffic
    return out


def _job_status_counts(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        status = str(row.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    counts["active"] = sum(int(counts.get(s, 0) or 0) for s in ("pending", "running", "stopping"))
    return counts


def _requeue_interrupted_totp(rows: list[dict]) -> None:
    """把被重启打断的 2FA 重新排队。

    2FA 跑在后台线程，一次部署重启就会把它打断，而注册时的"空闲检查"只看
    注册任务，看不到正在跑的 2FA（线上 #42 就是这么丢的）。留个 failed 等人
    手动点很容易被忽略，这里直接重排。
    """
    from core.twofa_service import enqueue_account_totp_setup

    for row in rows:
        email = str(row.get("email") or "")
        token = str(row.get("access_token") or "")
        if not email or not token:
            logger.warning("[2FA] 中断恢复跳过（缺邮箱或 token）：%s", email or row.get("id"))
            continue
        try:
            res = enqueue_account_totp_setup(
                account_id=int(row.get("id") or 0),
                email=email,
                access_token=token,
                trigger=str(row.get("trigger") or "registration_auto"),
                proxy=str(row.get("proxy_used") or "") or None,
            )
        except Exception:
            logger.exception("[2FA] 中断恢复重新入队失败：%s", email)
            continue
        if res.get("accepted"):
            logger.warning("[2FA] 已自动重新排队被重启打断的设置：%s", email)
        else:
            logger.warning("[2FA] 重新排队被拒：%s %s", email, res.get("error") or "")


def _read_log_tail(path, *, max_bytes: int, default_running: bool = False, running_fn=None) -> dict:
    if not path.exists():
        return {"ok": True, "log": "", "running": bool(default_running)}
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        content = f.read().decode("utf-8", errors="replace")
    running = bool(default_running)
    if callable(running_fn):
        try:
            running = bool(running_fn())
        except Exception:
            pass
    return {"ok": True, "log": content, "running": running}

def _build_pay_cfg(base, data: dict):
    """按本次请求覆盖支付配置，不动全局模块。

    支付会话跑在后台线程里，直接改 config 模块会影响并发的其它会话，
    所以每次请求复制一份快照。
    """
    class RunCfg:
        pass

    # 复制 VCC_ 开关；CAPTCHA_ 也要带上——打码开关和 key 放在同一份支付配置
    # 里（见 config/vcc.py），只认 VCC_ 前缀会把它们漏掉，导致打码永远被当成
    # 未开启（实测 2026-11-18：#110 提交后直接落回人工验证码，日志里连一条
    # 打码记录都没有）。
    for name in dir(base):
        if name.startswith("VCC_") or name.startswith("CAPTCHA_"):
            setattr(RunCfg, name, getattr(base, name))

    card_id = str(data.get("card_id") or "").strip()
    if card_id:
        RunCfg.VCC_CARD_ID = card_id
    holder_id = data.get("holder_id")
    if holder_id not in (None, "", 0, "0"):
        try:
            RunCfg.VCC_HOLDER_ID = int(holder_id)
        except (TypeError, ValueError):
            pass

    billing = data.get("billing")
    if isinstance(billing, dict):
        mapping = {
            "country": "VCC_BILLING_COUNTRY", "state": "VCC_BILLING_STATE",
            "city": "VCC_BILLING_CITY", "line1": "VCC_BILLING_LINE1",
            "line2": "VCC_BILLING_LINE2", "postal": "VCC_BILLING_POSTAL",
            "name": "VCC_BILLING_NAME",
        }
        for key, attr in mapping.items():
            if key in billing:
                value = str(billing.get(key) or "").strip()
                setattr(RunCfg, attr, value.upper() if key == "country" else value)
        # 弹窗明确给了姓名就用它，否则仍按持卡人取
        if str(billing.get("name") or "").strip():
            RunCfg.VCC_NAME_SOURCE = "config"
    return RunCfg()


def create_app(auth_code: str | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates")
    _prepared_downloads: dict[str, dict] = {}

    @app.after_request
    def _compress_json_response(response: Response):
        """默认对 JSON API 响应启用 gzip，减少本地前端拉取大列表的传输体积。"""
        accept_encoding = (request.headers.get("Accept-Encoding") or "").lower()
        # 默认开启 gzip：浏览器会自动带 gzip；本地脚本未带 Accept-Encoding 时也压缩。
        # 只有客户端明确声明 identity 且没有 gzip 时，才按明文返回。
        gzip_allowed = ("gzip" in accept_encoding) or (not accept_encoding)
        if (
            response.direct_passthrough
            or response.headers.get("Content-Encoding")
            or not gzip_allowed
        ):
            return response
        mimetype = (response.mimetype or "").lower()
        if mimetype != "application/json":
            return response
        data = response.get_data()
        if not data or len(data) < 1024:
            return response
        compressed = gzip.compress(data, compresslevel=6)
        if len(compressed) >= len(data):
            return response
        response.set_data(compressed)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(compressed))
        vary = response.headers.get("Vary")
        response.headers["Vary"] = "Accept-Encoding" if not vary else f"{vary}, Accept-Encoding"
        return response

    def _put_prepared_download(content: bytes, filename: str, mimetype: str = "application/zip") -> str:
        now = time.time()
        # 顺手清理 10 分钟前的临时下载，避免内存堆积。
        for k, v in list(_prepared_downloads.items()):
            if now - float(v.get("created_at") or 0) > 600:
                _prepared_downloads.pop(k, None)
        download_id = uuid.uuid4().hex
        _prepared_downloads[download_id] = {
            "content": bytes(content),
            "filename": filename,
            "mimetype": mimetype,
            "created_at": now,
        }
        return download_id

    @app.get("/api/downloads/<download_id>")
    def api_prepared_download(download_id: str):
        item = _prepared_downloads.pop(str(download_id or ""), None)
        if not item:
            return jsonify({"ok": False, "error": "下载已过期或不存在，请重新生成"}), 404
        content = item.get("content") or b""
        filename = item.get("filename") or "download.zip"
        mimetype = item.get("mimetype") or "application/octet-stream"
        return Response(
            content,
            mimetype=mimetype,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(content)),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "X-Download-Options": "noopen",
            },
        )

    init_auth(app, auth_code=auth_code)
    register_auth_routes(app)
    with account_inspection_service.startup_recovery_guard() as can_recover:
        if can_recover:
            recovered_registration_jobs = db.recover_interrupted_registration_jobs()
            if recovered_registration_jobs:
                logger.warning("已释放 %s 个因 WebUI 重启中断的注册任务", recovered_registration_jobs)
            recovered_plan_checks = db.recover_interrupted_plan_checks()
            if recovered_plan_checks:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的套餐查询状态", recovered_plan_checks)
            recovered_extract_links = db.recover_interrupted_extract_links()
            if recovered_extract_links:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的提链状态", recovered_extract_links)
            db.recover_interrupted_account_inspections()
            recovered_live_checks = db.recover_interrupted_live_checks()
            if recovered_live_checks:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的查活状态", recovered_live_checks)
            recovered_codex_agents = db.recover_interrupted_codex_agents()
            if recovered_codex_agents:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的 Codex Agent Token 状态", recovered_codex_agents)
            recovered_totp_setups = db.recover_interrupted_totp_setups()
            if recovered_totp_setups:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的 2FA 状态",
                               len(recovered_totp_setups))
                _requeue_interrupted_totp(recovered_totp_setups)
            recovered_email_changes = db.recover_interrupted_email_changes()
            if recovered_email_changes:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的邮箱换绑状态", recovered_email_changes)
            recovered_password_backfills = db.recover_interrupted_password_backfills()
            if recovered_password_backfills:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的补密码状态",
                               len(recovered_password_backfills))
            recovered_card_rebinds = db.recover_interrupted_card_rebinds()
            if recovered_card_rebinds:
                logger.warning("已恢复 %s 个因 WebUI 重启中断的换绑卡状态",
                               len(recovered_card_rebinds))
            try:
                from core import cloak_profile
                cloak_profile.cleanup_idle_profiles()
            except Exception:
                logger.exception("清理闲置 Cloak 资料目录失败")
            # 席位账号导入后的自动预热（查活+查席位，同注册代理串行）：重启会把内存
            # 队列清空，这里把"已导入但从未执行过查活"的账号重新排入。
            try:
                from core import seat_warmup_service

                seat_warmup_service.recover_interrupted_seat_warmups()
            except Exception:
                logger.exception("席位账号预热启动恢复失败")
            # 注册后延迟探测单席位/折扣的后台线程在重启时会丢失，启动时补捞 24h 内未探账号。
            try:
                from core import account_export

                account_export.recover_pending_register_seat_probes()
            except Exception:
                logger.exception("注册后席位与折扣探测启动恢复失败")

    try:
        from core import auto_register_scheduler
        auto_register_scheduler.start()
    except Exception:
        logger.exception("启动自动注册调度失败")

    try:
        from core import auto_subscribe_scheduler
        auto_subscribe_scheduler.start()
    except Exception:
        logger.exception("启动自动订阅调度失败")

    # ----------------------------------------------------------
    # 页面
    # ----------------------------------------------------------
    @app.get("/")
    def index():
        requested_ui = (request.args.get("ui") or "").strip().lower()
        if requested_ui in {"legacy", "modern"}:
            ui_mode = requested_ui
        else:
            ui_mode = (request.cookies.get("ui_mode") or "modern").strip().lower()
            if ui_mode not in {"legacy", "modern"}:
                ui_mode = "modern"

        template_name = "index_legacy.html" if ui_mode == "legacy" else "index.html"
        resp = make_response(render_template(template_name))
        if requested_ui in {"legacy", "modern"}:
            resp.set_cookie("ui_mode", ui_mode, max_age=60 * 60 * 24 * 365, samesite="Lax")
        return resp

    # ----------------------------------------------------------
    # 统计概览
    # ----------------------------------------------------------
    @app.get("/api/summary")
    def api_summary():
        from config import email as _email_cfg
        from core.email_provider import parse_email_sources
        pool = {"total": 0, "available": 0, "used": 0, "failed": 0}
        for src in parse_email_sources(_email_cfg.EMAIL_SOURCE):
            # GPTMail/MailNest/CloudMail 地址按需生成，不属于本地邮箱池。
            if src in ("gptmail", "mailnest", "cloudmail", "remail", "xigua", "mailcode", "cloudflare"):
                continue
            one = (
                db.generic_api_email_pool_summary() if src == "generic_api"
                else db.imap_email_pool_summary() if src == "imap"
                else db.domain_email_pool_summary() if src == "cloudflare_domain"
                else db.outlook_pool_summary()
            )
            for k in pool:
                pool[k] += int(one.get(k, 0) or 0)
        domain_pool = db.domain_email_pool_summary()
        return jsonify({
            "accounts": db.count_accounts(),
            "outlook_total": pool.get("total", 0),
            "outlook_available": pool.get("available", 0),
            "outlook_used": pool.get("used", 0),
            "outlook_failed": pool.get("failed", 0),
            "domain_total": domain_pool.get("total", 0),
            "domain_available": domain_pool.get("available", 0),
            "domain_used": domain_pool.get("used", 0),
            "domain_failed": domain_pool.get("failed", 0),
        })

    # ----------------------------------------------------------
    # 已注册账号
    # ----------------------------------------------------------
    @app.get("/api/accounts")
    def api_accounts():
        limit = request.args.get("limit", default=500, type=int)
        archived = str(request.args.get("archived", default="0") or "0").lower()
        plan_filter = str(request.args.get("plan", default="") or "").lower()
        codex_filter = str(request.args.get("codex_status", default="") or "").strip().lower()
        totp_filter = str(
            request.args.get("totp_status")
            or request.args.get("totp_filter")
            or request.args.get("twofa_status")
            or ""
        ).strip().lower()
        q = str(request.args.get("q", default="") or "").strip()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        # 席位筛选：not_multi 滤掉确定要 2 席的号（没探过的保留）
        seat_filter = str(request.args.get("seat", default="") or "").strip().lower()
        # 新分页接口：传 page/page_size 或 paged=1 时返回 {items,total,page,page_size,...}
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            offset = (page - 1) * page_size
            result = db.list_accounts_page(limit=page_size, offset=offset, archived=archived, plan_filter=plan_filter, codex_filter=codex_filter, q=q, date_from=date_from, date_to=date_to, totp_filter=totp_filter, seat_filter=seat_filter)
            proxy_names = _proxy_name_map()
            result["items"] = [_compact_account_for_list(r, proxy_names) for r in (result.get("items") or [])]
            result.update({"ok": True, "page": page, "page_size": page_size, "compact": True})
            return jsonify(result)
        return jsonify(db.list_accounts(limit=limit, archived=archived, plan_filter=plan_filter, codex_filter=codex_filter, q=q, date_from=date_from, date_to=date_to, totp_filter=totp_filter, seat_filter=seat_filter))

    @app.get("/api/accounts/plan-check-status")
    def api_account_plan_check_status():
        """套餐查询轻量状态，不返回 Token、邮箱密码等敏感字段。"""
        limit = request.args.get("limit", default=5000, type=int)
        archived = str(request.args.get("archived", default="0") or "0").lower()
        plan_filter = str(request.args.get("plan", default="") or "").lower()
        codex_filter = str(request.args.get("codex_status", default="") or "").strip().lower()
        totp_filter = str(
            request.args.get("totp_status")
            or request.args.get("totp_filter")
            or request.args.get("twofa_status")
            or ""
        ).strip().lower()
        q = str(request.args.get("q", default="") or "").strip()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        # 和 /api/accounts 保持同一套筛选，否则列表和状态快照会对不上行
        seat_filter = str(request.args.get("seat", default="") or "").strip().lower()
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        if page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            offset = (page - 1) * page_size
            snapshot = db.list_account_plan_check_statuses(limit=page_size, offset=offset, archived=archived, plan_filter=plan_filter, codex_filter=codex_filter, q=q, date_from=date_from, date_to=date_to, totp_filter=totp_filter, seat_filter=seat_filter)
            snapshot.update({"page": page, "page_size": page_size})
        else:
            snapshot = db.list_account_plan_check_statuses(limit=max(1, min(5000, limit)), archived=archived, plan_filter=plan_filter, codex_filter=codex_filter, q=q, date_from=date_from, date_to=date_to, totp_filter=totp_filter, seat_filter=seat_filter)
        snapshot["queue"] = plan_check_service.queue_settings()
        return jsonify(snapshot)


    @app.get("/api/accounts/<int:acc_id>/secret")
    def api_account_secret(acc_id: int):
        """按需读取单账号敏感值，避免账号列表一次性下发完整 Token/整行。"""
        field = str(request.args.get("field") or "").strip()
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            value = _account_secret_value(acc, field)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "id": acc_id, "field": field, "value": value})

    @app.post("/api/accounts/secret-bulk")
    def api_accounts_secret_bulk():
        """按需批量读取账号敏感值。Body {account_ids:[...], field}."""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        field = str(data.get("field") or "").strip()
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多读取 5000 个账号"}), 400
        values = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            try:
                value = _account_secret_value(acc, field)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            if value:
                values.append({"id": acc_id, "email": acc.get("email"), "value": value})
            else:
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "值为空"})
        return jsonify({"ok": True, "field": field, "values": values, "count": len(values), "skipped": skipped})

    @app.post("/api/accounts/export-table")
    def api_accounts_export_table():
        """按「邮箱 / 密码 / 2FA / 下个账单 / 注册代理 / 编号」导出 Excel(.xlsx) 或 CSV(.csv)。

        Body:
          - format: "xlsx"（默认，兼容 "excel"）或 "csv"
          - account_ids / ids: 可选；传非空数组时仅导出选中账号，否则导出当前筛选条件下的全部账号
          - archived / plan / codex_status / totp_status / seat / q / date_from / date_to: 筛选条件
          - prepare: true 时写入一次性下载缓存并返回 {download_url, filename, count, format}
        """
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        from core.spreadsheet_export import (
            build_account_export_rows,
            render_accounts_csv,
            render_accounts_xlsx,
        )

        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400

        raw_fmt = str(data.get("format") or "xlsx").strip().lower()
        if raw_fmt in ("xlsx", "excel"):
            fmt = "xlsx"
        elif raw_fmt == "csv":
            fmt = "csv"
        else:
            return jsonify({"ok": False, "error": "format 仅支持 xlsx 或 csv"}), 400

        ids = data.get("account_ids")
        if ids is None:
            ids = data.get("ids")

        accounts: list[dict] = []
        selected_mode = False
        if isinstance(ids, list) and len(ids) > 0:
            selected_mode = True
            if len(ids) > 50000:
                return jsonify({"ok": False, "error": "单次最多导出 50000 个账号"}), 400
            seen: set[int] = set()
            for raw in ids:
                try:
                    acc_id = int(raw)
                except (TypeError, ValueError):
                    continue
                if acc_id in seen:
                    continue
                seen.add(acc_id)
                acc = db.get_account(acc_id)
                if acc:
                    accounts.append(acc)
        else:
            archived = str(data.get("archived", "0") or "0").lower()
            plan_filter = str(data.get("plan", "") or "").lower()
            codex_filter = str(data.get("codex_status", "") or "").strip().lower()
            totp_filter = str(
                data.get("totp_status")
                or data.get("totp_filter")
                or data.get("twofa_status")
                or ""
            ).strip().lower()
            q = str(data.get("q", "") or "").strip()
            date_from = str(data.get("date_from", "") or "").strip() or None
            date_to = str(data.get("date_to", "") or "").strip() or None
            seat_filter = str(data.get("seat", "") or "").strip().lower()
            accounts = db.list_accounts(
                limit=50000,
                archived=archived,
                plan_filter=plan_filter,
                codex_filter=codex_filter,
                q=q,
                date_from=date_from,
                date_to=date_to,
                totp_filter=totp_filter,
                seat_filter=seat_filter,
            )

        if not accounts:
            return jsonify({"ok": False, "error": "没有可导出的账号"}), 400

        proxy_names = _proxy_name_map()
        table_rows = build_account_export_rows(
            accounts,
            proxy_name_fn=lambda row: _registration_proxy_name(row, proxy_names),
        )
        now_sgt = _dt.now(_tz(_td(hours=8)))
        prefix = "accounts-selected" if selected_mode else "accounts-export"
        if fmt == "xlsx":
            content = render_accounts_xlsx(table_rows)
            filename = f"{prefix}-{now_sgt.strftime('%Y%m%d-%H%M%S')}.xlsx"
            mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            content = render_accounts_csv(table_rows)
            filename = f"{prefix}-{now_sgt.strftime('%Y%m%d-%H%M%S')}.csv"
            mimetype = "text/csv; charset=utf-8"

        if data.get("prepare"):
            download_id = _put_prepared_download(content, filename, mimetype)
            return jsonify({
                "ok": True,
                "prepared": True,
                "download_id": download_id,
                "download_url": f"/api/downloads/{download_id}",
                "filename": filename,
                "format": fmt,
                "count": len(table_rows),
            })

        return Response(
            content,
            mimetype=mimetype,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(content)),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "X-Download-Options": "noopen",
            },
        )

    @app.post("/api/accounts/import-seat")
    def api_accounts_import_seat():
        """
        批量导入席位账号（已注册好的现成账号），每行：

            邮箱----密码----https://xxx/2FA#密钥

        分隔符兼容 ---- 与 ====；第 3 段 2FA 支持“链接#密钥”“2FA:密钥”或裸密钥，
        缺省时允许只有 邮箱----密码 两段。导入后默认从代理池随机分配注册代理
        （proxy_used），与注册流程 pick_proxy() 同源。
        """
        data = request.get_json(silent=True) or {}
        text = str(data.get("text") or "")
        assign_proxy = data.get("assign_proxy", True)
        assign_proxy = assign_proxy if isinstance(assign_proxy, bool) else str(assign_proxy).strip().lower() not in {"0", "false", "no", "off"}
        auto_warmup = data.get("auto_warmup", True)
        auto_warmup = auto_warmup if isinstance(auto_warmup, bool) else str(auto_warmup).strip().lower() not in {"0", "false", "no", "off"}

        email_re = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

        def _parse_totp_segment(segment: str) -> str:
            seg = (segment or "").strip()
            if not seg:
                return ""
            if "#" in seg:
                seg = seg.split("#", 1)[1].strip()
            elif seg.lower().startswith("2fa:"):
                seg = seg[4:].strip()
            return seg.upper()

        records = []
        errors = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "----" in line:
                parts = line.split("----")
            elif "====" in line:
                parts = line.split("====")
            else:
                errors.append({"line": line[:120], "reason": "缺少 ---- 分隔符"})
                continue
            parts = [p.strip() for p in parts]
            email = parts[0]
            password = parts[1] if len(parts) > 1 else ""
            if not email_re.match(email):
                errors.append({"line": line[:120], "reason": "邮箱格式不正确"})
                continue
            if not password:
                errors.append({"line": line[:120], "reason": "缺少密码段"})
                continue
            totp_secret = _parse_totp_segment(parts[2]) if len(parts) > 2 else ""
            records.append({
                "email": email,
                "password": password,
                "totp_secret": totp_secret,
                "original_line": line,
            })

        if not records:
            hint = "；".join(e["reason"] for e in errors[:3]) if errors else ""
            return jsonify({"ok": False, "error": f"未解析到有效行（每行：邮箱----密码----2FA链接#密钥）{('：' + hint) if hint else ''}"}), 400

        inserted, skipped, proxied, inserted_rows = db.import_seat_accounts(records, assign_proxy=assign_proxy)
        # 导入成功后自动预热：按注册代理分组串行执行查活（登录拿 AT + 同会话查席位）。
        # 预热入队失败不影响导入结果。
        warmup = None
        if inserted_rows and auto_warmup:
            try:
                from core import seat_warmup_service

                warmup = seat_warmup_service.enqueue_seat_warmup(inserted_rows)
            except Exception as exc:
                logger.exception("席位账号预热入队失败")
                warmup = {"queued": 0, "groups": 0, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        return jsonify({
            "ok": True,
            "parsed": len(records),
            "inserted": inserted,
            "skipped": skipped,
            "proxied": proxied,
            "assign_proxy": assign_proxy,
            "warmup": warmup,
            "errors": errors,
        })

    @app.get("/api/accounts/seat-warmup-status")
    def api_seat_warmup_status():
        """席位账号导入后自动预热（查活+查席位）的内存调度进度。"""
        from core import seat_warmup_service

        return jsonify({"ok": True, **seat_warmup_service.warmup_status()})

    @app.post("/api/accounts/<int:acc_id>/archive")
    def api_account_archive(acc_id: int):
        """归档/取消归档一个账号。Body {archived: true|false}。"""
        data = request.get_json(silent=True) or {}
        archived = bool(data.get("archived", True))
        updated = db.archive_account(acc_id=acc_id, archived=archived)
        if not updated:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "updated": True, "id": acc_id, "archived": archived})

    @app.post("/api/accounts/archive-bulk")
    def api_accounts_archive_bulk():
        """批量归档/取消归档账号。Body {account_ids:[...], archived:true|false}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        archived = bool(data.get("archived", True))
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多归档 5000 个账号"}), 400
        account_ids = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)
        updated, db_skipped = db.archive_accounts(account_ids=account_ids, archived=archived)
        skipped.extend(db_skipped)
        return jsonify({"ok": True, "updated": updated, "updated_count": len(updated), "archived": archived, "skipped": skipped})

    @app.post("/api/accounts/<int:acc_id>/delete")
    def api_account_delete(acc_id: int):
        """删除一个已注册账号记录。只删除本地保存的账号/token记录，不改邮箱池状态。"""
        deleted = db.delete_account(acc_id=acc_id)
        if not deleted:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "deleted": True})

    @app.post("/api/accounts/delete-deactivated")
    def api_accounts_delete_deactivated():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("archived") not in ("0", "only", "all"):
            return jsonify({"ok": False, "error": "请指定 archived：0、only 或 all"}), 400
        deleted = db.delete_deactivated_accounts(archived=data["archived"])
        return jsonify({"ok": True, "deleted_count": deleted})

    @app.post("/api/accounts/delete-bulk")
    def api_accounts_delete_bulk():
        """批量删除已注册账号记录。Body {account_ids: [...]} 或 {ids: [...]}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多删除 5000 个账号"}), 400
        account_ids = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)
        deleted, db_skipped = db.delete_accounts(account_ids=account_ids)
        skipped.extend(db_skipped)
        return jsonify({
            "ok": True,
            "deleted": deleted,
            "deleted_count": len(deleted),
            "skipped": skipped,
        })

    @app.post("/api/accounts/<int:acc_id>/note")
    def api_account_note(acc_id: int):
        """更新单个已注册账号备注。Body {note: "..."}，空字符串表示清空。"""
        data = request.get_json(silent=True) or {}
        note = str(data.get("note") or "")
        if len(note) > 2000:
            return jsonify({"ok": False, "error": "备注最多 2000 个字符"}), 400
        updated = db.update_account_note(acc_id=acc_id, note=note)
        if not updated:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "updated": True, "id": acc_id, "note": note})

    @app.post("/api/accounts/<int:acc_id>/totp-setup")
    def api_account_totp_setup(acc_id: int):
        """为单个账号开启 2FA/TOTP，成功后自动把 secret 写回账号记录。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        token = str(acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        if bool(acc.get("totp_secret")):
            return jsonify({"ok": False, "error": "该账号已经开启 2FA"}), 400

        try:
            from core import twofa_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"2FA 服务加载失败：{type(exc).__name__}: {exc}"}), 503

        queued = twofa_service.enqueue_account_totp_setup(
            account_id=acc_id,
            email=str(acc.get("email") or ""),
            access_token=token,
            trigger="manual",
            proxy=str(acc.get("proxy_used") or "") or None,
        )
        queued_payload = {k: v for k, v in queued.items() if k != "future"}
        if queued.get("busy"):
            return jsonify({"ok": False, **queued_payload}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued_payload}), 503
        return jsonify({
            "ok": True,
            "started": True,
            "queue": twofa_service.queue_settings(),
            **queued_payload,
        }), 202

    @app.post("/api/accounts/<int:acc_id>/password-backfill")
    def api_account_password_backfill(acc_id: int):
        """给无密码账号补设 ChatGPT 登录密码（忘记密码邮件流）。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        email = str(acc.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "该账号没有邮箱"}), 400
        source = str(acc.get("email_source") or "").strip().lower()
        if source and source not in {"outlook"}:
            return jsonify({"ok": False, "error": "补密码暂只支持 outlook/hotmail 邮箱"}), 400
        from core.db import _extract_registration_password
        if _extract_registration_password(acc):
            return jsonify({"ok": False, "error": "该账号已有登录密码"}), 400

        try:
            from core import password_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"补密码服务加载失败：{type(exc).__name__}: {exc}"}), 503

        body = request.get_json(silent=True) or {}
        override_proxy = password_service._normalize_proxy(body.get("proxy")) if body.get("proxy") else None
        queued = password_service.enqueue_account_password_backfill(
            account_id=acc_id,
            email=email,
            trigger="manual",
            proxy=override_proxy or str(acc.get("proxy_used") or "") or None,
            email_source=source or None,
        )
        queued_payload = {k: v for k, v in queued.items() if k != "future"}
        if queued.get("busy"):
            return jsonify({"ok": False, **queued_payload}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued_payload}), 503
        return jsonify({
            "ok": True,
            "started": True,
            "queue": password_service.queue_settings(),
            **queued_payload,
        }), 202

    @app.post("/api/accounts/password-backfill-bulk")
    def api_accounts_password_backfill_bulk():
        """批量补密码。Body {account_ids:[...]}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多 500 个账号"}), 400
        try:
            from core import password_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"补密码服务加载失败：{type(exc).__name__}: {exc}"}), 503
        from core.db import _extract_registration_password

        started, busy, failed = [], [], []
        seen = set()
        for raw_id in ids:
            try:
                acc_id = int(raw_id)
            except (TypeError, ValueError):
                failed.append({"id": raw_id, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                failed.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = str(acc.get("email") or "").strip()
            source = str(acc.get("email_source") or "").strip().lower()
            if not email:
                failed.append({"id": acc_id, "reason": "邮箱为空"})
                continue
            if source and source not in {"outlook"}:
                failed.append({"id": acc_id, "reason": "暂只支持 outlook/hotmail"})
                continue
            if _extract_registration_password(acc):
                failed.append({"id": acc_id, "reason": "已有密码"})
                continue
            queued = password_service.enqueue_account_password_backfill(
                account_id=acc_id,
                email=email,
                trigger="manual_bulk",
                proxy=str(acc.get("proxy_used") or "") or None,
                email_source=source or None,
            )
            public = {k: v for k, v in queued.items() if k != "future"}
            if queued.get("accepted"):
                started.append({"id": acc_id, "email": email, **public})
            elif queued.get("busy"):
                busy.append({"id": acc_id, "email": email, **public})
            else:
                failed.append({"id": acc_id, "email": email, "reason": queued.get("error") or "入队失败"})
        return jsonify({
            "ok": True,
            "started": started,
            "busy": busy,
            "failed": failed,
            "started_count": len(started),
            "busy_count": len(busy),
            "failed_count": len(failed),
            "queue": password_service.queue_settings(),
        }), 202

    @app.get("/api/accounts/password-backfill-log")
    def api_account_password_backfill_log():
        email = str(request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 必填"}), 400
        acc = db.get_account_by_email(email)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            from core import password_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"补密码服务加载失败：{type(exc).__name__}: {exc}"}), 503
        p = password_service.log_path(email)
        running = str(acc.get("password_backfill_status") or "") in {"queued", "running"} \
            or password_service.is_running(int(acc.get("id") or 0))
        data = _read_log_tail(p, max_bytes=80_000, default_running=running)
        data["running"] = bool(data.get("running") or running)
        return jsonify(data)

    @app.get("/api/accounts/card-rebind-cards")
    def api_card_rebind_cards():
        """换绑目标卡列表：黑名单 VCC 卡（默认）+ 自有卡池。"""
        try:
            from core import card_rebind_service as svc
        except Exception as exc:
            return jsonify({"ok": False, "error": f"换绑服务加载失败：{type(exc).__name__}: {exc}"}), 503
        items = []
        bl = svc._blacklist_last4s()
        default_id = ""
        try:
            from core.vcc_client import build_client_from_config
            client = build_client_from_config()
            for c in client.list_cards() or []:
                if not client._is_active(c):
                    continue
                last4 = str(c.get("last4") or "")
                if last4 not in bl:
                    continue
                cid = str(c.get("cardId") or "")
                items.append({"card_id": cid, "label": f"VCC-{last4}（黑名单牺牲卡）",
                              "source": "vcc_blacklist"})
                if not default_id:
                    default_id = cid
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取黑名单 VCC 卡失败：%s", str(exc)[:120])
        try:
            from core.custom_card_store import list_cards as pool_cards
            for c in pool_cards(only_enabled=True) or []:
                items.append({"card_id": c.get("card_id"),
                              "label": f"{c.get('label') or c.get('mask')}（自有卡）",
                              "source": "custom"})
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取自有卡池失败：%s", str(exc)[:120])
        return jsonify({"ok": True, "cards": items, "default_card_id": default_id,
                        "blacklist": sorted(bl)})

    @app.post("/api/accounts/<int:acc_id>/card-rebind")
    def api_account_card_rebind(acc_id: int):
        """给已订阅账号换绑付款卡（加黑名单卡设默认+删旧卡）。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        email = str(acc.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "该账号没有邮箱"}), 400
        if not str(acc.get("access_token") or "").strip():
            return jsonify({"ok": False, "error": "该账号没有 access_token，无法定位工作区"}), 400
        from core.db import _extract_registration_password
        if not _extract_registration_password(acc):
            return jsonify({"ok": False, "error": "该账号没有登录密码，请先执行「补密码」"}), 400

        body = request.get_json(silent=True) or {}
        card_id = str(body.get("card_id") or "").strip()
        skip_last4s = body.get("skip_last4s") or None
        try:
            from core import card_rebind_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"换绑服务加载失败：{type(exc).__name__}: {exc}"}), 503

        queued = card_rebind_service.enqueue_account_card_rebind(
            account_id=acc_id, email=email, card_id=card_id, trigger="manual",
            proxy=card_rebind_service._normalize_proxy(body.get("proxy"))
            or str(acc.get("proxy_used") or "") or None,
            skip_last4s=skip_last4s,
        )
        queued_payload = {k: v for k, v in queued.items() if k != "future"}
        if queued.get("busy"):
            return jsonify({"ok": False, **queued_payload}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued_payload}), 503
        return jsonify({
            "ok": True, "started": True,
            "queue": card_rebind_service.queue_settings(),
            **queued_payload,
        }), 202

    @app.post("/api/accounts/card-rebind-bulk")
    def api_accounts_card_rebind_bulk():
        """批量换绑。Body {account_ids:[...], card_id?}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        card_id = str(data.get("card_id") or "").strip()
        skip_last4s = data.get("skip_last4s") or None
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多 500 个账号"}), 400
        try:
            from core import card_rebind_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"换绑服务加载失败：{type(exc).__name__}: {exc}"}), 503
        from core.db import _extract_registration_password

        started, busy, failed = [], [], []
        seen = set()
        for raw_id in ids:
            try:
                acc_id = int(raw_id)
            except (TypeError, ValueError):
                failed.append({"id": raw_id, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                failed.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = str(acc.get("email") or "").strip()
            if not email or not str(acc.get("access_token") or "").strip():
                failed.append({"id": acc_id, "reason": "缺邮箱或 access_token"})
                continue
            if not _extract_registration_password(acc):
                failed.append({"id": acc_id, "reason": "没有密码，先补密码"})
                continue
            queued = card_rebind_service.enqueue_account_card_rebind(
                account_id=acc_id, email=email, card_id=card_id, trigger="manual_bulk",
                proxy=str(acc.get("proxy_used") or "") or None,
                skip_last4s=skip_last4s,
            )
            public = {k: v for k, v in queued.items() if k != "future"}
            if queued.get("accepted"):
                started.append({"id": acc_id, "email": email, **public})
            elif queued.get("busy"):
                busy.append({"id": acc_id, "email": email, **public})
            else:
                failed.append({"id": acc_id, "email": email, "reason": queued.get("error") or "入队失败"})
        return jsonify({
            "ok": True, "started": started, "busy": busy, "failed": failed,
            "started_count": len(started), "busy_count": len(busy), "failed_count": len(failed),
            "queue": card_rebind_service.queue_settings(),
        }), 202

    @app.get("/api/accounts/card-rebind-log")
    def api_account_card_rebind_log():
        email = str(request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 必填"}), 400
        acc = db.get_account_by_email(email)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            from core import card_rebind_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"换绑服务加载失败：{type(exc).__name__}: {exc}"}), 503
        p = card_rebind_service.log_path(email)
        running = str(acc.get("card_rebind_status") or "") in {"queued", "running"} \
            or card_rebind_service.is_running(int(acc.get("id") or 0))
        data = _read_log_tail(p, max_bytes=80_000, default_running=running)
        data["running"] = bool(data.get("running") or running)
        return jsonify(data)

    @app.post("/api/accounts/<int:acc_id>/totp-rotate")
    def api_account_totp_rotate(acc_id: int):
        """更换已开启的 2FA/TOTP 密钥（登录后立即 enroll 新密钥并激活）。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        if not str(acc.get("totp_secret") or "").strip():
            return jsonify({"ok": False, "error": "该账号未开启 2FA，没有可更换的密钥"}), 400

        try:
            from core import totp_rotate_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"换密钥服务加载失败：{type(exc).__name__}: {exc}"}), 503
        if totp_rotate_service.is_running(acc_id):
            return jsonify({"ok": False, "error": "该账号正在更换密钥，请勿重复触发"}), 409

        # 跑在后台线程：登录+enroll 全程可能要 1-5 分钟（含出口轮换），同步等待会卡住前端
        import threading

        def _run():
            try:
                totp_rotate_service.rotate_totp_secret(acc_id, trigger="manual")
            except Exception:  # noqa: BLE001 - 结果已由服务内部写日志/返回
                import logging
                logging.getLogger(__name__).exception("[换密钥] 后台线程异常: #%s", acc_id)

        threading.Thread(target=_run, name=f"totp-rotate-{acc_id}", daemon=True).start()
        return jsonify({"ok": True, "started": True, "id": acc_id,
                        "email": acc.get("email"),
                        "message": "已开始更换密钥：完成后 2FA 列的密钥会更新，可在「2FA日志」查看进度"}), 202

    @app.post("/api/accounts/totp-rotate-bulk")
    def api_accounts_totp_rotate_bulk():
        """批量更换 2FA 密钥。Body {account_ids:[...]}。逐个串行执行。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 100:
            return jsonify({"ok": False, "error": "单次最多提交 100 个账号"}), 400

        try:
            from core import totp_rotate_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"换密钥服务加载失败：{type(exc).__name__}: {exc}"}), 503

        targets, skipped = [], []
        seen: set[int] = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            if not str(acc.get("totp_secret") or "").strip():
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "未开启 2FA"})
                continue
            if totp_rotate_service.is_running(acc_id):
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "正在更换中"})
                continue
            targets.append(acc_id)

        if not targets:
            return jsonify({"ok": False, "error": "没有可更换的账号", "skipped": skipped}), 400

        import threading

        def _run():
            import logging
            log = logging.getLogger(__name__)
            log.info("[换密钥] 批量开始：%s", targets)
            # 串行：换密钥要登录 OpenAI，并发多路同时登会互相把出口打限流
            for acc_id in targets:
                try:
                    res = totp_rotate_service.rotate_totp_secret(acc_id, trigger="manual_bulk")
                    log.info("[换密钥] 批量项 #%s -> %s", acc_id,
                             "成功" if res.get("ok") else f"失败：{res.get('error')}")
                except Exception:  # noqa: BLE001
                    log.exception("[换密钥] 批量项 #%s 异常", acc_id)
                # 账号间隔：连续登录容易触发风控
                import time as _t
                _t.sleep(30)
            log.info("[换密钥] 批量结束：%s", targets)

        threading.Thread(target=_run, name="totp-rotate-bulk", daemon=True).start()
        return jsonify({"ok": True, "started": True,
                        "started_count": len(targets), "targets": targets,
                        "skipped": skipped}), 202

    @app.post("/api/accounts/<int:acc_id>/change-email")
    def api_account_change_email(acc_id: int):
        """给单个账号排队换绑邮箱。Body {source}."""
        data = request.get_json(silent=True) or {}
        source = str(data.get("source") or "").strip().lower()
        allowed = {"outlook", "generic_api", "imap", "akmoz", "cloudflare_domain", "cloudflare", "gptmail", "mailnest", "cloudmail", "remail", "xigua", "mailcode"}
        if source not in allowed:
            return jsonify({"ok": False, "error": "请选择有效的邮箱来源"}), 400
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        if not str(acc.get("access_token") or "").strip():
            return jsonify({"ok": False, "error": "账号缺少 access_token，请先查活刷新 AT"}), 400
        from core import email_change_service
        result = email_change_service.enqueue(acc_id, source, trigger="manual")
        public = {k: v for k, v in result.items() if k != "future"}
        return jsonify({"ok": bool(result.get("accepted")), **public}), (202 if result.get("accepted") else 409)

    @app.post("/api/accounts/change-email-bulk")
    def api_accounts_change_email_bulk():
        """批量换绑邮箱。Body {account_ids:[...], source}."""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        source = str(data.get("source") or "").strip().lower()
        allowed = {"outlook", "generic_api", "imap", "akmoz", "cloudflare_domain", "cloudflare", "gptmail", "mailnest", "cloudmail", "remail", "xigua", "mailcode"}
        if source not in allowed:
            return jsonify({"ok": False, "error": "请选择有效的邮箱来源"}), 400
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提交 500 个账号"}), 400
        from core import email_change_service
        started, skipped = [], []
        seen_ids: set[int] = set()
        for raw_id in ids:
            try:
                acc_id = int(raw_id)
            except (TypeError, ValueError):
                skipped.append({"id": raw_id, "reason": "ID 非法"})
                continue
            if acc_id in seen_ids:
                continue
            seen_ids.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            if not str(acc.get("access_token") or "").strip():
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "缺少 access_token"})
                continue
            result = email_change_service.enqueue(acc_id, source, trigger="manual_bulk")
            if result.get("accepted"):
                started.append({"id": acc_id, "email": acc.get("email"), "status": "queued"})
            else:
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": result.get("error")})
        return jsonify({"ok": True, "started": started, "started_count": len(started), "skipped": skipped}), 202

    @app.post("/api/accounts/totp-setup-bulk")
    def api_accounts_totp_setup_bulk():
        """批量把账号 2FA/TOTP 设置任务加入后台队列。Body {account_ids:[...]}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提交 500 个账号"}), 400

        account_ids = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)

        accounts = []
        for acc_id in account_ids:
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = str(acc.get("email") or "").strip()
            token = str(acc.get("access_token") or "").strip()
            if not token:
                skipped.append({"id": acc_id, "email": email, "reason": "缺少 access_token"})
                continue
            if str(acc.get("totp_secret") or "").strip():
                skipped.append({"id": acc_id, "email": email, "reason": "该账号已经开启 2FA"})
                continue
            if not email:
                skipped.append({"id": acc_id, "reason": "邮箱为空"})
                continue
            accounts.append(acc)

        try:
            from core import twofa_service
        except Exception as exc:
            return jsonify({"ok": False, "error": f"2FA 服务加载失败：{type(exc).__name__}: {exc}"}), 503

        started = []
        busy = []
        failed = []
        for acc in accounts:
            acc_id = int(acc.get("id") or 0)
            email = str(acc.get("email") or "").strip()
            try:
                queued = twofa_service.enqueue_account_totp_setup(
                    account_id=acc_id,
                    email=email,
                    access_token=str(acc.get("access_token") or "").strip(),
                    trigger="manual_bulk",
                    proxy=str(acc.get("proxy_used") or "") or None,
                )
            except Exception as exc:
                failed.append({
                    "id": acc_id,
                    "email": email,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue

            # Future 对象不可 JSON 序列化；批量接口只返回队列结果摘要。
            public_result = {k: v for k, v in queued.items() if k != "future"}
            item = {"id": acc_id, "email": email, **public_result}
            if queued.get("accepted"):
                item["status"] = "queued"
                started.append(item)
            elif queued.get("busy"):
                busy.append(item)
            else:
                failed.append(item)

        return jsonify({
            "ok": True,
            "message": f"已入队 {len(started)} 个 2FA 设置任务",
            "started": started,
            "started_count": len(started),
            "busy": busy,
            "busy_count": len(busy),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
            "queue": twofa_service.queue_settings(),
        }), 202

    @app.post("/api/accounts/note-bulk")
    def api_accounts_note_bulk():
        """批量更新已注册账号备注。Body {account_ids: [...], note: "..."}，空字符串表示清空。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        note = str(data.get("note") or "")
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多备注 5000 个账号"}), 400
        if len(note) > 2000:
            return jsonify({"ok": False, "error": "备注最多 2000 个字符"}), 400

        account_ids = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)
        updated, db_skipped = db.update_accounts_note(account_ids=account_ids, note=note)
        skipped.extend(db_skipped)
        return jsonify({
            "ok": True,
            "updated": updated,
            "updated_count": len(updated),
            "skipped": skipped,
            "skipped_count": len(skipped),
        })

    @app.get("/api/accounts/inspections")
    def api_account_inspections():
        try:
            page = int(request.args.get("page", 1))
            if not 1 <= page <= 1 + (2**63 - 1) // 20:
                raise ValueError("page 超出范围")
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "page 必须为正整数且不能超出范围"}), 400
        return jsonify({"ok": True, **account_inspection_service.list_inspections(limit=20, offset=(page - 1) * 20)})

    @app.get("/api/accounts/inspections/<int:inspection_id>/failures")
    def api_account_inspection_failures(inspection_id):
        try:
            page = int(request.args.get("page", 1))
            if not 1 <= page <= 1 + (2**63 - 1) // 20:
                raise ValueError("page 超出范围")
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "page 必须为正整数且不能超出范围"}), 400
        result = db.list_account_inspection_failures(inspection_id, limit=20, offset=(page - 1) * 20)
        if result is None:
            return jsonify({"ok": False, "error": "巡检任务不存在"}), 404
        return jsonify({"ok": True, **result})

    @app.post("/api/accounts/inspections")
    def api_start_account_inspection():
        data = request.get_json(silent=True)
        if request.get_data() and not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是有效的 JSON 对象"}), 400
        try:
            run, created = account_inspection_service.start_inspection(
                workers=(data or {}).get("workers", account_inspection_service.DEFAULT_WORKERS),
                archived=(data or {}).get("archived", "0"),
                **({key: data[key] for key in ("mode", "date_from", "date_to") if key in data} if data else {}))
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": created, "task": run,
                        "error": "" if created else "有未完成的巡检任务，请等待完成"}), 202 if created else 409

    @app.post("/api/accounts/check-live-bulk")
    def api_accounts_check_live_bulk():
        """批量查活：加入后台队列；协议 BrowserSession 指纹环境重新登录并刷新最新 AT。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多查活 500 个账号"}), 400

        account_ids: list[int] = []
        skipped: list[dict] = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)

        accounts = []
        for acc_id in account_ids:
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = str(acc.get("email") or "").strip()
            if not email:
                skipped.append({"id": acc_id, "reason": "邮箱为空"})
                continue
            accounts.append(acc)

        started = []
        busy_count = 0
        failed = []
        for acc in accounts:
            acc_id = int(acc.get("id") or 0)
            email = str(acc.get("email") or "")
            queued = live_check_service.enqueue_account_live_check(
                account_id=acc_id,
                email=email,
                trigger="manual",
                # 查活按“查套餐”同一套网络选路：
                # PLAN_CHECK_PROXY_MODE / PLAN_CHECK_PROXY / PROXY_POOL。
                # 不复用账号注册时的 proxy_used，避免旧注册出口被 CF 403 后一直失败。
                proxy=None,
            )
            if queued.get("accepted"):
                started.append({"id": acc_id, "email": email, "status": "queued"})
            elif queued.get("busy"):
                busy_count += 1
                skipped.append({"id": acc_id, "email": email, "reason": queued.get("error") or "正在查活"})
            else:
                failed.append({"id": acc_id, "email": email, "error": queued.get("error") or "入队失败"})

        return jsonify({
            "ok": True,
            "message": f"已入队 {len(started)} 个查活任务",
            "started": started,
            "started_count": len(started),
            "busy_count": busy_count,
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "queue": live_check_service.queue_settings(),
        }), 202


    @app.post("/api/accounts/check-plan")
    def api_account_check_plan():
        """把单账号套餐查询加入后台队列。Body {account_id|email, proxy?, timezone_offset_min?}"""
        data = request.get_json(silent=True) or {}
        acc_id = data.get("account_id") or data.get("id")
        email = (data.get("email") or "").strip()
        acc = None
        if acc_id is not None:
            try:
                acc = db.get_account(int(acc_id))
            except Exception:
                acc = None
        if acc is None and email:
            acc = db.get_account_by_email(email)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        account_id = int(acc.get("id"))
        queued = plan_check_service.enqueue_account_plan_check(
            account_id=account_id,
            email=acc.get("email") or "",
            access_token=token,
            trigger="manual",
            proxy=data.get("proxy") if "proxy" in data else None,
            timezone_offset_min=str(data.get("timezone_offset_min") or "-"),
        )
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({"ok": True, "started": True, **queued}), 202

    @app.post("/api/accounts/check-plan-bulk")
    def api_accounts_check_plan_bulk():
        """批量把套餐查询加入统一后台队列。Body {account_ids:[...], proxy?, timezone_offset_min?}"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多查询 500 个账号"}), 400
        # 与单账号查询保持一致：未传时使用独立网络策略。
        proxy = data.get("proxy") if "proxy" in data else None
        timezone_offset_min = str(data.get("timezone_offset_min") or "-")

        items = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            if not (acc.get("access_token") or "").strip():
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "缺少 access_token"})
                continue
            items.append(acc)

        started = []
        busy = []
        failed = []
        for acc in items:
            queued = plan_check_service.enqueue_account_plan_check(
                account_id=int(acc.get("id")),
                email=acc.get("email") or "",
                access_token=acc.get("access_token") or "",
                trigger="manual_bulk",
                proxy=proxy,
                timezone_offset_min=timezone_offset_min,
            )
            item = {"id": acc.get("id"), "email": acc.get("email"), **queued}
            if queued.get("accepted"):
                started.append(item)
            elif queued.get("busy"):
                busy.append(item)
            else:
                failed.append(item)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "busy": busy,
            "busy_count": len(busy),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }), 202

    @app.get("/api/extract-link/cdk")
    def api_extract_link_cdk():
        """查询当前配置或传入 CDK 的剩余次数。"""
        code = (request.args.get("code") or "").strip() or None
        try:
            return jsonify({"ok": True, **extract_link_service.query_cdk(cdk=code)})
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    def _is_extract_eligible(acc: dict) -> bool:
        plan = str(acc.get("current_plan_type") or acc.get("plan_type") or "").lower()
        return plan == "free" and bool(acc.get("plus_trial_eligible"))

    @app.post("/api/accounts/extract-link")
    def api_account_extract_link():
        """单账号提链。Body {account_id|id, link_type?, cdk?}。"""
        data = request.get_json(silent=True) or {}
        acc_id = data.get("account_id") or data.get("id")
        try:
            acc = db.get_account(int(acc_id))
        except Exception:
            acc = None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        if not _is_extract_eligible(acc):
            return jsonify({"ok": False, "error": "仅支持 free(可Plus试用) 账号提链；请先查询套餐确认资格"}), 400
        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        try:
            queued = extract_link_service.enqueue_account_extract(
                account_id=int(acc.get("id")),
                email=acc.get("email") or "",
                access_token=token,
                trigger="manual",
                link_type=data.get("link_type"),
                cdk=data.get("cdk"),
            )
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({"ok": True, "started": True, **{k: v for k, v in queued.items() if k != "future"}}), 202


    @app.post("/api/accounts/pay/start")
    def api_account_pay_start():
        """生成长链并在服务端填好支付表单，停在确认前。

        浏览器跑在服务端：填表和提交走账号注册时的代理，取卡号走 VCC 接口
        则必须直连（IP 白名单），两条路互不影响。
        """
        data = request.get_json(silent=True) or {}
        try:
            acc = db.get_account(int(data.get("account_id") or data.get("id")))
        except Exception:
            acc = None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404

        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有有效的 access_token"}), 400

        try:
            from config import vcc as vcc_cfg
            from core.vcc_pay_session import start_session
        except Exception as exc:
            return jsonify({"ok": False, "error": f"支付模块不可用：{exc}"}), 500

        # 弹窗可以按次指定卡和账单地址，不改全局配置
        run_cfg = _build_pay_cfg(vcc_cfg, data)

        # 余额不够就在生成长链之前停下，免得白白消耗一个优惠码。
        # 自定义卡不走这套：它不在 VCC 名下，查余额会报"卡片不存在"，
        # 更没法从 VCC 账户划钱进去，钱够不够只有卡主自己知道。
        funds_info = None
        from core.custom_card_store import is_custom_id
        _card_id_req = (run_cfg.VCC_CARD_ID or "").strip()
        if is_custom_id(_card_id_req):
            funds_info = {"ok": True, "skipped": True, "source": "custom",
                          "message": "自定义卡不由 VCC 托管，跳过余额检查与自动充值"}
            logger.info("[pay] 使用自定义卡 %s，跳过余额检查", _card_id_req)
        elif bool(data.get("check_funds", True)):
            try:
                from core.vcc_client import build_client_from_config
                from core.vcc_funds import InsufficientFunds, ensure_funds

                card_id = _card_id_req
                client = build_client_from_config()
                if not card_id:
                    from core.auto_subscribe_scheduler import pick_vcc_card_for_payment
                    picked = pick_vcc_card_for_payment(client)
                    card_id = str(picked.get("cardId") or "")
                    if card_id:
                        run_cfg.VCC_CARD_ID = card_id
                check = ensure_funds(client, card_id, run_cfg)
                funds_info = check.as_dict()
                if check.recharged:
                    logger.warning("[pay] 支付前自动充值 %.2f USD 到卡 %s",
                                   check.recharged, card_id[:8])
            except InsufficientFunds as exc:
                return jsonify({"ok": False, "error": str(exc),
                                "stage": "funds"}), 400
            except Exception as exc:
                logger.exception("余额检查异常")
                return jsonify({"ok": False,
                                "error": f"余额检查失败：{type(exc).__name__}: {exc}",
                                "stage": "funds"}), 500

        url = (data.get("checkout_url") or "").strip()
        meta = {}
        if not url:
            try:
                from core.team_checkout_service import generate_team_checkout_link
                res = generate_team_checkout_link(
                    token=token,
                    proxy_address=data.get("proxy_address") or "",
                    workspace=data.get("workspace") or "MyTeam",
                    seats=int(data.get("seats") or 2),
                    country=data.get("country") or "EG",
                    currency=data.get("currency") or "",
                    promo_code=data.get("promo_code") or "",
                    use_1024proxy=bool(data.get("use_1024proxy", True)),
                    provider=data.get("provider") or "native",
                    account_id=int(acc["id"]),
                    account_email=acc.get("email"),
                    account_proxy=str(acc.get("proxy_used") or ""),
                    # 下面紧接着会起 pay-session 支付（会先登录注入 cookie）。
                    # 提链内置的裸 pay_checkout 没有登录态，打开只会落到
                    # /auth/login，白烧一张链，所以这里不付。
                    auto_pay=False,
                )
                if not res.get("ok"):
                    return jsonify({"ok": False,
                                    "error": res.get("error") or "生成长链接失败"}), 400
                url = res.get("url") or ""
                meta = {k: res.get(k) for k in
                        ("promo_used", "proxy_used", "country", "currency")}
                db.update_account_team_checkout(int(acc["id"]), {"url": url})
            except Exception as exc:
                logger.exception("生成 Team 长链接异常")
                return jsonify({"ok": False,
                                "error": f"{type(exc).__name__}: {exc}"}), 500

        proxy = ""
        if getattr(vcc_cfg, "VCC_USE_ACCOUNT_PROXY", True):
            proxy = str(acc.get("proxy_used") or "").strip()
            if not proxy:
                return jsonify({
                    "ok": False,
                    "error": "该账号没有记录注册代理，而配置要求支付走注册代理；"
                             "请在配置里关闭 VCC_USE_ACCOUNT_PROXY 或补上代理",
                }), 400
            # 探测发现本单代理打不开结账页时，前端会把能用的出口传回来。
            # 支付必须走这个出口，否则照样卡在等表单上。
            override = str(data.get("pay_proxy") or "").strip()
            # 人在弹窗里换出口时只传得到池里的名称（列表接口不下发密码）。
            # 出口对能否过 Stripe 风控有实际影响：同为美国，Aaitr-ATT 付不通
            # 而 Aaitr-Frontier 能通，所以要能逐单手动指定，停用的也允许。
            by_name = str(data.get("pay_proxy_name") or "").strip()
            if not override and by_name.startswith(_PAY_1024_PREFIX):
                # 结算货币和出口国家必须同区：EGP 单从美国出口打开会被拒，
                # 反之亦然。代理池里未必常备对应国家的节点，所以直接按
                # 本单的结算国家现取一个 1024proxy 出口。
                want_cc = (by_name[len(_PAY_1024_PREFIX):].strip().upper()
                           or str(data.get("country") or "").strip().upper()
                           or "EG")
                try:
                    from core.team_checkout_service import fetch_1024proxy_ips
                    mins = int(getattr(vcc_cfg, "VCC_1024PROXY_MINUTES", 0) or 0)
                    ips = fetch_1024proxy_ips(region=want_cc, num=4,
                                              minutes=mins)
                except Exception as exc:  # noqa: BLE001
                    return jsonify({
                        "ok": False,
                        "error": f"按 {want_cc} 取 1024proxy 出口失败：{exc}",
                    }), 400
                override = _first_proxy_in_country(ips, want_cc)
                if not override:
                    return jsonify({
                        "ok": False,
                        "error": f"1024proxy 没给出可用的 {want_cc} 出口，"
                                 f"请改选代理池里的节点或稍后重试",
                    }), 400
                logger.info("[pay] 账号 %s 按结算国家 %s 取 1024proxy 出口 %s",
                            acc.get("email"), want_cc, override)
            elif not override and by_name:
                override = proxy_pool.resolve_by_name(by_name)
                if not override:
                    return jsonify({
                        "ok": False,
                        "error": f"代理池里找不到出口「{by_name}」",
                    }), 400
            if override and override != proxy:
                logger.warning("[pay] 账号 %s 改用备用出口支付：%s",
                               acc.get("email"), override.split("@")[-1])
                proxy = override

        # 出口国家必须和结算国家一致，否则 Stripe 会以
        # "Payment was not approved" 拒付，且不扣款、不报明确错误。
        # 2026-11-18 #110 就栽在这：手动起支付没指定出口，用了账号记录里
        # 一个在加拿大的出口，而结算货币是 EGP（埃及）。
        mismatch = _exit_country_mismatch(proxy, _settlement_country())
        if mismatch:
            return jsonify({"ok": False, "error": mismatch}), 400

        try:
            # 复用已有长链时走不到生成分支，meta 为空；那种情况下用请求里手填的
            # 码兜底，否则这一单用掉的码仍然不会被登记。
            used_promo = (str(meta.get("promo_used") or "").strip()
                          or str(data.get("promo_code") or "").strip())
            sess = start_session(account_id=int(acc["id"]),
                                 email=str(acc.get("email") or ""),
                                 checkout_url=url, proxy=proxy, cfg=run_cfg,
                                 promo_code=used_promo)
        except RuntimeError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 409
        except Exception as exc:
            logger.exception("启动支付会话异常")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

        # 地址只在会话真正起来之后才存，免得把填错的地址也记进地址簿
        saved_address = None
        used_address_id = 0
        if data.get("save_address") and isinstance(data.get("billing"), dict):
            try:
                from core.billing_address_store import mark_used, save_address
                saved_address = save_address(data["billing"])
                if saved_address.get("id"):
                    used_address_id = int(saved_address["id"])
                    mark_used(used_address_id)
            except Exception as exc:
                logger.warning("保存账单地址失败：%s", exc)
        elif data.get("billing_address_id"):
            try:
                from core.billing_address_store import mark_used
                used_address_id = int(data["billing_address_id"])
                mark_used(used_address_id)
            except Exception:
                used_address_id = 0

        # 记下这次用的卡，下次开弹窗默认选中它。配置里的 VCC_CARD_ID 是全局
        # 兜底，换卡后每次还得手点一遍，实际用的那张才是更合理的默认值。
        try:
            used_card = str(data.get("card_id") or "").strip()
            if used_card:
                db.set_meta("pay_last_card_id", used_card)
                if used_address_id:
                    from core.billing_address_store import link_card_address
                    link_card_address(used_card, used_address_id)
        except Exception:
            logger.debug("记录上次支付卡片失败", exc_info=True)

        return jsonify({"ok": True, "url": url, "saved_address": saved_address,
                        "funds": funds_info, **meta, **sess.public()})

    @app.get("/api/pay/<sid>/status")
    def api_pay_status(sid):
        from core.vcc_pay_session import get_session
        sess = get_session(sid)
        if not sess:
            return jsonify({"ok": False, "error": "会话不存在或已过期"}), 404
        return jsonify({"ok": True, **sess.public()})

    @app.post("/api/pay/<sid>/confirm")
    def api_pay_confirm(sid):
        """人工确认后才真实提交扣款。"""
        from core.vcc_pay_session import (
            ST_AWAITING_CONFIRM, get_session, send_command,
        )
        sess = get_session(sid)
        if not sess:
            return jsonify({"ok": False, "error": "会话不存在或已过期"}), 404
        if sess.state != ST_AWAITING_CONFIRM:
            return jsonify({"ok": False,
                            "error": f"当前状态 {sess.state}，不可确认"}), 409
        if sess.gate_error:
            return jsonify({"ok": False,
                            "error": f"金额闸门未通过，拒绝提交：{sess.gate_error}"}), 409
        send_command(sid, "confirm")
        return jsonify({"ok": True, **sess.public()})

    @app.post("/api/pay/<sid>/otp")
    def api_pay_otp(sid):
        from core.vcc_pay_session import ST_AWAITING_OTP, get_session, send_command
        sess = get_session(sid)
        if not sess:
            return jsonify({"ok": False, "error": "会话不存在或已过期"}), 404
        if sess.state != ST_AWAITING_OTP:
            return jsonify({"ok": False,
                            "error": f"当前状态 {sess.state}，不需要验证码"}), 409
        code = str((request.get_json(silent=True) or {}).get("code") or "").strip()
        if not code:
            return jsonify({"ok": False, "error": "验证码为空"}), 400
        send_command(sid, "otp", code=code)
        return jsonify({"ok": True})

    @app.get("/api/pay/cards")
    def api_pay_cards():
        """列出可用卡，供支付前选择。

        VCC 接口的卡 + 本地登记的自定义卡，合并成一个列表。
        VCC 侧挂了也要把自定义卡返回，否则手头有卡却用不了。
        """
        cards = []
        vcc_error = ""
        client = None
        try:
            from core.vcc_client import VccError, build_client_from_config
            client = build_client_from_config()
            rows = client.list_cards()
        except Exception as exc:  # noqa: BLE001 - VCC 不可用不影响自定义卡
            rows = []
            vcc_error = f"{type(exc).__name__}: {exc}"
            logger.warning("查询 VCC 卡列表失败，仅返回自定义卡：%s", vcc_error)

        # 自动订阅的使用次数/成功订阅数/黑名单/静默拒付计数：调度器是唯一
        # 写入方（storage_meta 的 auto_sub_card_usage 发起计数、
        # auto_sub_card_success 成功计数、auto_sub_card_declines 拒付计数 +
        # AUTO_SUBSCRIBE_CARD_BLACKLIST 与 auto_sub_card_blacklist），
        # 卡池页要展示这几列。读不到就按全 0/不在黑名单，别挡住卡列表。
        try:
            from core.auto_subscribe_scheduler import (
                _CARD_DECLINES_KEY, _card_blacklist, _low_balance_threshold,
                _meta_json, card_success, card_usage,
            )
            usage = card_usage()
            success = card_success()
            blacklist = _card_blacklist()
            low_bal_threshold = _low_balance_threshold()
            declines = _meta_json(_CARD_DECLINES_KEY, {})
            if not isinstance(declines, dict):
                declines = {}
        except Exception:  # noqa: BLE001
            usage, success, blacklist, low_bal_threshold, declines = {}, {}, set(), 18.0, {}

        for r in rows:
            status = str(r.get("cardStatus") or "")
            try:
                balance = float(r.get("balance") or 0.0)
            except (TypeError, ValueError):
                balance = 0.0
            mask = str(r.get("cardNoMask") or "")
            tail4 = "".join(ch for ch in mask if ch.isdigit())[-4:]
            cards.append({
                "card_id": str(r.get("cardId") or ""),
                "mask": mask,
                "balance": balance,
                "status": status,
                "holder_id": r.get("holderId"),
                "holder_name": str(r.get("holderName") or ""),
                "card_bin": str(r.get("cardBin") or ""),
                "usable": status.upper() == "ACTIVE",
                "source": "vcc",
                "tail4": tail4,
                "auto_sub_used": usage.get(tail4, 0),
                "auto_sub_success": success.get(tail4, 0),
                "auto_sub_blacklist": tail4 in blacklist,
                "auto_sub_declines": int(declines.get(tail4) or 0),
                "currency": "USD",
            })

        try:
            from core.custom_card_store import list_cards as list_custom
            cards.extend(list_custom(only_enabled=True))
        except Exception as exc:  # noqa: BLE001
            logger.exception("读取自定义卡池失败")
            if not cards:
                return jsonify({"ok": False,
                                "error": f"{type(exc).__name__}: {exc}"}), 500

        account_balance = None
        if client is not None and not vcc_error:
            try:
                from core.auto_subscribe_scheduler import _query_account_balance
                account_balance = _query_account_balance(client)
            except Exception:  # noqa: BLE001
                account_balance = None

        cards.sort(key=lambda c: (not c["usable"], -c["balance"]))
        out = {
            "ok": True,
            "cards": cards,
            "account_balance": account_balance,
            "low_balance_threshold": low_bal_threshold,
        }
        if vcc_error:
            out["vcc_error"] = vcc_error
        return jsonify(out)

    @app.get("/api/pay/card-secrets")
    def api_pay_card_secrets():
        """取卡号/有效期/CVV，供手动支付时生成填表脚本。

        这是卡片三要素明文，只在人主动打开手动支付面板时才请求，不写日志。
        """
        card_id = (request.args.get("card_id") or "").strip()
        if not card_id:
            return jsonify({"ok": False, "error": "缺少 card_id"}), 400

        from core.custom_card_store import is_custom_id, local_id_of
        if is_custom_id(card_id):
            try:
                from core.custom_card_store import (CustomCardError, get_secrets,
                                                    mark_used)
                lid = local_id_of(card_id)
                sec = get_secrets(lid)
                mark_used(lid)
            except CustomCardError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 404
            except Exception as exc:
                logger.exception("取自定义卡密文异常")
                return jsonify({"ok": False,
                                "error": f"{type(exc).__name__}: {exc}"}), 500
            no = sec["card_number"]
            # VCC 分支返回两位年，这里也统一成两位：同一个接口两种格式的话，
            # 前端照着填会被 Stripe 的 MM / YY 框截断。
            exp_year = "".join(ch for ch in str(sec["exp_year"]) if ch.isdigit())[-2:]
            return jsonify({
                "ok": True,
                "number": no,
                "exp_month": sec["exp_month"],
                "exp_year": exp_year,
                "cvc": sec["cvv"],
                "holder_name": sec["holder_name"],
                "mask": f"{no[:6]}****{no[-4:]}" if len(no) > 10 else no,
            })

        try:
            from core.vcc_client import VccError, build_client_from_config
            client = build_client_from_config()
            card = client.pick_card(card_id=card_id, min_balance=0.0)
            sec = client.card_secrets(card_id)
        except VccError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502
        except Exception as exc:
            logger.exception("取卡片密文异常")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "ok": True,
            "number": str(sec.get("number") or ""),
            "exp_month": str(sec.get("exp_month") or ""),
            "exp_year": str(sec.get("exp_year") or ""),
            "cvc": str(sec.get("cvc") or ""),
            "holder_name": str(card.get("holderName") or ""),
            "mask": str(card.get("cardNoMask") or ""),
        })

    @app.get("/api/custom-cards")
    def api_custom_cards_list():
        """自定义卡池列表。不返回卡号明文和 CVV，只给掩码。"""
        try:
            from core.custom_card_store import list_cards
            return jsonify({"ok": True, "cards": list_cards()})
        except Exception as exc:
            logger.exception("读取自定义卡池失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/custom-cards")
    def api_custom_cards_add():
        """登记一张自定义卡。Body: card_no / exp_month / exp_year / cvv ..."""
        data = request.get_json(silent=True) or {}
        try:
            from core.custom_card_store import CustomCardError, add_card
            card = add_card(
                str(data.get("card_no") or ""),
                str(data.get("exp_month") or ""),
                str(data.get("exp_year") or ""),
                str(data.get("cvv") or ""),
                holder_name=str(data.get("holder_name") or ""),
                label=str(data.get("label") or ""),
                balance=data.get("balance") or 0.0,
                currency=str(data.get("currency") or "USD"),
                note=str(data.get("note") or ""),
            )
        except CustomCardError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("登记自定义卡失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500
        logger.info("[卡池] 新增自定义卡 %s", card.get("mask"))
        return jsonify({"ok": True, "card": card})

    @app.post("/api/custom-cards/<int:local_id>")
    def api_custom_cards_update(local_id: int):
        """改一张自定义卡。卡号不可改，要改就删了重加。"""
        data = request.get_json(silent=True) or {}
        fields = {k: v for k, v in data.items()
                  if k in ("exp_month", "exp_year", "cvv", "holder_name",
                           "label", "balance", "currency", "enabled", "note")}
        try:
            from core.custom_card_store import CustomCardError, update_card
            card = update_card(local_id, **fields)
        except CustomCardError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("修改自定义卡失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, "card": card})

    @app.post("/api/custom-cards/<int:local_id>/delete")
    def api_custom_cards_delete(local_id: int):
        try:
            from core.custom_card_store import delete_card
            ok = delete_card(local_id)
        except Exception as exc:
            logger.exception("删除自定义卡失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500
        if not ok:
            return jsonify({"ok": False, "error": "卡不存在"}), 404
        logger.info("[卡池] 删除自定义卡 local_id=%s", local_id)
        return jsonify({"ok": True})

    @app.get("/api/custom-cards/<int:local_id>/secrets")
    def api_custom_cards_secrets(local_id: int):
        """取卡片三要素明文，只在人主动查看时请求，不写日志。"""
        try:
            from core.custom_card_store import CustomCardError, get_secrets
            return jsonify({"ok": True, **get_secrets(local_id)})
        except CustomCardError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except Exception as exc:
            logger.exception("读取自定义卡密文失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/pay/manual-done")
    def api_pay_manual_done():
        """人在自己浏览器里付完后的收尾：登记优惠码、记卡和地址、查套餐。

        手动支付不经过会话状态机，这些记录原本会丢。
        """
        data = request.get_json(silent=True) or {}
        try:
            account_id = int(data.get("account_id") or 0)
        except (TypeError, ValueError):
            account_id = 0
        if not account_id:
            return jsonify({"ok": False, "error": "缺少 account_id"}), 400

        acc = db.get_account(account_id) or {}
        email = str(acc.get("email") or "")
        done = []

        promo = str(data.get("promo_code") or "").strip()
        if promo:
            try:
                from core.team_checkout_service import record_used_promo_code
                res = record_used_promo_code(promo, account_id=account_id,
                                             account_email=email)
                if res.get("ok"):
                    done.append({"inserted": "优惠码已入池",
                                 "updated": "优惠码已标记已用",
                                 "already_used": "优惠码此前已登记"}
                                .get(res.get("action"), "优惠码已登记"))
                else:
                    done.append(f"优惠码登记失败：{res.get('error')}")
            except Exception as exc:
                logger.warning("登记手动优惠码失败：%s", exc)
                done.append("优惠码登记异常")

        card_id = str(data.get("card_id") or "").strip()
        if card_id:
            try:
                db.set_meta("pay_last_card_id", card_id)
                addr_id = int(data.get("billing_address_id") or 0)
                if addr_id:
                    from core.billing_address_store import (link_card_address,
                                                            mark_used)
                    mark_used(addr_id)
                    link_card_address(card_id, addr_id)
                    done.append("已记住卡片与账单地址的对应")
            except Exception:
                logger.debug("记录手动支付卡片失败", exc_info=True)

        # 记支付时间。和自动支付走同一个函数：编号不在这里分配，
        # 因为此刻还不知道买到的是 5h 还是周限额，要等套餐查询回来。
        try:
            # 已有值时不覆盖，返回 False；这时说"已记录"是假话
            if db.set_account_paid_at(account_id):
                done.append("已记录支付时间")
            else:
                done.append("支付时间此前已记录")
        except Exception:
            logger.warning("记录手动支付时间失败", exc_info=True)
            done.append("记录支付时间失败")

        # 长链付过就作废，留着下次会提示"可复用"，拿它再付必然失败
        if str(acc.get("team_checkout_url") or "").strip():
            try:
                db.update_account_team_checkout(account_id, clear=True)
                done.append("已清掉用过的长链")
            except Exception:
                logger.warning("清长链失败", exc_info=True)
                done.append("清长链失败")

        token = str(acc.get("access_token") or "").strip()
        if token:
            # 和自动支付一样延迟再查：提交成功只代表扣款发出，OpenAI 侧
            # 写套餐有延迟，立刻查多半还是旧的 free，编号也就分不出来。
            try:
                from config import vcc as _vcc
                delay = max(0.0, float(
                    getattr(_vcc, "VCC_AUTO_PLAN_CHECK_DELAY", 30.0) or 0.0))
            except Exception:
                delay = 30.0

            def _delayed_plan_check(aid=account_id, mail=email, tok=token,
                                    wait=delay):
                if wait:
                    time.sleep(wait)
                try:
                    plan_check_service.enqueue_account_plan_check(
                        account_id=aid, email=mail, access_token=tok,
                        trigger="manual_pay")
                except Exception:
                    logger.warning("手动支付后入队套餐查询失败", exc_info=True)

            threading.Thread(target=_delayed_plan_check,
                             name=f"manual-pay-plan-{account_id}",
                             daemon=True).start()
            done.append(f"{int(delay)} 秒后自动查套餐" if delay else "套餐查询已入队")
        else:
            done.append("该账号无 access_token，无法自动查套餐")

        return jsonify({"ok": True, "message": "；".join(done) or "没有需要登记的内容"})

    @app.get("/api/pay/funds-check")
    def api_pay_funds_check():
        """只查不充：选完卡就告诉人够不够付、要不要充。"""
        card_id = (request.args.get("card_id") or "").strip()

        # 自定义卡不在 VCC 名下，查余额会报"卡片不存在"。它既没法查也没法
        # 自动充值，余额由卡主自己保证，这里直接放行而不是报错挡住支付。
        from core.custom_card_store import is_custom_id
        if is_custom_id(card_id):
            return jsonify({"ok": True, "need_recharge": False,
                            "skipped": True, "source": "custom",
                            "message": "自定义卡不由 VCC 托管，"
                                       "余额请自行确认"})

        try:
            from config import vcc as cfg
            from core.vcc_client import build_client_from_config
            from core.vcc_funds import preflight
            client = build_client_from_config()
            if not card_id:
                from core.auto_subscribe_scheduler import pick_vcc_card_for_payment
                card_id = str(pick_vcc_card_for_payment(client).get("cardId") or "")
            return jsonify(preflight(client, card_id, cfg))
        except Exception as exc:
            logger.exception("余额预检异常")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.get("/api/pay/billing-addresses")
    def api_pay_billing_addresses():
        from core.billing_address_store import card_links, list_addresses
        return jsonify({"ok": True, "addresses": list_addresses(),
                        "card_links": card_links()})

    @app.post("/api/pay/billing-addresses")
    def api_pay_billing_address_save():
        from core.billing_address_store import save_address
        data = request.get_json(silent=True) or {}
        try:
            saved = save_address(data)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("保存账单地址异常")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, "address": saved})

    @app.delete("/api/pay/billing-addresses/<int:addr_id>")
    def api_pay_billing_address_delete(addr_id):
        from core.billing_address_store import delete_address
        return jsonify({"ok": delete_address(addr_id)})

    @app.get("/api/pay/defaults")
    def api_pay_defaults():
        """返回默认账单地址和选卡偏好，用于预填弹窗。

        选卡优先用上次真正支付过的那张，没有记录再回落到配置的 VCC_CARD_ID。
        """
        from config import vcc as cfg
        from core.vcc_funds import required_usd
        last_card = ""
        try:
            last_card = str(db.get_meta("pay_last_card_id") or "").strip()
        except Exception:
            logger.debug("读取上次支付卡片失败", exc_info=True)
        return jsonify({
            "ok": True,
            "billing": {
                "name": cfg.VCC_BILLING_NAME or "",
                "country": cfg.VCC_BILLING_COUNTRY or "",
                "state": cfg.VCC_BILLING_STATE or "",
                "city": cfg.VCC_BILLING_CITY or "",
                "line1": cfg.VCC_BILLING_LINE1 or "",
                "line2": cfg.VCC_BILLING_LINE2 or "",
                "postal": cfg.VCC_BILLING_POSTAL or "",
            },
            "card_id": last_card or (cfg.VCC_CARD_ID or ""),
            "last_card_id": last_card,
            "config_card_id": cfg.VCC_CARD_ID or "",
            "holder_id": cfg.VCC_HOLDER_ID or 0,
            "expected_amount": cfg.VCC_EXPECTED_AMOUNT,
            "expected_currency": cfg.VCC_EXPECTED_CURRENCY,
            # 这次大概要多少 USD，直接由后端算好，前端照用即可。
            # 以前是前端自己拿 funding_amount/usd_rate 折算的，那套算法只认
            # EGP 那条路；改成 US 区直接配 USD 后，前端会算出个过时的数，
            # 于是选卡和余额预检两处对不上。口径只留一个。
            "needed_usd": required_usd(cfg),
            # 下面两个仅为兼容老前端保留，新代码一律用 needed_usd。
            "funding_amount": (getattr(cfg, "VCC_FUNDING_AMOUNT", 0) or 0
                               or cfg.VCC_EXPECTED_AMOUNT or 0),
            "usd_rate": getattr(cfg, "VCC_USD_RATE", 0) or 0,
        })

    @app.get("/api/pay/active")
    def api_pay_active():
        """查当前是否有进行中的支付会话，便于页面刷新后接回去。

        没有进行中的会话时，顺带返回最近结束的那个，免得刚付完刷新页面
        就看不到结果。
        """
        from core.vcc_pay_session import last_finished, list_active
        sess = list_active()
        if sess:
            return jsonify({"ok": True, "active": True, **sess.public()})
        recent = last_finished()
        if recent:
            return jsonify({"ok": True, "active": False, "finished": True,
                            **recent.public()})
        return jsonify({"ok": True, "active": False})

    @app.get("/api/pay/checkout-link")
    def api_pay_checkout_link():
        """读账号当前的 Team 长链。

        手动支付面板原本从前端的 ACCOUNTS 缓存里取，但长链常常是本次会话
        刚生成的，缓存还是打开页面时的旧数据，于是显示"还没有长链"。
        这里直接查库，不依赖任何缓存。
        """
        try:
            acc_id = int(request.args.get("account_id") or 0)
        except (TypeError, ValueError):
            acc_id = 0
        if not acc_id:
            return jsonify({"ok": False, "error": "缺少 account_id"}), 400
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({
            "ok": True,
            "account_id": acc_id,
            "url": str(acc.get("team_checkout_url") or "").strip(),
            "created_at": acc.get("team_checkout_created_at") or "",
            "error": str(acc.get("team_checkout_error") or ""),
        })

    @app.post("/api/accounts/<int:acc_id>/probe-single-seat")
    def api_account_probe_single_seat(acc_id: int):
        """探测账号能不能只买 1 席 Team。

        只创建 checkout session 读限制，不改席位、不支付、不消耗优惠码。
        2FA 完成后会自动跑一次，这个接口用于老账号补测或重测。
        """
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            from core.single_seat import probe_single_seat
            res = probe_single_seat(acc)
            db.update_account_single_seat(acc_id, res)
            return jsonify(res) if res.get("ok") else (jsonify(res), 400)
        except Exception as exc:
            logger.exception("探测单席位失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.get("/api/team/members")
    def api_team_members():
        """Team 成员总览：成员、待处理邀请、席位占用。"""
        try:
            acc_id = int(request.args.get("account_id") or 0)
        except (TypeError, ValueError):
            acc_id = 0
        if not acc_id:
            return jsonify({"ok": False, "error": "缺少 account_id"}), 400
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        if str(acc.get("plan_type") or "").lower() != "team":
            return jsonify({"ok": False,
                            "error": f"该账号不是 Team（当前 {acc.get('plan_type') or '未知'}），"
                                     "请先完成支付并查套餐"}), 400
        try:
            from core.team_members import TeamMemberError, fetch_overview
            return jsonify(fetch_overview(acc))
        except TeamMemberError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("查询 Team 成员失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/team/invite")
    def api_team_invite():
        """邀请成员。席位不够时默认拦住，除非显式 allow_overflow。"""
        data = request.get_json(silent=True) or {}
        try:
            acc_id = int(data.get("account_id") or 0)
        except (TypeError, ValueError):
            acc_id = 0
        if not acc_id:
            return jsonify({"ok": False, "error": "缺少 account_id"}), 400
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404

        raw = data.get("emails") or data.get("email") or []
        emails = [raw] if isinstance(raw, str) else list(raw)
        try:
            from core.team_members import (SEAT_DEFAULT, TeamMemberError,
                                           invite_members)
            out = invite_members(
                acc, emails,
                role=str(data.get("role") or "standard-user"),
                seat_type=str(data.get("seat_type") or SEAT_DEFAULT),
                allow_overflow=bool(data.get("allow_overflow")))
            return jsonify(out)
        except TeamMemberError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("邀请 Team 成员失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/team/revoke-invite")
    def api_team_revoke_invite():
        """撤销待处理邀请，把席位放回去。"""
        data = request.get_json(silent=True) or {}
        try:
            acc_id = int(data.get("account_id") or 0)
        except (TypeError, ValueError):
            acc_id = 0
        acc = db.get_account(acc_id) if acc_id else None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            from core.team_members import TeamMemberError, revoke_invite
            return jsonify(revoke_invite(acc, str(data.get("email") or "")))
        except TeamMemberError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("撤销邀请失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/team/remove-member")
    def api_team_remove_member():
        """移除成员，把席位放回去。"""
        data = request.get_json(silent=True) or {}
        try:
            acc_id = int(data.get("account_id") or 0)
        except (TypeError, ValueError):
            acc_id = 0
        acc = db.get_account(acc_id) if acc_id else None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            from core.team_members import TeamMemberError, remove_member
            return jsonify(remove_member(acc, str(data.get("user_id") or "")))
        except TeamMemberError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("移除成员失败")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.get("/api/pay/probe-link")
    def api_pay_probe_link():
        """检查账号上存着的 Team 长链是否还能用于支付。

        Stripe 的 checkout session 有时效，过期后页面只剩一句
        "You're all done here"，表单永远等不出来。失败重试前先探一下，
        免得拿一条废链接再白等一个 60 秒超时。
        """
        try:
            account_id = int(request.args.get("account_id") or 0)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "account_id 非法"}), 400
        acc = db.get_account(account_id)
        if acc is None:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        url = str(acc.get("team_checkout_url") or "").strip()
        if not url:
            return jsonify({"ok": True, "usable": False, "reason": "没有已保存的长链"})

        from core.vcc_checkout_pay import probe_with_fallback

        proxy = str(acc.get("proxy_used") or "").strip()
        # 本单代理打不开时试试别的出口：实测同一条长链在 softbank 出口始终
        # 空白，换出口后表单秒出，所以"空白"不等于长链作废。
        candidates: list[str] = []
        for row in db.list_accounts(limit=60):
            alt = str(row.get("proxy_used") or "").strip()
            if alt and alt != proxy and alt not in candidates:
                candidates.append(alt)
        try:
            res = probe_with_fallback(url, proxy=proxy,
                                      candidates=candidates[:4],
                                      account=acc)
        except Exception as exc:
            logger.exception("探测长链失败")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500
        return jsonify({"ok": True, "url": url,
                        "created_at": acc.get("team_checkout_created_at"), **res})

    @app.get("/api/pay/vnc-status")
    def api_pay_vnc_status():
        """noVNC 是否可用。前端据此决定显示实时画面还是退回截图。"""
        import socket as _socket
        sock = _socket.socket()
        sock.settimeout(1.5)
        try:
            sock.connect(("127.0.0.1", 6080))
            ok = True
        except Exception:
            ok = False
        finally:
            sock.close()
        return jsonify({"ok": True, "available": ok, "port": 6080})

    @app.post("/api/pay/<sid>/input")
    def api_pay_input(sid):
        """把人在网页上的点击/输入转发给服务端浏览器。

        人机验证只认真实交互环境，答案无法在别处解完搬过来，
        所以必须让人直接操作这个浏览器。
        """
        from core.vcc_pay_session import (
            ST_AWAITING_HUMAN, get_session, send_command,
        )
        sess = get_session(sid)
        if not sess:
            return jsonify({"ok": False, "error": "会话不存在或已过期"}), 404
        if sess.state != ST_AWAITING_HUMAN:
            return jsonify({"ok": False,
                            "error": f"当前状态 {sess.state}，不接受远程操作"}), 409
        data = request.get_json(silent=True) or {}
        kind = str(data.get("kind") or "").strip()
        if kind not in ("click", "move", "down", "up", "scroll", "key", "text"):
            return jsonify({"ok": False, "error": f"不支持的操作：{kind}"}), 400
        send_command(sid, "input", **{k: v for k, v in data.items() if k != "op"})
        return jsonify({"ok": True})

    @app.post("/api/pay/<sid>/human-done")
    def api_pay_human_done(sid):
        """人表示已完成页面操作，继续后续流程。"""
        from core.vcc_pay_session import get_session, send_command
        sess = get_session(sid)
        if not sess:
            return jsonify({"ok": False, "error": "会话不存在或已过期"}), 404
        send_command(sid, "done")
        return jsonify({"ok": True})

    @app.post("/api/pay/<sid>/cancel")
    def api_pay_cancel(sid):
        from core.vcc_pay_session import get_session, send_command
        sess = get_session(sid)
        if not sess:
            return jsonify({"ok": False, "error": "会话不存在或已过期"}), 404
        send_command(sid, "cancel")
        return jsonify({"ok": True, **sess.public()})

    @app.post("/api/accounts/generate-team-link")
    def api_account_generate_team_link():
        """生成 Team 订阅 Stripe 结账长链接。"""
        data = request.get_json(silent=True) or {}
        acc_id = data.get("account_id") or data.get("id")
        try:
            acc = db.get_account(int(acc_id))
        except Exception:
            acc = None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        
        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有有效的 access_token"}), 400

        try:
            from core.team_checkout_service import generate_team_checkout_link
            workspace = data.get("workspace") or "MyTeam"
            seats = int(data.get("seats") or 2)
            country = data.get("country") or "EG"
            promo_code = data.get("promo_code") or ""
            proxy_address = data.get("proxy_address") or ""
            
            res = generate_team_checkout_link(
                token=token,
                proxy_address=proxy_address,
                workspace=workspace,
                seats=seats,
                country=country,
                currency=data.get("currency") or "",
                promo_code=promo_code,
                use_1024proxy=bool(data.get("use_1024proxy", True)),
                provider=data.get("provider") or "native",
                account_id=int(acc["id"]),
                account_email=acc.get("email"),
                account_proxy=str(acc.get("proxy_used") or ""),
            )
            meta = {k: res.get(k) for k in ("provider", "promo_used", "promo_from_pool", "proxy_used", "country", "currency")}
            if not res.get("ok"):
                return jsonify({"ok": False, "error": res.get("error") or "生成长链接失败", **meta}), 400

            url = res.get("url")
            db.update_account_team_checkout(int(acc["id"]), {"url": url})
            return jsonify({"ok": True, "url": url, "result": res.get("data"), **meta})
        except Exception as exc:
            logger.exception("生成 Team 长链接异常")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/accounts/extract-link-bulk")
    def api_accounts_extract_link_bulk():
        """批量提链。Body {account_ids:[...], link_type?, cdk?}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提链 500 个账号"}), 400

        started = []
        busy = []
        failed = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = acc.get("email")
            if not _is_extract_eligible(acc):
                skipped.append({"id": acc_id, "email": email, "reason": "不是 free(可Plus试用)"})
                continue
            token = (acc.get("access_token") or "").strip()
            if not token:
                skipped.append({"id": acc_id, "email": email, "reason": "缺少 access_token"})
                continue
            try:
                queued = extract_link_service.enqueue_account_extract(
                    account_id=acc_id,
                    email=email or "",
                    access_token=token,
                    trigger="manual_bulk",
                    link_type=data.get("link_type"),
                    cdk=data.get("cdk"),
                )
            except Exception as exc:
                failed.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})
                continue
            item = {"id": acc_id, "email": email, **{k: v for k, v in queued.items() if k != "future"}}
            if queued.get("accepted"):
                started.append(item)
            elif queued.get("busy"):
                busy.append(item)
            else:
                failed.append(item)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "busy": busy,
            "busy_count": len(busy),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }), 202

    @app.post("/api/accounts/codex-agent")
    def api_account_codex_agent():
        """单账号生成 Codex Agent Token。Body {account_id|id, verify_task?}。"""
        data = request.get_json(silent=True) or {}
        acc_id = data.get("account_id") or data.get("id")
        try:
            acc = db.get_account(int(acc_id))
        except Exception:
            acc = None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        try:
            queued = codex_agent_service.enqueue_account_codex_agent(
                account_id=int(acc.get("id")),
                email=acc.get("email") or "",
                access_token=token,
                trigger="manual",
                verify_task=bool(data.get("verify_task", True)),
            )
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({"ok": True, "started": True, **{k: v for k, v in queued.items() if k != "future"}}), 202

    @app.post("/api/accounts/codex-agent-bulk")
    def api_accounts_codex_agent_bulk():
        """批量生成 Codex Agent Token。Body {account_ids:[...], verify_task?}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提交 500 个账号"}), 400

        started = []
        busy = []
        failed = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = acc.get("email")
            token = (acc.get("access_token") or "").strip()
            if not token:
                skipped.append({"id": acc_id, "email": email, "reason": "缺少 access_token"})
                continue
            try:
                queued = codex_agent_service.enqueue_account_codex_agent(
                    account_id=acc_id,
                    email=email or "",
                    access_token=token,
                    trigger="manual_bulk",
                    verify_task=bool(data.get("verify_task", True)),
                )
            except Exception as exc:
                failed.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})
                continue
            item = {"id": acc_id, "email": email, **{k: v for k, v in queued.items() if k != "future"}}
            if queued.get("accepted"):
                started.append(item)
            elif queued.get("busy"):
                busy.append(item)
            else:
                failed.append(item)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "busy": busy,
            "busy_count": len(busy),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }), 202

    def _codex_agent_auth_for_account(acc: dict) -> tuple[str, str]:
        """从 SQLite 返回账号已生成的 Codex Agent auth.json 文本与下载文件名。"""
        import json as _json

        email = str(acc.get("email") or "").strip()
        safe_email = "".join(ch if ch.isalnum() or ch in ("@", ".", "-", "_") else "_" for ch in (email or f"account-{acc.get('id')}"))
        filename = f"codex-agent-{safe_email}.json"
        token_text = str(acc.get("codex_agent_token") or "").strip()
        if token_text:
            try:
                payload = _json.loads(token_text)
                token_text = _json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            except Exception:
                token_text = token_text + ("\n" if not token_text.endswith("\n") else "")
            return token_text, filename

        stored = db.get_codex_agent_credential(int(acc.get("id") or 0))
        if stored:
            return stored

        raise RuntimeError("该账号还没有生成 Codex Agent Token")

    def _join_sub2_url(base: str, path: str) -> str:
        base = str(base or "").strip().rstrip("/")
        path = str(path or "").strip()
        if not base or not path:
            return ""
        parsed = urlparse(path)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return path
        return f"{base}/{path.lstrip('/')}"

    def _sub2_codex_session_import_url() -> str:
        from config import sub2api as sub2api_cfg
        api_base = str(getattr(sub2api_cfg, "SUB2API_API_BASE", "") or "").strip()
        if api_base:
            return _join_sub2_url(api_base, "/api/v1/admin/accounts/import/codex-session")
        # 兼容旧配置：之前 SUB2API_API_URL 是完整上传接口 URL。
        return str(getattr(sub2api_cfg, "SUB2API_API_URL", "") or "").strip()

    def _upload_account_codex_agent_to_sub2(acc: dict) -> dict:
        """把账号已生成的 Codex Agent auth.json 上传到 sub2api。"""
        import json as _json
        from config import sub2api as sub2api_cfg
        from core.codex_agent import upload_sub2api_account

        text, _filename = _codex_agent_auth_for_account(acc)
        try:
            auth_json = _json.loads(text)
        except Exception as exc:
            raise RuntimeError(f"Agent Token JSON 无效: {exc}") from exc

        api_url = _sub2_codex_session_import_url()
        api_token = str(getattr(sub2api_cfg, "SUB2API_API_KEY", "") or getattr(sub2api_cfg, "SUB2API_API_TOKEN", "") or "").strip()
        auth_header = str(getattr(sub2api_cfg, "SUB2API_API_AUTH_HEADER", "x-api-key") or "x-api-key").strip()
        auth_prefix = str(getattr(sub2api_cfg, "SUB2API_API_AUTH_PREFIX", "") or "").strip()
        payload_mode = "codex_session_import"
        proxy_key = str(getattr(sub2api_cfg, "SUB2API_PROXY_KEY", "") or "").strip() or None
        timeout = float(getattr(sub2api_cfg, "SUB2API_API_TIMEOUT", 20) or 20)

        result = upload_sub2api_account(
            auth_json,
            api_url,
            api_token=api_token,
            auth_header=auth_header,
            auth_prefix=auth_prefix,
            payload_mode=payload_mode,
            proxy_key=proxy_key,
            timeout=timeout,
        )
        try:
            db.update_account_codex_agent(int(acc.get("id")), {
                "ok": True,
                "status": "success",
                "message": "Agent Token 已上传 sub2api",
                "sub2api_url": result.get("url"),
                "sub2api_mode": result.get("payload_mode"),
                "sub2api_total": result.get("total"),
            })
        except Exception:
            logger.exception("更新账号 sub2api 上传状态失败: account_id=%s", acc.get("id"))
        return result

    def _cfg_fallback_proxy() -> str:
        """注册出口挂了时用的备用代理。"""
        try:
            from config import sub2api as _s
            return str(getattr(_s, "SUB2API_FALLBACK_PROXY", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    @app.post("/api/accounts/<int:acc_id>/import-sub2")
    def api_account_import_sub2(acc_id: int):
        """把跑通 Codex 的账号一键导入 sub2api。

        命名 AG<编号>-Team1（周限额编号前加 Z），代理按注册时用的出口
        同名匹配，不可达时退到备用代理，分组默认 Composite。
        同名账号存在时更新而不是重复建。导入后顺带关掉训练数据共享。
        """
        data = request.get_json(silent=True) or {}
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404

        no = acc.get("subscription_no")
        if not no:
            return jsonify({
                "ok": False,
                "error": "该账号没有订阅编号，无法生成 sub2api 名称",
            }), 400

        email = str(acc.get("email") or "")
        payload = db.get_codex_credential_payload(email)
        if not payload:
            return jsonify({
                "ok": False,
                "error": "没有 Codex 授权数据，请先跑通 Codex",
            }), 400

        # sub2api 里的代理名和我们代理池一致，直接按注册时用的那个找
        proxy_name = ""
        try:
            from webui.proxy_pool import name_of_proxy
            proxy_name = name_of_proxy(str(acc.get("proxy_used") or ""))
        except Exception:  # noqa: BLE001 - 找不到代理不该挡住导入
            logger.exception("解析代理名失败")

        try:
            from core.sub2api_import import Sub2apiError, import_account
            result = import_account(
                codex_payload=payload,
                subscription_no=no,
                subscription_kind=str(acc.get("subscription_kind") or ""),
                proxy_name=proxy_name,
                fallback_proxy=str(data.get("fallback_proxy")
                                   or _cfg_fallback_proxy()),
            )
        except Sub2apiError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("导入 sub2api 异常")
            return jsonify({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}), 500

        logger.info("[sub2api] 账号 #%s 已导入：%s", acc_id, result.get("name"))
        return jsonify({"ok": True, "account_id": acc_id,
                        "email": email, "result": result})

    @app.post("/api/accounts/<int:acc_id>/codex-agent/upload-sub2")
    def api_account_codex_agent_upload_sub2(acc_id: int):
        """单账号把已生成的 Codex Agent Token 上传到 sub2api。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            result = _upload_account_codex_agent_to_sub2(acc)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400
        return jsonify({"ok": True, "account_id": acc_id, "email": acc.get("email"), "result": result})

    @app.post("/api/accounts/codex-agent/upload-sub2-bulk")
    def api_accounts_codex_agent_upload_sub2_bulk():
        """批量把已生成的 Codex Agent Token 上传到 sub2api。Body {account_ids:[...]}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提交 500 个账号"}), 400

        uploaded, failed, skipped = [], [], []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = acc.get("email")
            if (acc.get("codex_agent_status") or "") != "success" and not (acc.get("codex_agent_token") or acc.get("codex_agent_auth_path")):
                skipped.append({"id": acc_id, "email": email, "reason": "未生成 Agent Token"})
                continue
            try:
                result = _upload_account_codex_agent_to_sub2(acc)
                uploaded.append({"id": acc_id, "email": email, "url": result.get("url"), "status_code": result.get("status_code")})
            except Exception as exc:
                failed.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})
        return jsonify({
            "ok": True,
            "uploaded": uploaded,
            "uploaded_count": len(uploaded),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        })

    @app.get("/api/accounts/<int:acc_id>/codex-agent/download")
    def api_account_codex_agent_download(acc_id: int):
        """下载单个账号的 Codex Agent auth.json。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            content, filename = _codex_agent_auth_for_account(acc)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 404
        data = content.encode("utf-8")
        return Response(
            data,
            mimetype="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(data)),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/accounts/codex-agent/download-bulk")
    def api_accounts_codex_agent_download_bulk():
        """下载选中账号已生成的 Codex Agent Token，打包 ZIP。"""
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        if not data and request.form:
            ids_text = (request.form.get("account_ids") or request.form.get("ids") or "").strip()
            try:
                ids = _json.loads(ids_text) if ids_text else []
            except Exception:
                ids = [x.strip() for x in ids_text.split(",") if x.strip()]
        else:
            ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 1000:
            return jsonify({"ok": False, "error": "单次最多下载 1000 个账号"}), 400

        added = []
        errors = []
        used_names = set()
        seen = set()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for raw in ids:
                try:
                    acc_id = int(raw)
                except Exception:
                    errors.append({"id": raw, "error": "ID 非法"})
                    continue
                if acc_id in seen:
                    continue
                seen.add(acc_id)
                acc = db.get_account(acc_id)
                if not acc:
                    errors.append({"id": acc_id, "error": "账号不存在"})
                    continue
                try:
                    content, filename = _codex_agent_auth_for_account(acc)
                    arcname = filename
                    if arcname in used_names:
                        stem, dot, ext = arcname.rpartition(".")
                        arcname = f"{stem or arcname}-{len(used_names)+1}{dot}{ext}" if dot else f"{arcname}-{len(used_names)+1}"
                    used_names.add(arcname)
                    zf.writestr(arcname, content)
                    added.append({"id": acc_id, "email": acc.get("email"), "filename": arcname})
                except Exception as exc:
                    errors.append({"id": acc_id, "email": acc.get("email"), "error": f"{type(exc).__name__}: {exc}"})
            manifest = {
                "exported_at": _dt.now().isoformat(timespec="seconds"),
                "source": "accounts-codex-agent",
                "count": len(added),
                "files": added,
                "errors": errors,
            }
            zf.writestr("manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        if not added:
            return jsonify({"ok": False, "error": "没有可下载的 Codex Agent Token", "errors": errors}), 404
        now = _dt.now()
        dl_name = f"accounts-codex-agent-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        buf.seek(0)
        zip_bytes = buf.getvalue()
        return Response(
            zip_bytes,
            mimetype="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{dl_name}"',
                "Content-Length": str(len(zip_bytes)),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/accounts/download-cpa-bulk")
    def api_accounts_download_cpa_bulk():
        """
        从账号列表选中的账号直接到 CPA auth-files 下载 Codex CPA JSON，并打包为 ZIP。
        Body: {"account_ids": [1,2,...]} 或 {"ids": [...]}
        """
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt
        from core.codex_oauth import download_cpa_codex_auth_text, list_cpa_codex_auth_files

        data = request.get_json(silent=True) or {}
        if not data and request.form:
            ids_text = (request.form.get("account_ids") or request.form.get("ids") or "").strip()
            try:
                ids = _json.loads(ids_text) if ids_text else []
            except Exception:
                ids = [x.strip() for x in ids_text.split(",") if x.strip()]
        else:
            ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 1000:
            return jsonify({"ok": False, "error": "单次最多下载 1000 个账号"}), 400

        try:
            cpa_files = list_cpa_codex_auth_files()
        except Exception as exc:
            return jsonify({"ok": False, "error": f"读取 CPA auth-files 失败: {type(exc).__name__}: {exc}"}), 502

        def _match_cpa_file(email: str, local_filename: str = "") -> dict | None:
            """在已缓存的 CPA 文件列表中匹配，避免每个账号都重新请求 auth-files。"""
            email_l = str(email or "").strip().lower()
            local_name_l = str(local_filename or "").strip().lower()
            local_stem_l = local_name_l[:-5] if local_name_l.endswith(".json") else local_name_l

            def score(item: dict) -> int:
                name_l = str(item.get("name") or "").lower()
                item_email_l = str(item.get("email") or "").lower()
                s = 0
                if local_name_l and name_l == local_name_l:
                    s = max(s, 100)
                if local_stem_l and name_l.startswith(local_stem_l):
                    s = max(s, 80)
                if email_l and item_email_l == email_l:
                    s = max(s, 70)
                if email_l and email_l in name_l:
                    s = max(s, 60)
                if local_stem_l.endswith("-cpa-callback"):
                    base = local_stem_l[:-len("-cpa-callback")]
                    if base and name_l.startswith(base + "-"):
                        s = max(s, 75)
                return s

            ranked = sorted(((score(item), item) for item in cpa_files), key=lambda x: x[0], reverse=True)
            return ranked[0][1] if ranked and ranked[0][0] > 0 else None

        # 建立 email -> 本地 codex 文件名索引；有本地文件名时传给 CPA 匹配逻辑可提升命中率。
        local_by_email: dict[str, str] = {}
        try:
            for item in db.list_codex_accounts():
                email_key = str(item.get("email") or "").strip().lower()
                fname = str(item.get("filename") or "").strip()
                if email_key and fname and email_key not in local_by_email:
                    local_by_email[email_key] = fname
        except Exception:
            local_by_email = {}

        errors = []
        added = []
        used_names = set()
        seen_ids = set()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for raw_id in ids:
                try:
                    acc_id = int(raw_id)
                except (TypeError, ValueError):
                    errors.append({"id": raw_id, "error": "ID 非法"})
                    continue
                if acc_id in seen_ids:
                    continue
                seen_ids.add(acc_id)

                acc = db.get_account(acc_id)
                if not acc:
                    errors.append({"id": acc_id, "error": "账号不存在"})
                    continue
                email = str(acc.get("email") or "").strip()
                if not email:
                    errors.append({"id": acc_id, "error": "账号缺少 email"})
                    continue

                local_filename = local_by_email.get(email.lower(), "")
                try:
                    meta = _match_cpa_file(email=email, local_filename=local_filename)
                    cpa_name_hint = str((meta or {}).get("name") or "").strip()
                    if not cpa_name_hint:
                        raise RuntimeError(f"[Codex][CPA] 未在 CPA auth-files 中找到匹配的 Codex 凭证: {email}")
                    cpa_text, cpa_name, meta = download_cpa_codex_auth_text(
                        cpa_name=cpa_name_hint,
                    )
                    arcname = cpa_name
                    if arcname in used_names:
                        stem, dot, ext = arcname.rpartition(".")
                        arcname = f"{stem or arcname}-{len(used_names)+1}{dot}{ext}" if dot else f"{arcname}-{len(used_names)+1}"
                    used_names.add(arcname)
                    zf.writestr(arcname, cpa_text)
                    added.append({
                        "id": acc_id,
                        "email": email,
                        "local_filename": local_filename,
                        "cpa_filename": cpa_name,
                        "cpa_meta": meta,
                    })
                    if local_filename:
                        try:
                            db.mark_codex_exported(local_filename)
                        except Exception:
                            pass
                except Exception as exc:
                    errors.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})

            manifest = {
                "exported_at": _dt.now().isoformat(timespec="seconds"),
                "source": "accounts-cpa",
                "count": len(added),
                "files": added,
                "errors": errors,
            }
            zf.writestr("manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        if not added:
            return jsonify({"ok": False, "error": "没有成功从 CPA 下载任何凭证", "errors": errors}), 502
        now = _dt.now()
        dl_name = f"accounts-cpa-bulk-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        buf.seek(0)
        zip_bytes = buf.getvalue()
        if isinstance(data, dict) and data.get("prepare"):
            download_id = _put_prepared_download(zip_bytes, dl_name, "application/zip")
            return jsonify({
                "ok": True,
                "prepared": True,
                "download_id": download_id,
                "download_url": f"/api/downloads/{download_id}",
                "filename": dl_name,
                "added_count": len(added),
                "error_count": len(errors),
            })
        return Response(
            zip_bytes,
            mimetype="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{dl_name}"',
                "Content-Length": str(len(zip_bytes)),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "X-Download-Options": "noopen",
            },
        )

    # ----------------------------------------------------------
    # 邮箱池
    # ----------------------------------------------------------
    @app.get("/api/outlook")
    def api_outlook():
        status = request.args.get("status") or None
        limit = request.args.get("limit", default=500, type=int)
        source = _pool_source_arg()
        q = str(request.args.get("q", default="") or "").strip()
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            offset = (page - 1) * page_size
            result = db.list_email_pool_page(
                source=source, status=status, q=q, limit=page_size, offset=offset
            )
            result.update({"ok": True, "page": page, "page_size": page_size})
            return jsonify(result)
        # 兼容旧接口仍返回数组，但查询本身也只从 SQLite 读取 limit 条。
        result = db.list_email_pool_page(
            source=source, status=status, q=q, limit=max(1, int(limit or 1)), offset=0
        )
        return jsonify(result["items"])

    @app.post("/api/outlook/import")
    def api_outlook_import():
        """
        粘贴文本导入邮箱素材。
        Outlook：email----password----clientId----refreshToken
        通用 API：email----code_url
        通用 IMAP：email----password 或 email:password；服务器/端口/SSL 单独传入
        akmoz：整段素材行，支持带中文说明前缀
               邮箱---邮箱密码---接码链接（...）：a@x.com----pwd----https://...
        分隔符兼容 ---- 与 ====。
        """
        data = request.get_json(silent=True) or {}
        source = (data.get("source") or data.get("type") or "").strip()
        if source not in ("outlook", "generic_api", "imap", "akmoz"):
            return jsonify({"ok": False, "error": "导入时请选择具体类型：Outlook、通用 API、通用 IMAP 或 akmoz"}), 400
        text = data.get("text") or ""
        as_registered = bool(data.get("as_registered", False))

        # akmoz 的素材行带中文说明前缀，解析规则比较特殊，
        # 交给客户端自己的 parse_material，避免这里再写一份容易走样的解析。
        #
        # 注意 as_registered=True（导入为账号）时也要走同一个解析器：
        # akmoz 是 3 段（邮箱-密码-取码链接），下面通用分支按 outlook 的
        # 4 段规则解析会全部丢掉，结果报"未解析到有效邮箱行"。
        if source == "akmoz":
            from core.akmoz_mail_client import parse_material
            records = parse_material(text)
            if not records:
                return jsonify({
                    "ok": False,
                    "error": "未解析到有效邮箱行（需形如 邮箱----密码----取码链接，"
                             "可带中文说明前缀）",
                }), 400
            if as_registered:
                inserted, skipped = db.import_registered_email_accounts(
                    records, source="akmoz")
                return jsonify({
                    "ok": True, "inserted": inserted, "skipped": skipped,
                    "parsed": len(records), "as_registered": True,
                })
            inserted, skipped = db.import_akmoz_emails(records)
            return jsonify({
                "ok": True, "inserted": inserted, "skipped": skipped,
                "parsed": len(records), "as_registered": False,
            })

        imap_server = str(data.get("imap_server") or "").strip()
        try:
            imap_port = int(data.get("imap_port") or 993)
        except (TypeError, ValueError):
            imap_port = 0
        imap_ssl_raw = data.get("imap_ssl", True)
        imap_ssl = imap_ssl_raw if isinstance(imap_ssl_raw, bool) else str(imap_ssl_raw).strip().lower() not in {"0", "false", "no", "off"}
        if source == "imap" and (not imap_server or not (1 <= imap_port <= 65535)):
            return jsonify({"ok": False, "error": "通用 IMAP 导入必须填写有效的服务器和端口"}), 400
        records = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if source == "imap":
                if "----" in line:
                    parts = line.split("----", 1)
                elif "====" in line:
                    parts = line.split("====", 1)
                elif ":" in line:
                    parts = line.split(":", 1)
                else:
                    continue
            else:
                parts = line.split("----") if "----" in line else line.split("====")
            parts = [p.strip() for p in parts]
            if source == "generic_api":
                if len(parts) < 2:
                    continue
                records.append({
                    "email": parts[0],
                    "code_url": parts[1],
                    "access_token": parts[2] if len(parts) > 2 else "",
                    "totp_secret": parts[3] if len(parts) > 3 else "",
                })
                continue
            if source == "imap":
                if len(parts) < 2 or not parts[0] or not parts[1]:
                    continue
                records.append({
                    "email": parts[0], "imap_password": parts[1],
                    "imap_server": imap_server, "imap_port": imap_port,
                    "imap_ssl": imap_ssl, "imap_username": "",
                })
                continue
            if len(parts) < 4:
                continue
            records.append({
                "email": parts[0],
                "password": parts[1],
                "client_id": parts[2],
                "refresh_token": parts[3],
                "access_token": parts[4] if len(parts) > 4 else "",
                "totp_secret": parts[5] if len(parts) > 5 else "",
            })
        if not records:
            need = ("2 段：邮箱----取码地址" if source == "generic_api" else
                    "邮箱----IMAP密码 或 邮箱:IMAP密码" if source == "imap" else
                    "4 段：email----password----clientId----refreshToken")
            return jsonify({"ok": False, "error": f"未解析到有效邮箱行（需 {need}，---- 或 ==== 分隔）"}), 400
        if as_registered:
            inserted, skipped = db.import_registered_email_accounts(records, source=source)
        elif source == "generic_api":
            inserted, skipped = db.import_generic_api_emails(records)
        elif source == "imap":
            inserted, skipped = db.import_imap_emails(records)
        else:
            inserted, skipped = db.import_outlook_accounts(records)
        return jsonify({
            "ok": True,
            "inserted": inserted,
            "skipped": skipped,
            "parsed": len(records),
            "as_registered": as_registered,
        })

    @app.post("/api/outlook/status")
    def api_outlook_status():
        """手动改邮箱状态：body {email, status, note?, source?}。status ∈ available/used/failed/disabled。"""
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        status = (data.get("status") or "").strip()
        if not email or status not in ("available", "used", "failed", "disabled"):
            return jsonify({"ok": False, "error": "email 或 status 非法"}), 400
        source = (data.get("source") or _pool_source_arg()).strip()
        if source == "all":
            source = "outlook"
        if source == "generic_api":
            db.release_generic_api_email(email, status=status, note=data.get("note"))
        elif source == "imap":
            db.release_imap_email(email, status=status, note=data.get("note"))
        elif source == "cloudflare_domain":
            db.release_domain_email(email, status=status, note=data.get("note"))
        else:
            db.release_outlook(email, status=status, note=data.get("note"))
        return jsonify({"ok": True})

    @app.post("/api/outlook/status-bulk")
    def api_outlook_status_bulk():
        """批量修改邮箱状态。Body {items:[{email,source}], status, note?}。"""
        data = request.get_json(silent=True) or {}
        items = data.get("items") or data.get("emails") or []
        status = (data.get("status") or "").strip()
        note = data.get("note")
        default_source = (data.get("source") or _pool_source_arg()).strip()
        if status not in ("available", "used", "failed", "disabled"):
            return jsonify({"ok": False, "error": "status 非法"}), 400
        if not isinstance(items, list) or not items:
            return jsonify({"ok": False, "error": "items/emails 必须是非空数组"}), 400
        if len(items) > 5000:
            return jsonify({"ok": False, "error": "单次最多操作 5000 个邮箱"}), 400

        updated = []
        skipped = []
        seen = set()
        for raw_item in items:
            if isinstance(raw_item, dict):
                email = (str(raw_item.get("email") or "")).strip()
                item_source = (raw_item.get("source") or default_source or "outlook").strip()
            else:
                email = (str(raw_item or "")).strip()
                item_source = default_source
            if item_source == "all":
                item_source = "outlook"
            key = f"{item_source}:{email.lower()}"
            if not email:
                skipped.append({"email": raw_item, "reason": "邮箱为空"})
                continue
            if key in seen:
                continue
            seen.add(key)
            try:
                if item_source == "generic_api":
                    db.release_generic_api_email(email, status=status, note=note)
                elif item_source == "imap":
                    db.release_imap_email(email, status=status, note=note)
                elif item_source == "cloudflare_domain":
                    db.release_domain_email(email, status=status, note=note)
                else:
                    db.release_outlook(email, status=status, note=note)
                updated.append({"email": email, "source": item_source, "status": status})
            except Exception as exc:
                skipped.append({"email": email, "source": item_source, "reason": f"{type(exc).__name__}: {exc}"})
        return jsonify({
            "ok": True,
            "updated": updated,
            "updated_count": len(updated),
            "skipped": skipped,
        })

    @app.post("/api/outlook/delete")
    def api_outlook_delete():
        """从邮箱池彻底删除一个邮箱：body {email, source?}。"""
        data = request.get_json(silent=True) or {}
        email = str(data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        raw_source = data.get("source") or data.get("type")
        source = (
            _pool_source_arg()
            if not str(raw_source or "").strip()
            else str(raw_source).strip().lower()
        )
        if source not in _POOL_SOURCE_VALUES:
            return jsonify({"ok": False, "error": "邮箱来源非法"}), 400
        deleted = db.delete_email_pool(email, source=source)
        return jsonify({"ok": True, "deleted": deleted})

    @app.post("/api/outlook/delete-bulk")
    def api_outlook_delete_bulk():
        """从邮箱池批量彻底删除邮箱：body {items/emails: [...], source?}。"""
        data = request.get_json(silent=True) or {}
        raw_source = data.get("source") or data.get("type")
        source = (
            _pool_source_arg()
            if not str(raw_source or "").strip()
            else str(raw_source).strip().lower()
        )
        if source not in _POOL_SOURCE_VALUES:
            return jsonify({"ok": False, "error": "邮箱来源非法"}), 400
        emails = data.get("items") or data.get("emails") or []
        if not isinstance(emails, list) or not emails:
            return jsonify({"ok": False, "error": "emails/items 必须是非空数组"}), 400
        if len(emails) > 5000:
            return jsonify({"ok": False, "error": "单次最多删除 5000 个邮箱"}), 400

        deleted: list[dict] = []
        skipped: list[dict] = []
        seen: set[str] = set()
        for raw_item in emails:
            if isinstance(raw_item, dict):
                email = str(raw_item.get("email") or "").strip()
                raw_item_source = raw_item.get("source") or raw_item.get("type")
                item_source = (
                    source
                    if not str(raw_item_source or "").strip()
                    else str(raw_item_source).strip().lower()
                )
            else:
                email = (str(raw_item or "")).strip()
                item_source = source
            if not email:
                skipped.append({"email": raw_item, "reason": "邮箱为空"})
                continue
            if item_source not in _POOL_SOURCE_VALUES:
                skipped.append({"email": email, "source": item_source, "reason": "邮箱来源非法"})
                continue
            key = f"{item_source}:{email.casefold()}"
            if key in seen:
                continue
            seen.add(key)
            try:
                deleted_ok = db.delete_email_pool(email, source=item_source)
            except Exception as exc:
                skipped.append({
                    "email": email,
                    "source": item_source,
                    "reason": f"{type(exc).__name__}: {exc}",
                })
                continue
            if deleted_ok:
                deleted.append({"email": email, "source": item_source})
            else:
                skipped.append({"email": email, "reason": "邮箱不存在"})

        return jsonify({
            "ok": True,
            "deleted": deleted,
            "deleted_count": len(deleted),
            "skipped": skipped,
        })

    # ----------------------------------------------------------
    # 域名邮箱池（Cloudflare 域名邮箱模式）
    # ----------------------------------------------------------
    @app.get("/api/domain-pool")
    def api_domain_pool():
        status = request.args.get("status") or None
        limit = request.args.get("limit", default=500, type=int)
        return jsonify(db.list_domain_email_pool(status=status, limit=limit))

    @app.post("/api/domain-pool/status")
    def api_domain_pool_status():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        status = (data.get("status") or "").strip()
        if not email or status not in ("available", "used", "failed"):
            return jsonify({"ok": False, "error": "email 或 status 非法"}), 400
        db.release_domain_email(email, status=status, note=data.get("note"))
        return jsonify({"ok": True})

    @app.post("/api/domain-pool/delete")
    def api_domain_pool_delete():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        deleted = db.delete_domain_email(email)
        return jsonify({"ok": True, "deleted": deleted})

    # ----------------------------------------------------------
    # Codex 授权账号（CPA 兼容凭证）
    # ----------------------------------------------------------
    @app.get("/api/codex")
    def api_codex_list():
        q = str(request.args.get("q", default="") or "").strip()
        archived = str(request.args.get("archived", default="0") or "0").lower()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        limit = request.args.get("limit", default=500, type=int)
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            result = db.list_codex_accounts_page(
                archived=archived,
                date_from=date_from,
                date_to=date_to,
                q=q,
                limit=page_size,
                offset=(page - 1) * page_size,
            )
            result.update({"ok": True, "page": page, "page_size": page_size})
            result["accounts"] = result.pop("items")
            result["summary"] = db.codex_accounts_summary()
            return jsonify(result)
        result = db.list_codex_accounts_page(
            archived=archived,
            date_from=date_from,
            date_to=date_to,
            q=q,
            limit=max(1, int(limit or 1)),
            offset=0,
        )
        return jsonify({
            "summary": db.codex_accounts_summary(),
            "accounts": result["items"],
        })

    @app.post("/api/codex/archive")
    def api_codex_archive():
        """归档/取消归档一条 Codex 授权凭证。Body {filename, archived}。"""
        data = request.get_json(silent=True) or {}
        filename = str(data.get("filename") or "").strip()
        archived = bool(data.get("archived", True))
        if not filename:
            return jsonify({"ok": False, "error": "filename 必填"}), 400
        try:
            rec = db.archive_codex(filename=filename, archived=archived)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if rec is None:
            return jsonify({"ok": False, "error": f"凭证不存在: {filename}"}), 404
        return jsonify({"ok": True, "filename": filename, "archived": archived, "record": rec})

    @app.post("/api/codex/archive-bulk")
    def api_codex_archive_bulk():
        """批量归档/取消归档 Codex 授权凭证。Body {filenames:[...], archived}。"""
        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        archived = bool(data.get("archived", True))
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多 1000 个"}), 400
        updated = []
        skipped = []
        seen = set()
        for fname in filenames:
            if not isinstance(fname, str) or not fname:
                skipped.append({"filename": str(fname), "reason": "非法文件名"})
                continue
            if fname in seen:
                continue
            seen.add(fname)
            try:
                rec = db.archive_codex(filename=fname, archived=archived)
            except ValueError as exc:
                skipped.append({"filename": fname, "reason": str(exc)})
                continue
            if rec is None:
                skipped.append({"filename": fname, "reason": "凭证不存在"})
            else:
                updated.append({"filename": fname, "archived": archived})
        return jsonify({"ok": True, "updated": updated, "updated_count": len(updated), "archived": archived, "skipped": skipped})

    @app.get("/api/codex/download/<path:filename>")
    def api_codex_download(filename: str):
        """
        下载一个 CPA 兼容的 codex-*.json 文件，下载即标记为已导出（计数+1）。
        前端通过浏览器原生下载触发（a 标签 / window.location）。
        """
        try:
            content, fname = db.read_codex_credential(filename)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        db.mark_codex_exported(fname)
        return Response(
            content,
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.get("/api/codex/download-from-cpa/<path:filename>")
    def api_codex_download_from_cpa(filename: str):
        """按本地 codex 文件/回执匹配 CPA auth-files，并从 CPA 下载实际 Codex JSON。"""
        try:
            content, fname = db.read_codex_credential(filename)
            import json as _json
            try:
                local = _json.loads(content)
            except Exception:
                local = {}
            email = str(local.get("email") or "").strip()
            from core.codex_oauth import download_cpa_codex_auth_text
            cpa_text, cpa_name, _meta = download_cpa_codex_auth_text(email=email, local_filename=fname)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 502
        db.mark_codex_exported(fname)
        return Response(
            cpa_text,
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{cpa_name}"'},
        )

    @app.post("/api/codex/download-bulk-from-cpa")
    def api_codex_download_bulk_from_cpa():
        """
        批量从 CPA 下载选中的 Codex 凭证，打包成 zip；zip 内每个文件都是 CPA 原始 JSON。
        Body: {"filenames": ["codex-xxx-cpa-callback.json", ...]}
        """
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt
        from core.codex_oauth import download_cpa_codex_auth_text

        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多 1000 个"}), 400

        errors = []
        added = []
        used_names = set()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname in filenames:
                if not isinstance(fname, str):
                    errors.append({"filename": str(fname), "error": "非字符串"})
                    continue
                try:
                    content, real_fname = db.read_codex_credential(fname)
                    try:
                        local = _json.loads(content)
                    except Exception:
                        local = {}
                    email = str(local.get("email") or "").strip()
                    cpa_text, cpa_name, _meta = download_cpa_codex_auth_text(email=email, local_filename=real_fname)
                    arcname = cpa_name
                    if arcname in used_names:
                        stem, dot, ext = arcname.rpartition(".")
                        arcname = f"{stem or arcname}-{len(used_names)+1}{dot}{ext}" if dot else f"{arcname}-{len(used_names)+1}"
                    used_names.add(arcname)
                    zf.writestr(arcname, cpa_text)
                    added.append({"local_filename": real_fname, "cpa_filename": cpa_name})
                    db.mark_codex_exported(real_fname)
                except Exception as exc:
                    errors.append({"filename": fname, "error": f"{type(exc).__name__}: {exc}"})
            manifest = {
                "exported_at": _dt.now().isoformat(timespec="seconds"),
                "source": "cpa",
                "count": len(added),
                "files": added,
                "errors": errors,
            }
            zf.writestr("manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        if not added:
            return jsonify({"ok": False, "error": "没有成功从 CPA 下载任何凭证", "errors": errors}), 502
        now = _dt.now()
        dl_name = f"codex-cpa-bulk-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        buf.seek(0)
        return Response(
            buf.getvalue(),
            mimetype="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
        )

    @app.post("/api/codex/download-bulk")
    def api_codex_download_bulk():
        """
        批量下载选中的 codex 凭证，打包到一个 JSON 文件里。

        Body: {"filenames": ["codex-xxx.json", ...]}
        响应：聚合 JSON（attachment 触发浏览器下载），结构：
            {
              "exported_at": "...",
              "count": N,
              "credentials": [{"filename": "...", "data": {...原始凭证内容...}}, ...],
              "errors": [...]   // 仅当部分失败时出现
            }
        注意：聚合格式**不能直接被 CPA 读**，CPA 是按单文件加载 auths/ 目录的。
              本接口主要用途是备份 / 跨机迁移 / 二次处理。
        每个成功的凭证会自动标记 mark_exported（计数+1）。
        """
        import json as _json
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多 1000 个"}), 400

        bundle = []
        errors = []
        for fname in filenames:
            if not isinstance(fname, str):
                errors.append({"filename": str(fname), "error": "非字符串"})
                continue
            try:
                content, real_fname = db.read_codex_credential(fname)
                parsed = _json.loads(content)
                bundle.append({"filename": real_fname, "data": parsed})
                db.mark_codex_exported(real_fname)
            except Exception as exc:
                errors.append({"filename": fname, "error": f"{type(exc).__name__}: {exc}"})

        now = _dt.now()
        result = {
            "exported_at": now.isoformat(timespec="seconds"),
            "count": len(bundle),
            "credentials": bundle,
        }
        if errors:
            result["errors"] = errors

        dl_name = f"codex-bulk-{now.strftime('%Y%m%d-%H%M%S')}.json"
        return Response(
            _json.dumps(result, ensure_ascii=False, indent=2),
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
        )

    @app.post("/api/codex/reset-export")
    def api_codex_reset_export():
        """清掉某个 codex 凭证的导出状态（重新标为未导出）。body {filename}。"""
        data = request.get_json(silent=True) or {}
        fname = (data.get("filename") or "").strip()
        if not fname:
            return jsonify({"ok": False, "error": "filename 为空"}), 400
        try:
            db.reset_codex_exported(fname)
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True})

    @app.post("/api/codex/delete")
    def api_codex_delete():
        """删除一个 codex 凭证文件。body {filename}。"""
        data = request.get_json(silent=True) or {}
        fname = (data.get("filename") or "").strip()
        if not fname:
            return jsonify({"ok": False, "error": "filename 为空"}), 400
        try:
            deleted = db.delete_codex_credential(fname)
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if not deleted:
            return jsonify({"ok": False, "error": "凭证文件不存在"}), 404
        return jsonify({"ok": True, "deleted": fname})

    @app.post("/api/codex/delete-bulk")
    def api_codex_delete_bulk():
        """批量删除 codex 凭证文件。body {filenames:[...]}。"""
        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多删除 1000 个"}), 400
        deleted = []
        skipped = []
        seen = set()
        for fname in filenames:
            fname = str(fname or "").strip()
            if not fname or fname in seen:
                continue
            seen.add(fname)
            try:
                ok = db.delete_codex_credential(fname)
                if ok:
                    deleted.append(fname)
                else:
                    skipped.append({"filename": fname, "reason": "文件不存在"})
            except Exception as exc:
                skipped.append({"filename": fname, "reason": f"{type(exc).__name__}: {exc}"})
        return jsonify({"ok": True, "deleted": deleted, "deleted_count": len(deleted), "skipped": skipped})

    def _reserve_codex_retry(email: str) -> bool:
        """进程内防重复占位；成功返回 True。"""
        return codex_retry_service.reserve(email)

    def _release_codex_retry(email: str) -> None:
        codex_retry_service.release(email)

    def _run_codex_retry_worker(email: str, *, batch_label: str | None = None, clear_log: bool = True) -> None:
        """执行一个账号的 Codex 补跑。调用前必须已经 reserve。"""
        codex_retry_service.run_worker(email, batch_label=batch_label, clear_log=clear_log)


    @app.post("/api/codex/stop")
    def api_codex_stop():
        """停止单个 Codex 补跑。Body {email}。"""
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        acc = db.get_account_by_email(email)
        if acc is None:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404
        result = codex_retry_service.request_stop(email)
        status = int(result.pop("status", 200) or 200)
        return jsonify(result), status

    @app.post("/api/codex/stop-bulk")
    def api_codex_stop_bulk():
        """批量停止 Codex 补跑。Body {emails:[...]} 或 {account_ids:[...]}。"""
        data = request.get_json(silent=True) or {}
        emails = data.get("emails") or []
        ids = data.get("account_ids") or data.get("ids") or []
        targets = []
        if isinstance(emails, list) and emails:
            targets = [str(x or "").strip() for x in emails]
        elif isinstance(ids, list) and ids:
            for raw in ids:
                try:
                    acc = db.get_account(int(raw))
                except Exception:
                    acc = None
                if acc and acc.get("email"):
                    targets.append(str(acc.get("email") or "").strip())
        else:
            return jsonify({"ok": False, "error": "emails 或 account_ids 必须是非空数组"}), 400
        if len(targets) > 500:
            return jsonify({"ok": False, "error": "单次最多停止 500 个"}), 400
        stopped = []
        skipped = []
        seen = set()
        for email in targets:
            key = email.lower()
            if not email or key in seen:
                continue
            seen.add(key)
            acc = db.get_account_by_email(email)
            if acc is None:
                skipped.append({"email": email, "reason": "账号不存在"})
                continue
            if (acc.get("codex_status") or "") != "retrying" and not codex_retry_service.is_retrying(email):
                skipped.append({"email": email, "reason": "未处于补跑中"})
                continue
            r = codex_retry_service.request_stop(email)
            if r.get("ok"):
                stopped.append({"email": email, "injected": r.get("injected"), "running": r.get("running")})
            else:
                skipped.append({"email": email, "reason": r.get("error") or "停止失败"})
        return jsonify({"ok": True, "stopped": stopped, "stopped_count": len(stopped), "skipped": skipped})

    @app.post("/api/codex/reset-retrying")
    def api_codex_reset_retrying():
        """手动重置某账号的 Codex 补跑中状态。Body {email, status?}。"""
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        raw_status = (data.get("status") or "failed").strip().lower()
        if raw_status in ("", "none", "null", "clear"):
            raw_status = "empty"
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        if raw_status not in ("failed", "skipped", "empty"):
            return jsonify({"ok": False, "error": "status 仅支持 failed/skipped/empty"}), 400

        acc = db.get_account_by_email(email)
        if acc is None:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404

        new_status = "" if raw_status == "empty" else raw_status
        err = None if raw_status == "empty" else "用户手动重置补跑中状态"
        ok = db.update_account_codex_status(email, new_status, err)
        if not ok:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404

        _release_codex_retry(email)

        try:
            log_path = codex_retry_service.log_path(email)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as f:
                ts = _dt.now().strftime("%H:%M:%S")
                shown = new_status or "空"
                f.write(f"{ts} [WARNING] [Codex 补跑] 用户手动重置补跑中状态，当前状态={shown}\n")
        except Exception:
            logger.exception("写入 Codex 补跑重置日志失败")

        return jsonify({"ok": True, "message": "已重置补跑中状态", "status": new_status})

    @app.post("/api/accounts/<int:account_id>/continue-registration")
    def api_continue_registration(account_id: int):
        from core.registration_service import submit_registration_resume
        result = submit_registration_resume(account_id)
        return jsonify(result), result.get("status", 200)

    @app.post("/api/accounts/continue-registration-bulk")
    def api_continue_registration_bulk():
        from core.registration_service import submit_registration_resume_bulk
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON 对象"}), 400
        result = submit_registration_resume_bulk(data.get('account_ids'), data.get('workers', 1))
        return jsonify(result), result.get('status', 200)

    @app.post("/api/codex/retry")
    def api_codex_retry():
        """手动补跑某账号的 Codex 授权。Body {email}。"""
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        acc = db.get_account_by_email(email)
        if acc is None:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404
        if db._matches_codex_status_filter(acc, "password_registered"):
            return jsonify({"ok": False, "error": "账号注册未完成，请先点击继续注册"}), 409
        if (acc.get("live_check_status") or "") == "deactivated":
            return jsonify({"ok": False, "error": "账号已废号，不能补跑 Codex"}), 409
        if not _reserve_codex_retry(email):
            return jsonify({"ok": False, "error": "该账号正在补跑中，请稍候"}), 409

        db.update_account_codex_status(email, "retrying", None)
        threading.Thread(
            target=_run_codex_retry_worker,
            kwargs={"email": email, "clear_log": True},
            name=f"codex-retry-{email}",
            daemon=True,
        ).start()
        return jsonify({"ok": True, "message": "已在后台开始补跑，~1-2 分钟后刷新查看"})

    @app.post("/api/codex/retry-bulk")
    def api_codex_retry_bulk():
        """批量补跑 Codex。Body {account_ids:[...], workers: 1-16}。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        workers = data.get("workers", 1)
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        try:
            workers = max(1, min(16, int(workers)))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 必须是数字"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多选择 500 个账号"}), 400

        selected = []
        skipped = []
        seen_ids = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen_ids:
                continue
            seen_ids.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = (acc.get("email") or "").strip()
            if not email:
                skipped.append({"id": acc_id, "reason": "邮箱为空"})
                continue
            if db._matches_codex_status_filter(acc, "password_registered"):
                skipped.append({"id": acc_id, "email": email, "reason": "注册未完成，请先继续注册"})
                continue
            if (acc.get("live_check_status") or "") == "deactivated":
                skipped.append({"id": acc_id, "email": email, "reason": "账号已废号"})
                continue
            if not _reserve_codex_retry(email):
                skipped.append({"id": acc_id, "email": email, "reason": "正在补跑中"})
                continue
            selected.append({"id": acc_id, "email": email})

        if not selected:
            return jsonify({"ok": False, "error": "没有可补跑的账号", "skipped": skipped}), 409

        batch_id = _dt.now().strftime("%Y%m%d-%H%M%S")
        for item in selected:
            email = item["email"]
            db.update_account_codex_status(email, "retrying", None)
            log_path = codex_retry_service.log_path(email)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(
                f"{_dt.now().strftime('%H:%M:%S')} [INFO] [Codex 批量补跑] 已加入批量任务 batch={batch_id} workers={workers}，等待线程执行\n",
                encoding="utf-8",
            )

        def _bulk_runner(items: list[dict], max_workers: int, batch: str):
            logger.info(f"[Codex 批量补跑] 启动 batch={batch} count={len(items)} workers={max_workers}")
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"codex-bulk-{batch}") as ex:
                futures = [ex.submit(_run_codex_retry_worker, it["email"], batch_label=f"{batch} #{idx}/{len(items)}", clear_log=False) for idx, it in enumerate(items, 1)]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception:
                        logger.exception(f"[Codex 批量补跑] 子任务异常 batch={batch}")
            logger.info(f"[Codex 批量补跑] 完成 batch={batch}")

        threading.Thread(
            target=_bulk_runner,
            args=(selected, workers, batch_id),
            name=f"codex-bulk-dispatch-{batch_id}",
            daemon=True,
        ).start()
        return jsonify({
            "ok": True,
            "message": f"已开始批量补跑 {len(selected)} 个账号，并发 {workers}",
            "started": selected,
            "started_count": len(selected),
            "skipped": skipped,
            "batch_id": batch_id,
        })

    @app.get("/api/codex/retry-log")
    def api_codex_retry_log():
        """读取某邮箱最近一次补跑的日志。?email=xxx"""
        email = (request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        p = codex_retry_service.log_path(email)
        if not p.exists():
            return jsonify({"ok": True, "log": "", "running": False})
        max_bytes = 50_000
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            content = f.read().decode("utf-8", errors="replace")
        return jsonify({
            "ok": True,
            "log": content,
            "running": codex_retry_service.is_retrying(email),
        })

    @app.get("/api/accounts/live-check-log")
    def api_account_live_check_log():
        """读取某邮箱最近一次查活日志。?email=xxx"""
        from core import account_liveness
        email = (request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        p = account_liveness.log_path(email)
        data = _read_log_tail(p, max_bytes=80_000, running_fn=lambda: live_check_service.is_checking(email))
        return jsonify(data)

    @app.get("/api/accounts/totp-setup-log")
    def api_account_totp_setup_log():
        """读取某邮箱最近一次 2FA 设置日志。?email=xxx"""
        from core import twofa_service
        email = (request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        p = twofa_service.log_path(email)
        data = _read_log_tail(p, max_bytes=80_000, running_fn=lambda: False)
        try:
            acc = db.get_account_by_email(email) or {}
            data["running"] = bool(str(acc.get("totp_setup_status") or "") in {"queued", "running"}) or twofa_service.is_running(int(acc.get("id") or 0))
        except Exception:
            pass
        return jsonify(data)

    @app.get("/api/accounts/<int:acc_id>/change-email-log")
    def api_account_change_email_log(acc_id: int):
        """读取账号最近一次邮箱换绑日志。"""
        from core import email_change_service
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        data = _read_log_tail(
            email_change_service.log_path(acc_id), max_bytes=80_000,
            running_fn=lambda: email_change_service.is_running(acc_id),
        )
        data["account_id"] = acc_id
        data["email"] = acc.get("email")
        data["running"] = bool(data.get("running") or str(acc.get("email_change_status") or "") in {"queued", "running"})
        return jsonify(data)

    # ----------------------------------------------------------
    # 注册任务
    # ----------------------------------------------------------
    @app.get("/api/jobs")
    def api_jobs():
        limit = request.args.get("limit", default=100, type=int)
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        from config import email as _email_cfg
        manual_otp_required = not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", True))
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            result = db.list_jobs_page(
                limit=page_size, offset=(page - 1) * page_size
            )
            rows = result.get("items") or []
            for row in rows:
                row["manual_otp_required"] = manual_otp_required
            svc.enrich_jobs_retry_info(rows)
            result.update({"ok": True, "page": page, "page_size": page_size})
            result["items"] = [_compact_job_for_list(r) for r in rows]
            result["compact"] = True
            return jsonify(result)
        rows = db.list_jobs(limit=max(1, int(limit or 1)))
        for row in rows:
            row["manual_otp_required"] = manual_otp_required
        svc.enrich_jobs_retry_info(rows)
        return jsonify(rows)

    @app.post("/api/jobs")
    def api_jobs_create():
        """启动批量注册：body {count, workers}。"""
        data = request.get_json(silent=True) or {}
        try:
            count = int(data.get("count", 1))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "count 非法"}), 400
        if count < 1 or count > 200:
            return jsonify({"ok": False, "error": "count 需在 1~200 之间"}), 400

        # workers 控制本次新提交任务使用的线程池；若和上次不同，服务层会为新任务切换到新池。
        try:
            workers = max(1, min(16, int(data.get("workers", 3))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 非法"}), 400

        # 提交前先确认池里有足够可用邮箱，给前端一个温和提示（不阻断）
        from config import email as _email_cfg
        from config import register as _register_cfg
        from core.email_provider import parse_email_sources
        if not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", True)):
            reg_email = str(getattr(_register_cfg, "REGISTER_EMAIL", "") or "").strip()
            if not reg_email:
                return jsonify({
                    "ok": False,
                    "error": "手动模式未配置 REGISTER_EMAIL。请到配置页填写「手动注册邮箱」，或开启自动取邮箱+收码。",
                }), 400
            if count > 1:
                return jsonify({
                    "ok": False,
                    "error": "手动模式建议每次只跑 1 个任务（同一 REGISTER_EMAIL）。请把数量设为 1。",
                }), 400
            jobs = svc.submit_registration(count=count, workers=workers)
            return jsonify({
                "ok": True,
                "submitted": len(jobs),
                "jobs": jobs,
                "warning": f"手动 OTP 模式：将使用 {reg_email}；验证码请在任务页提交",
                "workers": workers,
            })
        sources = parse_email_sources(_email_cfg.EMAIL_SOURCE)
        if "gptmail" in sources:
            api_key = str(getattr(_email_cfg, "GPTMAIL_API_KEY", "") or "").strip()
            if not api_key:
                return jsonify({
                    "ok": False,
                    "error": "已选择 gptmail 邮箱来源，请填写 GPTMail API Key（配置 → 邮箱 / OTP）。",
                }), 400
        if "cloudflare" in sources:
            api_base = str(getattr(_email_cfg, "CLOUDFLARE_API_BASE", "") or "").strip()
            if not api_base:
                return jsonify({
                    "ok": False,
                    "error": "已选择 cloudflare 邮箱来源，请填写 Cloudflare API 地址（配置 → 邮箱 / OTP）。",
                }), 400
            auth_mode = str(getattr(_email_cfg, "CLOUDFLARE_AUTH_MODE", "none") or "none").strip().lower()
            accounts_path = str(getattr(_email_cfg, "CLOUDFLARE_PATH_ACCOUNTS", "/api/new_address") or "").strip().lower()
            api_key = str(getattr(_email_cfg, "CLOUDFLARE_API_KEY", "") or "").strip()
            needs_key = auth_mode in ("x-admin-auth", "bearer", "x-api-key", "query-key") or accounts_path.rstrip("/").endswith("/admin/new_address")
            if needs_key and not api_key:
                return jsonify({
                    "ok": False,
                    "error": "Cloudflare admin/鉴权模式需要填写 Cloudflare API Key（配置 → 邮箱 / OTP）。",
                }), 400
        if "mailnest" in sources:
            api_key = str(getattr(_email_cfg, "MAIL_NEST_API_KEY", "") or "").strip()
            project_code = str(getattr(_email_cfg, "MAIL_NEST_PROJECT_CODE", "") or "").strip()
            if not api_key:
                return jsonify({
                    "ok": False,
                    "error": "已选择 mailnest 邮箱来源，请填写 MailNest API Key（配置 → 邮箱 / OTP）。",
                }), 400
            if not project_code:
                return jsonify({
                    "ok": False,
                    "error": "已选择 mailnest 邮箱来源，请填写 MailNest 项目代码（配置 → 邮箱 / OTP）。",
                }), 400
        if "cloudmail" in sources:
            api_base = str(getattr(_email_cfg, "CLOUDMAIL_API_BASE", "") or "").strip()
            token = str(getattr(_email_cfg, "CLOUDMAIL_AUTH_TOKEN", "") or "").strip()
            if not api_base:
                return jsonify({
                    "ok": False,
                    "error": "已选择 cloudmail 邮箱来源，请填写 CloudMail API 地址（配置 → 邮箱 / OTP）。",
                }), 400
            if not token:
                return jsonify({
                    "ok": False,
                    "error": "已选择 cloudmail 邮箱来源，请填写 CloudMail Token（配置 → 邮箱 / OTP）。",
                }), 400
        if "xigua" in sources:
            xigua_key = str(getattr(_email_cfg, "XIGUA_API_KEY", "") or "").strip()
            if not xigua_key:
                return jsonify({"ok": False, "error": "已选择 xigua 邮箱来源，请填写西瓜 API Key（配置 → 邮箱 / OTP）。"}), 400
        if "mailcode" in sources:
            for key, label in (("MAILCODE_API_KEY", "API Key"), ("MAILCODE_PRODUCT_ID", "商品 ID")):
                if not str(getattr(_email_cfg, key, "") or "").strip():
                    return jsonify({"ok": False, "error": f"已选择 mailcode 邮箱来源，请填写域名邮箱 MailCode {label}（配置 → 邮箱 / OTP）。"}), 400
        if "remail" in sources:
            api_base = str(getattr(_email_cfg, "REMAIL_API_BASE", "") or "").strip()
            api_key = str(getattr(_email_cfg, "REMAIL_API_KEY", "") or "").strip()
            try:
                project_id = int(getattr(_email_cfg, "REMAIL_PROJECT_ID", 2) or 0)
            except (TypeError, ValueError):
                project_id = 0
            suffix = str(getattr(_email_cfg, "REMAIL_EMAIL_SUFFIX", "") or "").strip()
            service_mode = str(getattr(_email_cfg, "REMAIL_SERVICE_MODE", "purchase") or "purchase").strip().lower()
            if not api_base:
                return jsonify({
                    "ok": False,
                    "error": "已选择 remail 邮箱来源，请填写 Remail API 地址（配置 → 邮箱 / OTP）。",
                }), 400
            if not api_key:
                return jsonify({
                    "ok": False,
                    "error": "已选择 remail 邮箱来源，请填写 Remail API Key（配置 → 邮箱 / OTP）。",
                }), 400
            if project_id <= 0:
                return jsonify({
                    "ok": False,
                    "error": "已选择 remail 邮箱来源，请填写 Remail 项目 ID（配置 → 邮箱 / OTP）。",
                }), 400
            if not suffix:
                return jsonify({
                    "ok": False,
                    "error": "已选择 remail 邮箱来源，请填写 Remail 邮箱后缀（例如 outlook.com）。",
                }), 400
            if service_mode not in ("code", "purchase"):
                return jsonify({
                    "ok": False,
                    "error": "Remail 服务模式只能填写 code 或 purchase（配置 → 邮箱 / OTP）。",
                }), 400
        if "mailcode" in sources or "gptmail" in sources or "mailnest" in sources or "cloudmail" in sources or "remail" in sources or "xigua" in sources or "cloudflare" in sources:
            # 临时邮箱在任务开始时动态生成，不需要本地邮箱池容量提示。
            warning = ""
        elif "cloudflare_domain" in sources:
            pool = db.domain_email_pool_summary()
            warning = ""
            if sources == ["cloudflare_domain"] and pool.get("available", 0) < count:
                warning = f"域名邮箱池仅 {pool.get('available', 0)} 个可用，少于任务数 {count}，不足的会自动生成"
        elif sources == ["generic_api"]:
            pool = db.generic_api_email_pool_summary()
            warning = ""
            if pool.get("available", 0) < count:
                warning = f"通用 API 邮箱池仅 {pool.get('available', 0)} 个可用，少于任务数 {count}，不足的会失败"
        elif sources == ["imap"]:
            pool = db.imap_email_pool_summary()
            warning = ""
            if pool.get("available", 0) < count:
                warning = f"通用 IMAP 邮箱池仅 {pool.get('available', 0)} 个可用，少于任务数 {count}，不足的会失败"
        elif len(sources) > 1:
            available = 0
            if "outlook" in sources:
                available += db.outlook_pool_summary().get("available", 0)
            if "generic_api" in sources:
                available += db.generic_api_email_pool_summary().get("available", 0)
            if "imap" in sources:
                available += db.imap_email_pool_summary().get("available", 0)
            warning = ""
            if available < count:
                warning = f"多个邮箱池合计仅 {available} 个可用，少于任务数 {count}，不足的会失败"
        else:
            pool = db.outlook_pool_summary()
            warning = ""
            if pool.get("available", 0) < count:
                warning = f"可用邮箱仅 {pool.get('available', 0)} 个，少于任务数 {count}，不足的会失败"
        jobs = svc.submit_registration(count=count, workers=workers)
        return jsonify({"ok": True, "submitted": len(jobs), "jobs": jobs, "warning": warning, "workers": workers})

    @app.post("/api/mailbox/list")
    def api_mailbox_list():
        """读某个账号邮箱的收件箱。Body: {email | account_id, limit}

        手工处理账号时经常要看邮件原文（验证码、安全提醒、改密通知），
        光给一个 6 位数不够用。这里返回列表+正文，前端渲染成简易收件箱。
        """
        data = request.get_json(silent=True) or {}
        email = str(data.get("email") or "").strip()
        if not email and data.get("account_id") is not None:
            try:
                acc = db.get_account(int(data["account_id"]))
            except (TypeError, ValueError):
                acc = None
            email = str((acc or {}).get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "缺少 email 或 account_id"}), 400
        try:
            limit = max(1, min(100, int(data.get("limit") or 25)))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "limit 非法"}), 400

        from core.email_provider import resolve_email_source

        try:
            source = resolve_email_source(email)
        except Exception:
            source = ""
        if source and source != "outlook":
            return jsonify({
                "ok": False, "email": email, "source": source,
                "error": f"暂只支持 outlook 邮箱的收件箱查看，当前来源：{source}",
            }), 200

        from core.outlook_client import list_inbox

        try:
            mails = list_inbox(email, limit=limit)
        except Exception as exc:
            return jsonify({
                "ok": False, "email": email, "source": source,
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }), 200
        return jsonify({"ok": True, "email": email, "source": source,
                        "count": len(mails), "mails": mails})

    @app.post("/api/otp/fetch")
    def api_otp_fetch():
        """手动取一次邮箱验证码。Body: {email | account_id, fresh_only, max_wait}

        手工操作账号（补 2FA、换绑、人工登录）时需要看验证码，但现有通道只服务
        于自动流程：manual-otp 是"人往里填"，不是"把收到的码读出来"。这里直接
        读邮箱，和注册流程用同一套取码实现，省得去邮箱网页翻。

        fresh_only=True 只认本次请求之后到达的新邮件，避免把上一封过期的旧码
        当成新的用。
        """
        data = request.get_json(silent=True) or {}
        email = str(data.get("email") or "").strip()
        if not email and data.get("account_id") is not None:
            try:
                acc = db.get_account(int(data["account_id"]))
            except (TypeError, ValueError):
                acc = None
            email = str((acc or {}).get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "缺少 email 或 account_id"}), 400

        try:
            max_wait = max(5, min(180, int(data.get("max_wait") or 60)))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "max_wait 非法"}), 400

        # 只要新邮件时，用当前时刻作为分界；否则放开取最新一封。
        after_ts = time.time() if data.get("fresh_only") else 0.0

        from core.email_provider import resolve_email_source, wait_for_otp

        source = None
        try:
            source = resolve_email_source(email)
        except Exception:
            source = None

        try:
            # force_service=True：绕过"等人工填码"的通道，直接读邮箱。
            code = wait_for_otp(email, after_ts=after_ts, max_wait=max_wait,
                                email_source=source, force_service=True)
        except Exception as exc:
            return jsonify({
                "ok": False,
                "email": email,
                "source": source,
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }), 200
        return jsonify({"ok": True, "email": email, "source": source,
                        "code": code, "fresh_only": bool(data.get("fresh_only"))})

    @app.get("/api/busy")
    def api_busy():
        """重启前的安全检查：汇总所有会被重启打断的后台活动。

        光看注册任务不够——2FA、查活、支付这些都跑在后台线程里，重启会直接
        打断（线上 #42 的 2FA 就是这么丢的）。
        """
        detail: dict = {}
        busy = False

        try:
            counts = db.job_status_counts() or {}
            n = int(counts.get("active") or 0)
            detail["registration_jobs"] = n
            busy = busy or n > 0
        except Exception:
            detail["registration_jobs"] = "查询失败"

        try:
            act = db.totp_setup_activity() or {}
            n = int(act.get("pending") or 0)
            detail["totp_setups"] = n
            detail["totp_pending_since"] = act.get("pending_since")
            busy = busy or n > 0
        except Exception:
            detail["totp_setups"] = "查询失败"

        try:
            # 导入号订阅后的 2FA 换绑跑在调度器起的独立线程里，重启会把它从
            # 中间掐断——旧密钥已作废、新密钥还没落库的话，这个号的 2FA 就丢了。
            from core import totp_rotate_service
            n = len(totp_rotate_service.running_accounts())
            detail["totp_rotations"] = n
            busy = busy or n > 0
        except Exception:
            detail["totp_rotations"] = "查询失败"

        try:
            from core.vcc_pay_session import list_active
            # list_active 返回单个会话或 None，不是列表
            n = 1 if list_active() else 0
            detail["pay_sessions"] = n
            busy = busy or n > 0
        except Exception:
            detail["pay_sessions"] = "查询失败"

        try:
            # 支付后延迟查套餐跑在 daemon 线程里，重启会直接丢掉——
            # 丢了的后果是账号付了款却没套餐信息、没订阅编号
            # （2026-11-18：#94 付款 7 秒后重启，这步就没了）。
            from core.vcc_pay_session import pending_plan_checks
            pend = pending_plan_checks()
            detail["pay_plan_checks"] = len(pend)
            if pend:
                detail["pay_plan_checks_due_in"] = max(
                    float(p.get("due_in") or 0) for p in pend)
            busy = busy or bool(pend)
        except Exception:
            detail["pay_plan_checks"] = "查询失败"

        for label, expr in (("live_checks", "live_check_status"),
                            ("plan_checks", "plan_check_status")):
            try:
                rows = [a for a in db.list_accounts(limit=500)
                        if str(a.get(expr) or "").lower() in {"queued", "running"}]
                detail[label] = len(rows)
                busy = busy or bool(rows)
            except Exception:
                detail[label] = "查询失败"

        return jsonify({"ok": True, "busy": busy, "detail": detail})

    @app.get("/api/manual-otp/waiting")
    def api_manual_otp_waiting():
        """列出当前正在等待手动验证码的邮箱。"""
        from core.manual_otp import list_waiting
        return jsonify({"ok": True, "waiting": list_waiting()})

    @app.post("/api/manual-otp")
    def api_manual_otp_submit():
        """提交手动邮箱验证码。Body: {email, code} 或 {job_id, code}。"""
        from core.manual_otp import submit_manual_otp
        data = request.get_json(silent=True) or {}
        code = (data.get("code") or data.get("otp") or "").strip()
        email = (data.get("email") or "").strip()
        job_id = data.get("job_id")
        if not email and job_id is not None:
            job = db.get_job(int(job_id))
            email = (job or {}).get("email") or ""
        if not email:
            return jsonify({"ok": False, "error": "email/job_id 缺失"}), 400
        try:
            result = submit_manual_otp(email, code)
            return jsonify(result)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.get("/api/auto-register/status")
    def api_auto_register_status():
        """自动注册调度状态：开关、邮箱余量、下一次发起倒计时、当前拦截原因。"""
        from core import auto_register_scheduler
        return jsonify({"ok": True, **auto_register_scheduler.status()})

    @app.post("/api/auto-register/toggle")
    def api_auto_register_toggle():
        """开关自动注册。Body {enabled: bool}；缺省则取反。"""
        from core import auto_register_scheduler
        data = request.get_json(silent=True) or {}
        if "enabled" in data:
            enabled = bool(data.get("enabled"))
        else:
            enabled = not auto_register_scheduler.is_enabled()
        if enabled and auto_register_scheduler.available_emails() == 0:
            return jsonify({"ok": False, "error": "邮箱池已空，无法开启自动注册"}), 400
        auto_register_scheduler.set_enabled(enabled)
        return jsonify({"ok": True, **auto_register_scheduler.status()})

    @app.get("/api/auto-subscribe/status")
    def api_auto_subscribe_status():
        """自动订阅状态：开关、计划时刻、待订阅账号数、下次触发时间。"""
        from core import auto_subscribe_scheduler
        return jsonify({"ok": True, **auto_subscribe_scheduler.status()})

    @app.get("/api/auto-subscribe/candidates")
    def api_auto_subscribe_candidates():
        """列出当前符合自动订阅条件的账号，便于开之前先看清会订哪些。"""
        from core import auto_subscribe_scheduler
        rows = auto_subscribe_scheduler.find_candidates()
        return jsonify({"ok": True, "count": len(rows), "items": [
            {"id": r.get("id"), "email": r.get("email"),
             "single_seat_minimum": r.get("single_seat_minimum"),
             "proxy_region": r.get("proxy_region") or "",
             "created_at": r.get("created_at")}
            for r in rows]})

    @app.post("/api/auto-subscribe/run-now")
    def api_auto_subscribe_run_now():
        """立刻跑一次自动订阅（忽略整点判断），用于联调和手动补订。

        会真实扣款，所以必须显式带 confirm=true。
        """
        data = request.get_json(silent=True) or {}
        if not data.get("confirm"):
            return jsonify({"ok": False,
                            "error": "该操作会真实扣款，请带 confirm=true"}), 400
        from core import auto_subscribe_scheduler
        res = auto_subscribe_scheduler.run_once(force=True)
        return jsonify({"ok": bool(res.get("ok")), **res})

    @app.post("/api/jobs/cancel-pending")
    def api_jobs_cancel_pending():
        """取消所有还在排队（status=pending）的任务。已在 running 的不动。"""
        cancelled = svc.cancel_pending_jobs()
        return jsonify({"ok": True, "cancelled": cancelled})

    @app.post("/api/jobs/<int:job_id>/stop")
    def api_job_stop(job_id: int):
        """手动停止单个注册任务。pending 取消；running 发送停止信号。"""
        result = svc.request_stop_job(job_id)
        if not result.get("ok"):
            return jsonify({"ok": False, "error": result.get("error") or "停止失败"}), int(result.get("status") or 400)
        return jsonify(result)

    @app.post("/api/jobs/<int:job_id>/retry")
    def api_job_retry(job_id: int):
        """重试失败/停止/取消任务；服务端自动判断完整注册或 Codex 补跑。"""
        data = request.get_json(silent=True) or {}
        try:
            workers = max(1, min(16, int(data.get("workers", svc.get_executor_workers()))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 非法"}), 400
        result = svc.retry_job(job_id, workers=workers)
        if not result.get("ok"):
            return jsonify(result), int(result.get("status") or 400)
        return jsonify(result)

    @app.post("/api/jobs/retry-bulk")
    def api_jobs_retry_bulk():
        """批量重试任务；不支持项逐条跳过并返回原因。"""
        data = request.get_json(silent=True) or {}
        job_ids = data.get("job_ids") or data.get("ids") or []
        if not isinstance(job_ids, list) or not job_ids:
            return jsonify({"ok": False, "error": "job_ids 必须是非空数组"}), 400
        if len(job_ids) > 500:
            return jsonify({"ok": False, "error": "单次最多重试 500 个任务"}), 400
        try:
            workers = max(1, min(16, int(data.get("workers", svc.get_executor_workers()))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 非法"}), 400

        started: list[dict] = []
        reused: list[dict] = []
        skipped: list[dict] = []
        seen: set[int] = set()
        for raw_id in job_ids:
            try:
                one_id = int(raw_id)
            except (TypeError, ValueError):
                skipped.append({"id": raw_id, "reason": "ID 非法"})
                continue
            if one_id in seen:
                continue
            seen.add(one_id)
            result = svc.retry_job(one_id, workers=workers)
            if not result.get("ok"):
                skipped.append({"id": one_id, "reason": result.get("error") or "不能重试"})
            elif result.get("reused"):
                reused.append(result)
            else:
                started.append(result)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "reused": reused,
            "reused_count": len(reused),
            "skipped": skipped,
            "skipped_count": len(skipped),
            "workers": workers,
        })

    @app.post("/api/jobs/<int:job_id>/delete")
    def api_job_delete(job_id: int):
        """删除一个任务记录。运行中的任务不允许删除；排队任务删除后执行前会自动跳过。"""
        job = db.get_job(job_id)
        if not job:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        if job.get("status") in ("running", "stopping"):
            return jsonify({"ok": False, "error": "运行中的任务不能删除，请等待完成后再删"}), 409
        deleted = db.delete_job(job_id, delete_log=True, allow_running=False)
        if not deleted:
            return jsonify({"ok": False, "error": "任务不存在或已开始运行"}), 409
        return jsonify({"ok": True, "deleted": deleted})

    @app.post("/api/jobs/delete-bulk")
    def api_jobs_delete_bulk():
        """批量删除任务记录。running 任务跳过，其它任务删除记录和日志。"""
        data = request.get_json(silent=True) or {}
        job_ids = data.get("job_ids") or data.get("ids") or []
        if not isinstance(job_ids, list) or not job_ids:
            return jsonify({"ok": False, "error": "job_ids 必须是非空数组"}), 400
        if len(job_ids) > 1000:
            return jsonify({"ok": False, "error": "单次最多删除 1000 个任务"}), 400

        deleted: list[int] = []
        skipped: list[dict] = []
        seen: set[int] = set()
        for raw_id in job_ids:
            try:
                job_id = int(raw_id)
            except (TypeError, ValueError):
                skipped.append({"id": raw_id, "reason": "ID 非法"})
                continue
            if job_id in seen:
                continue
            seen.add(job_id)

            job = db.get_job(job_id)
            if not job:
                skipped.append({"id": job_id, "reason": "任务不存在"})
                continue
            if job.get("status") in ("running", "stopping"):
                skipped.append({"id": job_id, "reason": "运行中，不能删除"})
                continue
            if db.delete_job(job_id, delete_log=True, allow_running=False):
                deleted.append(job_id)
            else:
                skipped.append({"id": job_id, "reason": "任务不存在或已开始运行"})

        return jsonify({"ok": True, "deleted": deleted, "deleted_count": len(deleted), "skipped": skipped})

    @app.get("/api/jobs/<int:job_id>/log")
    def api_job_log(job_id: int):
        job = db.get_job(job_id)
        if not job:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        return jsonify({
            "ok": True,
            "job": job,
            "log": svc.read_job_log(job_id),
        })

    # ----------------------------------------------------------
    # RoxyBrowser 辅助接口
    # ----------------------------------------------------------
    @app.get("/api/roxy/workspaces")
    def api_roxy_workspaces():
        try:
            from core.roxybrowser_client import RoxyBrowserClient
            result = RoxyBrowserClient().list_workspaces()
            return jsonify(result)
        except Exception as exc:
            logger.exception("获取 Roxy 团队/工作区失败")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500

    # ----------------------------------------------------------
    # 配置读写
    # ----------------------------------------------------------
    @app.get("/api/config")
    def api_config_get():
        return jsonify(config_editor.get_config())

    @app.get("/api/sms/tiger/catalog")
    def api_tiger_sms_catalog():
        """只读查询项目及项目下有库存的国家，不触发取号或扣费。"""
        from core.sms_provider import get_tiger_catalog, SmsProviderError
        try:
            result = get_tiger_catalog(service=request.args.get("service"))
            return jsonify({"ok": True, **result})
        except SmsProviderError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception:
            return jsonify({"ok": False, "error": "Tiger SMS 目录查询失败，请检查网络后重试"}), 502

    @app.get("/api/mailcode/catalog")
    def api_mailcode_catalog():
        """使用已保存的服务配置查询商品及余额，不购买邮箱。"""
        from core.mailcode_client import list_products, get_wallet, MailCodeError
        try:
            return jsonify({"ok": True, "products": list_products(), "wallet": get_wallet()})
        except MailCodeError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/cloudmail/gen-token")
    def api_cloudmail_gen_token():
        """手动生成 CloudMail Authorization Token，并把本次填写的 CloudMail 配置一并写入 .env。"""
        data = request.get_json(silent=True) or {}
        try:
            from core.cloudmail_client import gen_token
            from config.env_loader import write_env_values

            api_base = (data.get("api_base") or "").strip()
            admin_email = (data.get("email") or data.get("admin_email") or "").strip()
            password = (data.get("password") or "").strip()
            path = (data.get("path") or "/api/public/genToken").strip() or "/api/public/genToken"
            token = gen_token(
                email=admin_email,
                password=password,
                path=path,
                base_url=api_base,
            )
            updates = {"CLOUDMAIL_AUTH_TOKEN": token}
            # 生成 Token 时用户通常尚未点“保存配置”；这里同步保存本次填写的字段，
            # 避免 loadConfig() 后 API 地址/账号/密码被旧 .env 值覆盖。
            if api_base:
                updates["CLOUDMAIL_API_BASE"] = api_base
            if admin_email:
                updates["CLOUDMAIL_ADMIN_EMAIL"] = admin_email
            if password:
                updates["CLOUDMAIL_PASSWORD"] = password
            if path:
                updates["CLOUDMAIL_TOKEN_PATH"] = path
            written = write_env_values(updates)
            try:
                import config as _config_pkg
                _config_pkg.reload_all()
            except Exception:
                logger.exception("CloudMail Token 写入后热加载失败")
            return jsonify({
                "ok": True,
                "token": token,
                "written": written,
                "message": "CloudMail Token 已生成，且当前 CloudMail 配置已保存",
            })
        except Exception as exc:
            logger.exception("生成 CloudMail Token 失败")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.post("/api/cloudmail/domains")
    def api_cloudmail_domains():
        """从 CloudMail 平台获取域名列表，并可写入 .env 作为本地缓存。"""
        data = request.get_json(silent=True) or {}
        try:
            from core.cloudmail_client import fetch_domains
            from config.env_loader import write_env_values

            updates = {}
            api_base = (data.get("api_base") or "").strip()
            admin_email = (data.get("email") or data.get("admin_email") or "").strip()
            password = (data.get("password") or "").strip()
            token = (data.get("token") or "").strip()
            if api_base:
                updates["CLOUDMAIL_API_BASE"] = api_base
            if admin_email:
                updates["CLOUDMAIL_ADMIN_EMAIL"] = admin_email
            if password:
                updates["CLOUDMAIL_PASSWORD"] = password
            if token:
                updates["CLOUDMAIL_AUTH_TOKEN"] = token
            if updates:
                write_env_values(updates)
                import config as _config_pkg
                _config_pkg.reload_all()

            domains = fetch_domains(force=True)
            written = write_env_values({"CLOUDMAIL_DOMAINS": "\n".join(domains)})
            try:
                import config as _config_pkg
                _config_pkg.reload_all()
            except Exception:
                logger.exception("CloudMail 域名写入后热加载失败")
            return jsonify({
                "ok": True,
                "domains": domains,
                "count": len(domains),
                "written": written,
                "message": f"已获取 {len(domains)} 个 CloudMail 可用域名并保存",
            })
        except Exception as exc:
            logger.exception("获取 CloudMail 域名失败")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.post("/api/config")
    def api_config_set():
        data = request.get_json(silent=True) or {}
        updates = data.get("updates") if isinstance(data.get("updates"), dict) else data
        if not isinstance(updates, dict) or not updates:
            return jsonify({"ok": False, "error": "无更新内容"}), 400
        try:
            result = config_editor.update_config(updates)
        except Exception as exc:
            logger.exception("配置写入失败")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500

        # 写盘成功后立即热加载所有 config 子模块，让运行时代码看到新值。
        reload_ok = True
        reload_err = ""
        try:
            import config as _config_pkg
            _config_pkg.reload_all()
            from core import twofa_service
            twofa_service.apply_settings()
        except Exception as exc:
            reload_ok = False
            reload_err = f"{type(exc).__name__}: {exc}"
            logger.exception("配置热加载失败")

        return jsonify({
            "ok": True,
            "updated": result["updated"],
            "ignored": result["ignored"],
            "reloaded": reload_ok,
            "note": (
                "✅ 已保存并热加载，新值立即生效"
                if reload_ok
                else f"⚠️ 已写入文件但热加载失败（{reload_err}），需重启 Web 服务才能生效"
            ),
        })

    # ----------------------------------------------------------
    # 代理池管理（命名 / 启停 / 导入 / 连接测试）
    # ----------------------------------------------------------
    @app.get("/api/proxy-pool")
    def api_proxy_pool_list():
        return jsonify(proxy_pool.list_pool())

    @app.post("/api/proxy-pool")
    def api_proxy_pool_save():
        data = request.get_json(silent=True) or {}
        try:
            return jsonify(proxy_pool.save_pool(data.get("items"), version=data.get("version")))
        except proxy_pool.ProxyPoolConflict as exc:
            return jsonify({"ok": False, "error": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/proxy-pool/import")
    def api_proxy_pool_import():
        data = request.get_json(silent=True) or {}
        try:
            return jsonify(proxy_pool.import_lines(
                data.get("text") or "",
                default_scheme=data.get("default_scheme") or "http",
                name_prefix=data.get("name_prefix") or "",
                version=data.get("version"),
                dry_run=bool(data.get("dry_run")),
            ))
        except proxy_pool.ProxyPoolConflict as exc:
            return jsonify({"ok": False, "error": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.post("/api/proxy-pool/test")
    def api_proxy_pool_test():
        data = request.get_json(silent=True) or {}
        try:
            return jsonify({"ok": True, **proxy_pool.check_proxy(data.get("url") or "")})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400




    @app.route("/api/promo-codes/stats", methods=["GET"])
    def api_promo_stats():
        from core.team_checkout_service import get_promo_stats
        return jsonify(get_promo_stats())

    @app.route("/api/promo-codes", methods=["GET"])
    def api_promo_list():
        from core.team_checkout_service import list_promo_codes
        status = request.args.get("status", "")
        limit = int(request.args.get("limit", 100))
        return jsonify(list_promo_codes(limit=limit, status=status))

    @app.route("/api/promo-codes/import", methods=["POST"])
    def api_promo_import():
        from core.team_checkout_service import import_promo_codes
        data = request.get_json(silent=True) or {}
        text = data.get("text", "")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        res = import_promo_codes(lines)
        return jsonify({"ok": True, **res})

    @app.route("/api/promo-codes/clear", methods=["POST"])
    def api_promo_clear():
        from core.team_checkout_service import clear_promo_codes
        data = request.get_json(silent=True) or {}
        status = data.get("status", "")
        count = clear_promo_codes(status=status)
        return jsonify({"ok": True, "count": count})

    return app
