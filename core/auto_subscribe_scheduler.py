# -*- coding: utf-8 -*-
"""自动订阅调度：按新加坡时间的整点检查并给单席位账号开 Team。

为什么按固定时刻而不是固定间隔：订阅会真实扣款，必须可预期——
人要能知道"下一次扣款可能发生在什么时候"。固定间隔漂移之后就说不清了。

每次只订阅一个账号：
  - 扣款不可逆，一次一个，出问题止损面最小
  - 下一个整点还会再来，不急于一次清空队列
"""
from __future__ import annotations

import datetime
import json
import logging
import threading
import time

logger = logging.getLogger(__name__)

_THREAD: threading.Thread | None = None
_WAKE = threading.Event()
_LOCK = threading.Lock()
_LAST: dict = {"reason": "尚未开始检查"}

# 调度判重用：记下已经处理过的整点，避免同一个点被触发多次
_DONE_SLOT_KEY = "auto_sub_last_slot"

# 上次尝试的时间戳。支付失败后整点不再被占用（环境类错误换号也没用），
# 调度线程每分钟都会看到"整点未处理"，没有最小间隔就等于每分钟重试一次：
# 每次尝试都要拉出口、提链、登录，烧代理流量也烧时间。
_ATTEMPT_KEY = "auto_sub_last_attempt"

# 轮转游标：上次尝试过的账号 id（成功/环境失败都推进）。
# 下次执行从候选列表里第一个 id 大于游标的账号开始，到尾回绕到第一个。
# 候选列表本身只含"单席位且未订阅"的号，所以在列表内 +1 天然不会
# 落进 2 席位账号——不要拿全量账号表算偏移。
_CURSOR_KEY = "auto_sub_cursor_id"

# 一轮里连续多少个候选环境类失败就放弃本轮（死号不计入：标废即消失）。
_MAX_ENV_FAILURES = 3

_TZ = datetime.timezone(datetime.timedelta(hours=8))   # 新加坡 UTC+8


def _cfg(name: str, default):
    try:
        from config import auto_subscribe as c
    except Exception:  # noqa: BLE001
        return default
    return getattr(c, name, default)


def _now_sgt() -> datetime.datetime:
    return datetime.datetime.now(_TZ)


def is_enabled() -> bool:
    return bool(_cfg("AUTO_SUBSCRIBE_ENABLED", False))


def _hours() -> list[int]:
    """计划时刻，逗号分隔的字符串解析成整数列表。

    容忍空白和非法值：配置写错一个字段不该让整个调度停摆。
    """
    raw = _cfg("AUTO_SUBSCRIBE_HOURS", "0,1,9,10,12,14,16,18,20,22")
    if isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = str(raw or "").replace("，", ",").split(",")
    out = []
    for p in parts:
        try:
            v = int(str(p).strip())
        except (TypeError, ValueError):
            continue
        if 0 <= v <= 23:
            out.append(v)
    return sorted(set(out))


def _slot_id(now: datetime.datetime) -> str:
    """当前所属的整点槽位标识，形如 2026-11-18T10。"""
    return now.strftime("%Y-%m-%dT%H")


# ---- 风控熔断 ----
#
# 2026-12-06：支付出口被 OpenAI 标记后，一个计划小时内每 15 分钟重试一轮、
# 每轮最多 3 个候选，没有上限 = 12 次真实提交全喂给风控（当天十几个号、
# 5 张卡被拦了十几回，换号换卡都没用）。现在同一小时内被
# "payment was not approved"（confirm 返回 blocked）拦满 N 次就占掉整点，
# 下个整点再来。次数只认当前槽位，跨小时自动归零。
_RISK_BLOCK_KEY = "auto_sub_risk_blocks"   # {"slot": "YYYY-MM-DDTHH", "count": N}

#: OpenAI 风控拦截的页面文案。发卡行拒付（card was declined）不算——
#: 那是卡的问题，换卡重试有意义；风控拦截换号换卡都没用。
_RISK_BLOCK_HINTS = (
    "not approved",
    "付款未获批准",
    "未获批准",
)


def _is_risk_block(message: str) -> bool:
    low = str(message or "").lower()
    return any(hint in low for hint in _RISK_BLOCK_HINTS)


#: 支付点了"付款"之后才失败的文案——卡已经交给 Stripe/OpenAI，这一次提交没成。
#: 填卡之前就倒下的（等不到 Stripe 表单、登录失败、等确认超时未提交）和卡无关，
#: 不算：2026-12-09 20:00 #347 就是因为出口连不上 Stripe 表单失败，卡本身没事。
_SUBMIT_FAIL_HINTS = (
    "提交后页面报错",                # not approved、发卡行拒付等
    "提交后页面长时间停在处理中",
    "自动打码失败",                  # 点了付款之后弹 hCaptcha、自动打码没过
    "人机验证",                      # 连续 3 轮没过 / 远程交互没开启
    "优惠码在确认支付时被拒",         # This offer can't be applied
)


def _is_submit_failure(message: str) -> bool:
    low = str(message or "").lower()
    return any(hint.lower() in low for hint in _SUBMIT_FAIL_HINTS)


def _risk_block_limit() -> int:
    """同一小时最多容忍几次风控拦截；<= 0 表示不熔断。"""
    try:
        return int(float(_cfg("AUTO_SUBSCRIBE_RISK_BLOCK_LIMIT", 2)))
    except (TypeError, ValueError):
        return 2


def _risk_blocks(slot: str) -> int:
    """本槽位已被风控拦截的次数（元数据坏了按 0 算）。"""
    from core import db
    try:
        data = json.loads(db.get_meta(_RISK_BLOCK_KEY) or "{}")
    except (TypeError, ValueError):
        return 0
    if not isinstance(data, dict) or str(data.get("slot") or "") != slot:
        return 0
    try:
        return int(data.get("count") or 0)
    except (TypeError, ValueError):
        return 0


def _note_risk_block(slot: str) -> int:
    """记一次风控拦截，返回本槽位累计次数。"""
    from core import db
    count = _risk_blocks(slot) + 1
    db.set_meta(_RISK_BLOCK_KEY, json.dumps({"slot": slot, "count": count}))
    return count


#: 这些错误意味着"这个账号本身死了"，换下一个候选才有意义。
#: 其余错误（代理超时、支付失败、金额闸门）是环境/流程问题，换个号大概率
#: 还是同样的错，继续试只会白烧额度，应当直接停下等待下一轮。
_DEAD_ACCOUNT_HINTS = (
    "token_revoked",
    "invalidated oauth token",
    "account_deactivated",
    "account_deleted",
    "account_banned",
    # OpenAI 有时返回自然语言而不是 snake_case 错误码
    "account has been deactivated",
    "account was deactivated",
    "account is deactivated",
    "account has been deleted",
)


def _is_dead_account_error(message: str) -> bool:
    """提链/支付失败的原因是不是"账号已死"。

    2026-11-18 实测：#104 的 token 被吊销（token_revoked HTTP 401），但它
    既没查过活、也没被标记，于是稳居候选队首，把 18:00 和 20:00 两个整点
    全部撞废——后面的活号一次都没轮到。
    """
    low = str(message or "").lower()
    return any(hint in low for hint in _DEAD_ACCOUNT_HINTS)


def _mark_account_dead(account_id: int, reason: str) -> None:
    """把确认死亡的账号标记为 deactivated，让它不再进入候选队列。

    只写 live_check_status / live_check_error 两个字段：这是系统里统一的
    "废号"口径，账号列表筛选、删废号、查活跳过都认它，不需要新增字段。
    标记失败不影响订阅流程本身。
    """
    try:
        from core import db
        db.update_account_liveness(
            int(account_id),
            {"ok": False, "status": "deactivated", "error": reason or "token_revoked"},
        )
        logger.warning("[自动订阅] 账号 #%s 已标记为废号并移出候选：%s",
                       account_id, reason or "token_revoked")
    except Exception:  # noqa: BLE001 - 标记失败不该影响主流程
        logger.warning("[自动订阅] 标记废号失败：账号 #%s", account_id, exc_info=True)


def next_run_at(now: datetime.datetime | None = None) -> datetime.datetime | None:
    """下一个触发时刻（新加坡时间）。"""
    now = now or _now_sgt()
    hours = _hours()
    if not hours:
        return None
    for h in hours:
        cand = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if cand > now:
            return cand
    nxt = now + datetime.timedelta(days=1)
    return nxt.replace(hour=hours[0], minute=0, second=0, microsecond=0)


def find_candidates(limit: int = 50) -> list[dict]:
    """找出可以自动订阅的账号。

    条件（全部满足）：
      - 支持单席位（single_seat_supported=True）——只订一席，省一半
      - 还没订阅（没有 paid_at / subscription_no，套餐仍是 free）
      - 没归档、有 access_token
      - 没被标记为废号

    排序：id 升序，先建先订，避免新号插队把老号饿死。
    """
    from core import db

    out = []
    try:
        # list_accounts 返回 list[dict]；list_accounts_page 才返回 {items:...}。
        # 两种都兼容，免得以后换接口又踩一次。
        raw = db.list_accounts(limit=5000, archived="0")
        rows = raw.get("items") if isinstance(raw, dict) else (raw or [])
    except Exception:  # noqa: BLE001
        logger.exception("[自动订阅] 读取账号失败")
        return out

    for r in rows:
        if r.get("single_seat_supported") is not True:
            continue
        if r.get("paid_at") or r.get("subscription_no"):
            continue
        plan = str(r.get("current_plan_type") or r.get("plan_type") or "").lower()
        if plan and plan != "free":
            continue
        if str(r.get("live_check_status") or "") == "deactivated":
            continue
        # 查活已经明确读过"账号已废/token 已吊销"的，别再拿来试。
        # 只看 live_check_error 里的死号特征，不看 live_check_ok=False——
        # 那条多为"OTP 超时/网络失败"，账号其实可能是活的。
        if _is_dead_account_error(str(r.get("live_check_error") or "")):
            continue
        if not str(r.get("access_token") or "").strip():
            continue
        out.append(r)
        if len(out) >= limit:
            break
    out.sort(key=lambda r: int(r.get("id") or 0))
    return out


def _busy() -> str:
    """有支付会话在跑就别再起一个，返回非空表示忙。"""
    try:
        from core.vcc_pay_session import list_active
        sess = list_active()
        if sess:
            return "已有支付会话在进行（%s）" % getattr(sess, "sid", "?")
    except Exception:  # noqa: BLE001
        logger.debug("[自动订阅] 查支付会话失败", exc_info=True)
    if _ant_subscribe_running():
        return "Ant 节点订阅脚本在跑（节点锁被占用），本轮让行"
    return ""


# core/ant_subscribe.py 的 drive 持有的节点锁。脚本经 docker exec 起在同一容器里，
# 和 WebUI 共用 /tmp，flock 跨进程可见——Ant 在节点上订着，整点槽就别同时开工
# （两边各订一个号，卡池却是同一个，还可能抢同一个出口）。
ANT_LOCK_FILE = "/tmp/ant-subscribe.lock"


def _ant_subscribe_running() -> bool:
    try:
        import fcntl
    except ImportError:            # Windows 本地跑测试
        return False
    try:
        fh = open(ANT_LOCK_FILE, "a")
    except OSError:
        return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True                # 被别人占着
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()
    return False


# ---- 资金轮级前置闸门 ----
#
# 2026-12-09 16:00 / 18:00 事故：VCC 账户余额掉到 7.28 USD，不够划一次 20 USD
# 的充值，没被隔离的 31 张卡最高只有 17.87。每个候选照旧领码、验出口、提链，
# 最后才在 ensure_funds 倒在"余额不足"上：15 分钟一轮、每轮 3 个号，两个槽
# 25 次白登录、白提链（零扣款，码都退回了）。钱够不够和候选无关，换号不可能
# 成功，所以在碰任何号之前先看一眼。
_FUNDS_LAST: dict = {}


def _card_tail(mask) -> str:
    """卡号掩码的后四位；黑名单、避让名单都按它认卡。"""
    return "".join(ch for ch in str(mask or "") if ch.isdigit())[-4:]


def _funds_shortage(client=None, cfg=None) -> dict | None:
    """这一轮有没有钱可用：付不起返回说明，够用或判不出来返回 None。

    判法和 ensure_funds 保持一致，免得闸门放行了、充值时又倒下：黑名单和
    隔离名单之外、ACTIVE 的卡里，要么有一张卡内余额 >= 本次约需（不用充值），
    要么账户余额够给其中一张充一次（充值额的整数倍）。
    VCC 没配凭据（本地跑测试）或账户余额查不到时不拦，候选级的 ensure_funds 兜底。
    """
    from core.vcc_funds import _recharge_amount, required_usd
    from core.vcc_client import build_client_from_config

    if cfg is None:
        cfg = _vcc_cfg()
    need = required_usd(cfg)
    if need <= 0:
        return None
    if client is None:
        has_cred = (str(getattr(cfg, "VCC_API_KEY", "") or "").strip()
                    or str(getattr(cfg, "VCC_CRED_FILE", "") or "").strip())
        if not has_cred:
            return None
        client = build_client_from_config()

    blacklist = _card_blacklist()
    best_card = 0.0
    usable = 0
    for c in client.list_cards(page_size=100) or []:
        if str(c.get("cardStatus") or "").upper() != "ACTIVE":
            continue
        tail = _card_tail(c.get("cardNoMask"))
        if tail and tail in blacklist:
            continue
        usable += 1
        best_card = max(best_card, _card_balance(c))
    if best_card >= need:
        return None                # 有卡不用充值就付得起
    info = {"need": need, "best_card_balance": round(best_card, 2), "usable_cards": usable}
    if usable <= 0:
        return dict(info, reason="no_card")
    if not bool(getattr(cfg, "VCC_AUTO_RECHARGE", True)):
        return dict(info, reason="no_recharge")
    top_up = float(getattr(cfg, "VCC_RECHARGE_AMOUNT", 20.0) or 20.0)
    amount = _recharge_amount(best_card, need, top_up)
    acct_bal = _query_account_balance(client)
    if acct_bal is None:
        return None                # 查不到账户余额：不拦，候选级的 ensure_funds 兜底
    if acct_bal >= amount:
        return None                # 账户够给余额最高的那张卡充一次
    return dict(info, reason="short", account_balance=round(acct_bal, 2), recharge=amount)


def _funds_message(info: dict) -> str:
    need, best = info.get("need"), info.get("best_card_balance")
    if info.get("reason") == "no_card":
        return "没有可用的 VCC 卡（都在黑名单/隔离名单里或不是 ACTIVE）"
    if info.get("reason") == "no_recharge":
        return "未开自动充值，可用卡里余额最高 %.2f USD，不够本次约需 %.2f USD" % (best, need)
    return ("账户可用余额 %.2f USD 不够给卡充值 %.2f USD（可用卡里余额最高 %.2f USD，"
            "本次约需 %.2f USD）。请先给 VCC 账户充值，或把卡内余额退回账户"
            % (info.get("account_balance"), info.get("recharge"), best, need))


def _note_funds(info: dict | None, reason: str) -> None:
    global _FUNDS_LAST
    with _LOCK:
        _FUNDS_LAST = {"ok": info is None, "at": _now_sgt().isoformat(timespec="seconds"),
                       "detail": dict(info or {}), "reason": reason}


# ---- 本小时提交阶段失败过的卡：换候选时先避开 ----
#
# 2026-12-08 22:26 卡尾 1588 第一次被拦：22:1x 它给 #359 提交后打码超时，10 分钟
# 后的下一轮随机又抽到它给 #360，提交即 not approved，卡里 19.48 USD 压死。12-06
# 烧掉的三张（8477、8367、7134）也都是"刚失败、马上再用"的顺序；而隔几小时
# 再用没事（0111、2309 都是失败后隔天一次过）。机制不明，但同一小时里不重用
# 刚提交失败的卡没有坏处。换小时自动清空。
# 只记提交阶段的失败（_is_submit_failure）：填卡之前就倒下的和卡无关。
_HOT_CARDS: dict[str, set[str]] = {}      # 计划小时 -> 这个小时里提交阶段失败过的卡尾


def _note_hot_card(slot: str, card_mask: str) -> None:
    tail = _card_tail(card_mask)
    if not tail:
        return
    with _LOCK:
        _HOT_CARDS.setdefault(slot, set()).add(tail)
        for stale in [k for k in _HOT_CARDS if k != slot]:
            _HOT_CARDS.pop(stale, None)      # 只留当前小时


def _hot_cards(slot: str) -> set[str]:
    with _LOCK:
        return set(_HOT_CARDS.get(slot) or ())


def run_once(*, force: bool = False) -> dict:
    """执行一次检查；满足条件就给一个账号发起订阅。

    force=True 时忽略整点判断，用于手动触发和联调。
    """
    now = _now_sgt()
    slot = _slot_id(now)

    if not is_enabled():
        return {"ok": False, "acted": False, "reason": "自动订阅未启用"}

    if not force:
        if now.hour not in _hours():
            return {"ok": True, "acted": False,
                    "reason": "当前 %02d 点不在计划内" % now.hour}
        from core import db
        if str(db.get_meta(_DONE_SLOT_KEY) or "") == slot:
            return {"ok": True, "acted": False, "reason": "本整点已处理过"}
        # 失败后的最小重试间隔。支付失败不再占用整点（环境类错误换号也没用），
        # 调度线程每分钟都会看到"整点未处理"，没有这道闸就等于每分钟重试一次，
        # 每次都要拉出口、提链、登录，白烧代理流量。
        try:
            last_ts = float(db.get_meta(_ATTEMPT_KEY) or 0)
        except (TypeError, ValueError):
            last_ts = 0.0
        wait_min = float(_cfg("AUTO_SUBSCRIBE_RETRY_INTERVAL_MIN", 15) or 0)
        if last_ts > 0 and wait_min > 0:
            elapsed_min = (time.time() - last_ts) / 60.0
            if elapsed_min < wait_min:
                return {"ok": True, "acted": False,
                        "reason": "距上次尝试仅 %.0f 分钟，间隔 %d 分钟后再试"
                                  % (elapsed_min, int(wait_min))}

    busy = _busy()
    if busy:
        return {"ok": True, "acted": False, "reason": busy}

    cands = find_candidates()
    if not cands:
        if not force:
            from core import db
            db.set_meta(_DONE_SLOT_KEY, slot)
        return {"ok": True, "acted": False, "reason": "没有待订阅的单席位账号"}

    # ---- 优惠码轮级前置闸门：池子空了整轮直接跳过 ----
    #
    # 2026-11-20 补跑事故：最后一个码被 #162 领走后卡在 using
    # （reclaim_stale_promo_codes 写了但从未被调用），#163/#165 领不到码
    # 仍各跑一整轮流程，最后被金额闸门拦下（无码 = 原价，超八折上限），
    # 3 连败烧完本轮。
    # 轮级先回收卡在 using 的陈旧码（上次运行异常退出留下的），再数
    # unused：没有码整轮直接跳过，按 15 分钟重试间隔等新码入库。
    # 闸门自身出问题不能卡死订阅——统计失败就放行，候选级闸门兜底。
    try:
        from core.team_checkout_service import (get_promo_stats,
                                                reclaim_stale_promo_codes)
        reclaimed = reclaim_stale_promo_codes()
        if reclaimed.get("count"):
            logger.warning("[自动订阅] 回收 %d 个未完成支付的陈旧优惠码：%s",
                           reclaimed.get("count"),
                           ",".join(reclaimed.get("freed") or []))
        if not int(get_promo_stats().get("unused") or 0):
            if not force:
                from core import db
                db.set_meta(_ATTEMPT_KEY, str(time.time()))
            logger.error("[自动订阅] 优惠码池没有可用码，本轮跳过"
                         "（导入新码后自动恢复）")
            return {"ok": False, "acted": False,
                    "reason": "优惠码池没有可用码（轮级前置闸门）", "tried": []}
    except Exception:  # noqa: BLE001 - 闸门自身故障不能卡死订阅
        logger.warning("[自动订阅] 优惠码轮级闸门异常，跳过检查", exc_info=True)

    # ---- 资金轮级前置闸门：这一轮付不起就整轮不碰号 ----
    #
    # 和上面的优惠码闸门同一个位置、同一个口径：按 15 分钟重试间隔复查，
    # 充值后不用等下个整点。闸门自身出问题（VCC 接口查询失败）照旧放行。
    try:
        shortage = _funds_shortage()
    except Exception:  # noqa: BLE001 - 闸门自身故障不能卡死订阅
        shortage = None
        logger.warning("[自动订阅] 资金轮级闸门异常，跳过检查", exc_info=True)
    if shortage is not None:
        reason = _funds_message(shortage) + "（轮级前置闸门）"
        _note_funds(shortage, reason)
        if not force:
            from core import db
            db.set_meta(_ATTEMPT_KEY, str(time.time()))
        logger.error("[自动订阅] %s，本轮跳过、不碰任何候选（充值后 %.0f 分钟内自动恢复）",
                     reason, float(_cfg("AUTO_SUBSCRIBE_RETRY_INTERVAL_MIN", 15) or 0))
        return {"ok": False, "acted": False, "reason": reason, "tried": []}
    _note_funds(None, "")

    # 按顺序逐个尝试：遇到死号就标记为废号并换下一个，其余错误直接停。
    #
    # 旧逻辑只试 cands[0]，失败就放弃且立刻占用整点。#104 那种"token 被吊销
    # 但没被标记"的号会稳居队首，让每个整点都在它身上撞死（2026-11-18 的
    # 18:00 和 20:00 就这么废掉的）。现在死号会被踢出队列，后面的活号能轮到。
    if not force:
        from core import db
        db.set_meta(_ATTEMPT_KEY, str(time.time()))
    tried: list[dict] = []
    last_res: dict = {}
    from core import db
    if not force:
        db.set_meta(_ATTEMPT_KEY, str(time.time()))

    # ---- 轮转起点：游标（上次尝试过的账号）之后，到尾回绕到第一个 ----
    try:
        cursor = int(db.get_meta(_CURSOR_KEY) or 0)
    except (TypeError, ValueError):
        cursor = 0
    start_idx = len(cands)
    for i, acc in enumerate(cands):
        if int(acc.get("id") or 0) > cursor:
            start_idx = i
            break
    if start_idx == len(cands):
        start_idx = 0
    ordered = cands[start_idx:] + cands[:start_idx]

    # ---- 静默拒付待重订优先：提到队首，本轮第一单排除上轮失败的卡 ----
    retry = consume_retry()
    exclude_tail = ""
    if retry:
        rid, exclude_tail = retry
        ridx = next((i for i, a in enumerate(ordered)
                     if int(a.get("id") or 0) == rid), None)
        if ridx is None:
            # 已订阅成功/被标记死号/不在候选：标记无处可用，本轮作废
            logger.info("[自动订阅] 待重订账号 #%s 已不在候选，放弃重订", rid)
            exclude_tail = ""
        else:
            ordered.insert(0, ordered.pop(ridx))
            logger.warning("[自动订阅] 账号 #%s 上轮静默拒付，本轮优先重订"
                           "（第 1 单排除卡尾 %s）", rid, exclude_tail or "-")

    env_fail_streak = 0
    # 本小时提交阶段失败过的卡：换候选时先避开（名单跨轮保留，换小时清空）
    hot = _hot_cards(slot)
    for idx, acc in enumerate(ordered):
        acc_id = int(acc.get("id") or 0)
        email = str(acc.get("email") or "")

        logger.warning("[自动订阅] 开始为账号 #%s %s 订阅 Team（候选 %d 个，第 %d 个）",
                       acc_id, email, len(ordered), idx + 1)
        try:
            # 待重订账号是本轮第一单：选卡排除上轮静默拒付的那张卡
            # （避让名单有内容才传，保持 start_subscription 的老调用方式不变）
            extra = {"avoid_card_tails": set(hot)} if hot else {}
            res = start_subscription(acc_id,
                                     exclude_card_tail=exclude_tail if idx == 0 else "",
                                     **extra)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[自动订阅] 发起失败：账号 #%s", acc_id)
            res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

        # 提交阶段失败的卡（点了付款之后才倒下），这个小时里不再给别的号用
        if not res.get("ok") and res.get("card_failed"):
            tail = _card_tail(res.get("card"))
            if tail and tail not in hot:
                hot.add(tail)
                _note_hot_card(slot, tail)
                logger.info("[自动订阅] 卡尾 %s 刚提交失败，本小时换候选时先避开", tail)

        message = str(res.get("message") or res.get("error") or "")
        tried.append({"account_id": acc_id, "email": email, "ok": bool(res.get("ok")),
                      "reason": message})
        last_res = res

        if res.get("ok"):
            if not force:
                db.set_meta(_DONE_SLOT_KEY, slot)
            # 成功也推游标：下个整点从"本次成功 +1"开始，不重复骚扰刚订完的号
            db.set_meta(_CURSOR_KEY, str(acc_id))
            return {"ok": True, "acted": True, "account_id": acc_id, "email": email,
                    "reason": message, "session_id": res.get("session_id") or "",
                    "tried": tried}

        if _is_dead_account_error(message):
            # 死号：标记移出队列即可。不推进游标——它已从后续候选里消失，
            # 推了反而让"成功位 +1"的语义错位。
            _mark_account_dead(acc_id, message)
            continue

        # 环境/风控类失败：推游标换下一个号接着试（15 分钟后的重试
        # 就会从新游标起，不再死磕同一个号）；连续 3 个都失败才放弃
        # 本轮，不占用整点。
        db.set_meta(_CURSOR_KEY, str(acc_id))
        env_fail_streak += 1

        # 风控熔断：同一小时被 not approved 拦满就占掉整点，别再喂给风控。
        # 放在"连续 3 个环境失败"之前——两者同时成立时按熔断收尾，
        # 15 分钟后才不会再起一轮。
        if not force and _is_risk_block(message):
            count = _note_risk_block(slot)
            limit = _risk_block_limit()
            if 0 < limit <= count:
                db.set_meta(_DONE_SLOT_KEY, slot)
                logger.error("[自动订阅] 风控熔断：本小时已被 not approved 拦 %d 次"
                             "（上限 %d，最后：账号 #%s %s），本整点不再重试",
                             count, limit, acc_id, email)
                return {"ok": False, "acted": True, "account_id": acc_id,
                        "email": email, "reason": message, "tried": tried,
                        "fused": True, "risk_blocks": count}

        if env_fail_streak >= _MAX_ENV_FAILURES:
            logger.error("[自动订阅] 连续 %d 个候选失败（最后：账号 #%s %s），"
                         "本轮放弃、不占整点：%s",
                         env_fail_streak, acc_id, email, message)
            return {"ok": False, "acted": True, "account_id": acc_id, "email": email,
                    "reason": message, "tried": tried}
        logger.warning("[自动订阅] 账号 #%s 订阅失败（环境类），换下一个候选：%s",
                       acc_id, message)

    # 循环走完还没成功：全是死号则占用整点防空转；候选不足 3 个但全是
    # 环境失败时，按环境失败同口径不占整点。
    if env_fail_streak == 0:
        if not force:
            db.set_meta(_DONE_SLOT_KEY, slot)
        logger.error("[自动订阅] 全部 %d 个候选账号都已失效，本轮无可用账号", len(cands))
        return {"ok": False, "acted": False,
                "reason": "候选账号全部失效（均为死号）", "tried": tried}
    logger.error("[自动订阅] %d 个候选全部环境类失败，本轮放弃、不占整点",
                 len(ordered))
    return {"ok": False, "acted": True,
            "reason": str(last_res.get("message") or last_res.get("error") or ""),
            "tried": tried}


def _card_blacklist() -> set[str]:
    """不参与随机选卡的卡号后四位。

    三部分合并：
      - 配置 AUTO_SUBSCRIBE_CARD_BLACKLIST：人工指定（风控标记、留作他用等）
      - storage_meta auto_sub_card_blacklist：静默拒付自动拉黑（见
        record_card_decline），同一张卡累计 2 次"提交成功但套餐未生效"
        就自动进这里
      - storage_meta auto_sub_card_blocks：被 OpenAI 风控拦截过一次的卡
        （见 record_card_block），隔离期内不参与选卡，到期自动放回

    某张卡被风控标记、留作他用、或余额是给别的流程备的，都不该被
    自动订阅抽到。
    """
    raw = _cfg("AUTO_SUBSCRIBE_CARD_BLACKLIST", "")
    if isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = str(raw or "").replace("，", ",").split(",")
    out = set()
    for p in parts:
        s = "".join(ch for ch in str(p) if ch.isdigit())
        if s:
            out.add(s[-4:])
    out |= auto_blacklist()
    out |= blocked_cards()
    return out


_CARD_USAGE_KEY = "auto_sub_card_usage"


def card_usage() -> dict[str, int]:
    """每张卡的使用次数，按卡号后四位计。

    存在 storage_meta 里而不是新建表：这是个很小的计数，加表要迁移、
    要备份，不划算。VCC 托管卡来自远端 API，本地也没有卡表可挂。
    """
    import json

    from core import db
    try:
        raw = db.get_meta(_CARD_USAGE_KEY) or "{}"
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 - 计数坏了不该让订阅停摆
        logger.warning("[自动订阅] 卡使用次数读取失败，按全 0 处理", exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def note_card_used(card_mask: str) -> None:
    """记一次使用。支付真正发起后才调，没发起的不算。"""
    import json

    from core import db
    tail = "".join(ch for ch in str(card_mask or "") if ch.isdigit())[-4:]
    if not tail:
        return
    try:
        data = card_usage()
        data[tail] = data.get(tail, 0) + 1
        db.set_meta(_CARD_USAGE_KEY, json.dumps(data, ensure_ascii=False))
        logger.info("[自动订阅] 卡 %s 使用次数 -> %d", tail, data[tail])
    except Exception:  # noqa: BLE001 - 记不上不影响已发起的支付
        logger.warning("[自动订阅] 记录卡使用次数失败", exc_info=True)


# ---- 静默拒付：卡自动拉黑 + 账号待重订 ----
#
# 2026-11-30 18:00 事故：#243 用卡 1090 提交支付 EGP 920，页面无报错、
# 卡分文未扣、套餐 4 轮确认仍 free，按"未生效"回滚登记。此类失败发生在
# 调度器拿到"已发起"返回之后，原有的重试机制（同步失败换候选）够不着：
# 账号被游标跳过，要等轮转绕完一圈才有机会重订；坏卡也继续留在随机池。
# 这里补两条自动处置：卡拒付计数拉黑、账号下个整点优先重订（排除上轮卡）。

_CARD_BLACKLIST_AUTO_KEY = "auto_sub_card_blacklist"   # 静默拒付自动拉黑的卡尾列表
_CARD_DECLINES_KEY = "auto_sub_card_declines"          # 卡尾 -> 静默拒付次数
_CARD_DECLINE_LIMIT = 2        # 同一张卡累计 N 次静默拒付自动拉黑

_CARD_SUCCESS_KEY = "auto_sub_card_success"            # 卡尾 -> 成功订阅次数

_RETRY_ACCOUNT_KEY = "auto_sub_retry_account"   # 待重订账号 id
_RETRY_CARD_KEY = "auto_sub_retry_card"         # 上轮失败的卡尾（重订时排除）
_RETRY_ATTEMPTS_KEY = "auto_sub_retry_attempts"  # 已自动重订次数
RETRY_MAX_ATTEMPTS = 3          # 同一账号最多自动重订次数，超过则交回轮转


def _meta_json(key: str, default):
    import json

    from core import db
    try:
        raw = db.get_meta(key)
        if not raw:
            return default
        data = json.loads(raw)
        return data if data is not None else default
    except Exception:  # noqa: BLE001 - 元数据坏了不该停摆，按默认值走
        logger.warning("[自动订阅] 元数据 %s 读取失败，按默认值处理", key,
                       exc_info=True)
        return default


def auto_blacklist() -> set[str]:
    """静默拒付自动拉黑的卡尾集合（storage_meta）。"""
    data = _meta_json(_CARD_BLACKLIST_AUTO_KEY, [])
    if not isinstance(data, (list, tuple)):
        return set()
    out = set()
    for p in data:
        s = "".join(ch for ch in str(p) if ch.isdigit())
        if s:
            out.add(s[-4:])
    return out


# ---- 烧卡隔离 ----
#
# 2026-12-06 复盘 11-19 以来的 161 次提交：一张卡第一次被
# "payment was not approved" 拦下之后，44 次重试 0 次成功（卡尾 5290 最长
# 62 小时没恢复）；从没被拦过的卡 117 次里过了 112 次。被拦过的卡换号、
# 换出口、换登录方式都没用，再试只会多烧一个号。所以被拦一次就隔离，
# 到期自动放回——没人知道会不会恢复，给个到期时间比永久拉黑稳妥。
_CARD_BLOCKS_KEY = "auto_sub_card_blocks"   # 卡尾 -> 首次被拦的 UNIX 时间戳


def _card_block_days() -> float:
    """隔离天数；<= 0 表示永久。"""
    try:
        return float(_cfg("AUTO_SUBSCRIBE_CARD_BLOCK_DAYS", 30))
    except (TypeError, ValueError):
        return 30.0


def card_blocks() -> dict:
    """隔离名单原样返回：卡尾 -> 首次被拦时间戳（含已到期的，留作记录）。"""
    data = _meta_json(_CARD_BLOCKS_KEY, {})
    return dict(data) if isinstance(data, dict) else {}


def blocked_cards(now: float | None = None) -> set[str]:
    """当前仍在隔离期内的卡尾。时间戳坏了的按仍在隔离处理（宁可不用）。"""
    now = time.time() if now is None else now
    days = _card_block_days()
    out = set()
    for tail, ts in card_blocks().items():
        tail = "".join(ch for ch in str(tail) if ch.isdigit())[-4:]
        if not tail:
            continue
        if days <= 0:
            out.add(tail)
            continue
        try:
            still = now - float(ts) < days * 86400
        except (TypeError, ValueError):
            still = True
        if still:
            out.add(tail)
    return out


def record_card_block(card_mask: str, message: str, *, at: float | None = None) -> bool:
    """提交后被 OpenAI 风控拦截时把这张卡隔离起来，返回是否新隔离。

    只认风控拦截的文案（_is_risk_block）；发卡行拒付（card was declined）
    走原来的静默拒付计数，不进这里。已在名单里的不重复记，保留首次时间。
    at 可回填首次被拦的时间戳（补录历史烧卡用）。
    """
    if not _is_risk_block(message):
        return False
    tail = "".join(ch for ch in str(card_mask or "") if ch.isdigit())[-4:]
    if not tail or tail in card_blocks():
        return False
    blocks = card_blocks()
    blocks[tail] = float(time.time() if at is None else at)
    try:
        from core import db
        db.set_meta(_CARD_BLOCKS_KEY, json.dumps(blocks, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 记不上不该影响失败返回
        logger.warning("[自动订阅] 记录烧卡隔离失败：卡尾 %s", tail, exc_info=True)
        return False
    days = _card_block_days()
    logger.error("[自动订阅] 卡尾 %s 被 OpenAI 风控拦截，隔离 %s"
                 "（被拦过的卡此后再没通过过，不再参与选卡）",
                 tail, "永久" if days <= 0 else "%.0f 天" % days)
    return True


def record_card_decline(card_tail: str) -> bool:
    """登记一次静默拒付（提交成功但套餐未生效）。同卡累计到
    _CARD_DECLINE_LIMIT 次自动拉黑（并入 _card_blacklist）。
    返回是否刚刚因此拉黑。"""
    import json

    from core import db
    tail = "".join(ch for ch in str(card_tail or "") if ch.isdigit())[-4:]
    if not tail:
        return False
    try:
        data = _meta_json(_CARD_DECLINES_KEY, {})
        if not isinstance(data, dict):
            data = {}
        count = int(data.get(tail) or 0) + 1
        data[tail] = count
        db.set_meta(_CARD_DECLINES_KEY, json.dumps(data, ensure_ascii=False))
        if count >= _CARD_DECLINE_LIMIT:
            bl = sorted(auto_blacklist() | {tail})
            db.set_meta(_CARD_BLACKLIST_AUTO_KEY,
                        json.dumps(bl, ensure_ascii=False))
            logger.error("[自动订阅] 卡尾 %s 已累计 %d 次静默拒付，自动拉黑"
                         "（当前自动拉黑名单：%s）", tail, count, ",".join(bl))
            return True
        logger.warning("[自动订阅] 卡尾 %s 静默拒付计数 -> %d/%d",
                       tail, count, _CARD_DECLINE_LIMIT)
        return False
    except Exception:  # noqa: BLE001 - 记不上不影响回滚主流程
        logger.warning("[自动订阅] 记录卡拒付计数失败", exc_info=True)
        return False


def record_card_success(card_tail: str) -> None:
    """记一次成功订阅（支付确认套餐生效后调用），按卡号后四位计。

    与 note_card_used（发起即计）不同：静默拒付被回滚的、支付没提交成
    的都不算，卡池页展示的"成功订阅"以此为准。
    """
    import json

    from core import db
    tail = "".join(ch for ch in str(card_tail or "") if ch.isdigit())[-4:]
    if not tail:
        return
    try:
        data = _meta_json(_CARD_SUCCESS_KEY, {})
        if not isinstance(data, dict):
            data = {}
        data[tail] = int(data.get(tail) or 0) + 1
        db.set_meta(_CARD_SUCCESS_KEY, json.dumps(data, ensure_ascii=False))
        logger.info("[自动订阅] 卡 %s 成功订阅次数 -> %d", tail, data[tail])
    except Exception:  # noqa: BLE001 - 记不上不影响已成功的订阅
        logger.warning("[自动订阅] 记录卡成功订阅次数失败", exc_info=True)


def card_success() -> dict[str, int]:
    """每张卡的成功订阅次数，按卡号后四位计（给卡池页展示）。"""
    data = _meta_json(_CARD_SUCCESS_KEY, {})
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


_OFFER_REJECTED_KEY = "auto_sub_offer_rejected"   # 账号 id -> 确认支付时优惠被拒的次数


def record_offer_rejection(account_id) -> int:
    """登记一次"确认支付时优惠被拒"（页面弹 This offer can’t be applied）。返回累计次数。

    账号级问题：换码、换卡照样被拒（2026-12-02 #236 实证），钱没扣、码没消耗。
    只计数供人判断，不自动踢出候选——优惠活动整体出问题时会把好号也误标。
    """
    import json

    from core import db
    aid = int(account_id or 0)
    if aid <= 0:
        return 0
    try:
        data = _meta_json(_OFFER_REJECTED_KEY, {})
        if not isinstance(data, dict):
            data = {}
        count = int(data.get(str(aid)) or 0) + 1
        data[str(aid)] = count
        db.set_meta(_OFFER_REJECTED_KEY, json.dumps(data, ensure_ascii=False))
        logger.error("[自动订阅] 账号 #%s 确认支付时优惠被拒（第 %d 次）："
                     "码未被消耗、钱没扣；疑似该账号不符合优惠条件", aid, count)
        return count
    except Exception:  # noqa: BLE001 - 记不上不影响主流程
        logger.warning("[自动订阅] 记录账号优惠被拒失败", exc_info=True)
        return 0


def offer_rejections() -> dict[int, int]:
    """账号 id -> 优惠被拒次数。"""
    data = _meta_json(_OFFER_REJECTED_KEY, {})
    if not isinstance(data, dict):
        return {}
    out: dict[int, int] = {}
    for key, value in data.items():
        try:
            out[int(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def mark_retry(account_id: int, card_tail: str) -> None:
    """静默拒付后登记待重订：下个整点优先订它，选卡排除上轮失败的卡。

    attempts 超过 RETRY_MAX_ATTEMPTS 就不再登记——连续几次换卡都订不上
    说明问题多半在账号本身（风控/地区），交回正常轮转，别每轮空烧码。
    """
    import json

    from core import db
    try:
        attempts = int(db.get_meta(_RETRY_ATTEMPTS_KEY) or 0) + 1
        if attempts > RETRY_MAX_ATTEMPTS:
            logger.error("[自动订阅] 账号 #%s 已自动重订 %d 次仍静默拒付，"
                         "不再自动重订，交回正常轮转", account_id, attempts - 1)
            db.set_meta(_RETRY_ACCOUNT_KEY, "")
            db.set_meta(_RETRY_CARD_KEY, "")
            db.set_meta(_RETRY_ATTEMPTS_KEY, "")
            return
        db.set_meta(_RETRY_ACCOUNT_KEY, str(int(account_id or 0)))
        db.set_meta(_RETRY_CARD_KEY, str(card_tail or ""))
        db.set_meta(_RETRY_ATTEMPTS_KEY, str(attempts))
        logger.warning("[自动订阅] 账号 #%s 已登记待重订（第 %d/%d 次，"
                       "重订时排除卡尾 %s）",
                       account_id, attempts, RETRY_MAX_ATTEMPTS, card_tail or "-")
    except Exception:  # noqa: BLE001
        logger.warning("[自动订阅] 登记待重订失败", exc_info=True)


def consume_retry() -> tuple[int, str] | None:
    """取走并清除待重订标记，返回 (账号 id, 要排除的卡尾)；没有则 None。

    attempts 计数不清零：它记录"自上次支付确认成功以来连续自动重订了
    几轮"，跨轮累计上限才有意义——2026-12-01 补跑 #243 实证：消费时把
    计数清了，回滚重新登记永远从第 1 次起，RETRY_MAX_ATTEMPTS 形同虚设，
    会每个整点无限重订。计数在支付确认生效时重置（reset_retry_attempts）。
    """
    import json

    from core import db
    try:
        rid = str(db.get_meta(_RETRY_ACCOUNT_KEY) or "").strip()
        if not rid:
            return None
        tail = str(db.get_meta(_RETRY_CARD_KEY) or "").strip()
        db.set_meta(_RETRY_ACCOUNT_KEY, "")
        db.set_meta(_RETRY_CARD_KEY, "")
        # _RETRY_ATTEMPTS_KEY 故意保留
        return int(rid), tail
    except (TypeError, ValueError):
        return None


def reset_retry_attempts() -> None:
    """支付确认生效后把连续重订计数清零，重新起算。"""
    from core import db
    try:
        db.set_meta(_RETRY_ATTEMPTS_KEY, "")
    except Exception:  # noqa: BLE001
        logger.warning("[自动订阅] 重置重订计数失败", exc_info=True)


def _pending_retry() -> tuple[int, str, int] | None:
    """看待重订标记（不清除），给 status() 展示用。"""
    import json

    from core import db
    try:
        rid = str(db.get_meta(_RETRY_ACCOUNT_KEY) or "").strip()
        if not rid:
            return None
        tail = str(db.get_meta(_RETRY_CARD_KEY) or "").strip()
        attempts = int(db.get_meta(_RETRY_ATTEMPTS_KEY) or 0)
        return int(rid), tail, attempts
    except (TypeError, ValueError):
        return None


# ---- 订阅成功后给导入的账号换绑 2FA ----
#
# 买来的席位号（import-seat 导入）卖家同时握着邮箱、密码和 2FA 密钥，付费后
# 必须把 2FA 换成本地新生成的，否则卖家照样能登进已付费的号。系统自己注册的
# outlook 号不在此列（密钥本来就是本地生成的）。
#
# 导入预热在测出单席位时会换绑一次（core.seat_warmup_service._rotate_2fa），
# 但手工补跑的号、预热时换绑失败的号会漏掉，所以这里兜底：导入的号一旦付费
# 生效，隔 AUTO_SUBSCRIBE_ROTATE_2FA_DELAY_MIN 分钟还没换绑过就补换。
# 2026-12-07 #341/#342/#353 就是手工补跑、没走预热换绑的例子。
_ROTATE_2FA_KEY = "auto_sub_rotate_2fa"   # 账号 id -> {"n": 已试次数, "last": 时间戳, "error": ...}
_ROTATE_2FA_BACKOFF_SEC = 15 * 60         # 失败后等 15 分钟 × 已试次数再试
_LAST_ROTATE: dict = {}


def _rotate_2fa_enabled() -> bool:
    return bool(_cfg("AUTO_SUBSCRIBE_ROTATE_2FA_AFTER_SUB", True))


def _rotate_2fa_delay_sec() -> float:
    try:
        return max(0.0, float(_cfg("AUTO_SUBSCRIBE_ROTATE_2FA_DELAY_MIN", 10) or 0)) * 60.0
    except (TypeError, ValueError):
        return 600.0


def _rotate_2fa_max_attempts() -> int:
    try:
        return int(_cfg("AUTO_SUBSCRIBE_ROTATE_2FA_MAX_ATTEMPTS", 6) or 0)
    except (TypeError, ValueError):
        return 6


def _rotate_2fa_skip_ids() -> set[int]:
    """明确不自动换绑的账号 id（AUTO_SUBSCRIBE_ROTATE_2FA_SKIP_IDS，逗号分隔）。

    给"知道该换、但想挑时间手工换"的号留的口子；名单清掉后下一拍就会接着换。
    """
    out: set[int] = set()
    for part in str(_cfg("AUTO_SUBSCRIBE_ROTATE_2FA_SKIP_IDS", "") or "").replace("，", ",").split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def _is_imported_seat(acc: dict) -> bool:
    """import-seat 导入的号（extra_json 里 imported_seat 为真）。"""
    extra = acc.get("extra_json") if isinstance(acc, dict) else None
    if isinstance(extra, str):
        try:
            extra = json.loads(extra or "{}")
        except ValueError:
            extra = {}
    return bool(isinstance(extra, dict) and extra.get("imported_seat"))


def _paid_seconds_ago(acc: dict, now: float) -> float | None:
    """paid_at 距今多少秒；库里存的是不带时区的 UTC，解析不了返回 None。"""
    raw = str(acc.get("paid_at") or "").strip()
    if not raw:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return now - stamp.timestamp()


def _rotated_by_us(acc: dict) -> bool:
    """换绑过：成功且 trigger 是 rotate:*（注册时首次设置 2FA 的 registration_auto 不算）。"""
    return (bool(acc.get("totp_setup_ok"))
            and str(acc.get("totp_setup_status") or "") == "success"
            and str(acc.get("totp_setup_trigger") or "").startswith("rotate"))


def rotate_2fa_due(now: float | None = None) -> list[dict]:
    """已付费、还没换绑 2FA、过了等待期的导入号，按付费时间先后。"""
    from core import db

    now = time.time() if now is None else now
    delay = _rotate_2fa_delay_sec()
    skip = _rotate_2fa_skip_ids()
    out: list[dict] = []
    try:
        raw = db.list_accounts(limit=5000, archived="0")
        rows = raw.get("items") if isinstance(raw, dict) else (raw or [])
    except Exception:  # noqa: BLE001
        logger.exception("[自动订阅] 读取账号失败（订阅后换绑 2FA）")
        return out
    for r in rows:
        if not _is_imported_seat(r) or _rotated_by_us(r):
            continue
        if int(r.get("id") or 0) in skip:
            continue
        age = _paid_seconds_ago(r, now)
        if age is None or age < delay:
            continue
        out.append(r)
    out.sort(key=lambda r: str(r.get("paid_at") or ""))
    return out


def _rotate_2fa_state() -> dict:
    try:
        state = _meta_json(_ROTATE_2FA_KEY, {})
    except Exception:  # noqa: BLE001
        state = {}
    return state if isinstance(state, dict) else {}


def rotate_imported_2fa_once(now: float | None = None) -> dict:
    """给"已付费但还没换绑 2FA"的导入号补换绑，一次最多一个。

    调度线程每拍经 start_rotate_2fa_tick() 在独立线程里触发（登录 + enroll +
    激活通常几十秒，出口被拦时挨个换出口会更久），不占调度线程。
    """
    now = time.time() if now is None else now
    if not _rotate_2fa_enabled():
        return _note_rotate_2fa({"ok": True, "account_id": None, "reason": "订阅后换绑 2FA 未启用"})

    from core import totp_rotate_service

    state = _rotate_2fa_state()
    limit = _rotate_2fa_max_attempts()
    picked = None
    for acc in rotate_2fa_due(now):
        aid = int(acc.get("id") or 0)
        if aid <= 0:
            continue
        # 别人的活儿在进行中就让路：换绑按钮、首次设置 2FA 的队列
        if totp_rotate_service.is_running(aid):
            continue
        if str(acc.get("totp_setup_status") or "") in {"queued", "running"}:
            continue
        rec = state.get(str(aid)) or {}
        n = int(rec.get("n") or 0) if isinstance(rec, dict) else 0
        if n >= limit:
            continue                # 试够了，等人工；status() 的 rotate_2fa 里看得到
        if n and now - float(rec.get("last") or 0) < _ROTATE_2FA_BACKOFF_SEC * n:
            continue
        picked = (aid, n + 1)
        break

    if picked is None:
        return _note_rotate_2fa({"ok": True, "account_id": None})

    aid, attempt = picked
    res = totp_rotate_service.rotate_totp_secret(aid, trigger="seat_sub")
    err = "" if res.get("ok") else str(res.get("error") or "")[:200]
    if res.get("ok"):
        state.pop(str(aid), None)
        logger.info("[自动订阅] 导入号 #%s 已付费，自动换绑 2FA 完成（旧密钥已备份到 cache/totp_backups）", aid)
    else:
        state[str(aid)] = {"n": attempt, "last": now, "error": err}
        left = _rotate_2fa_max_attempts() - attempt
        logger.warning("[自动订阅] 导入号 #%s 订阅后换绑 2FA 失败（第 %d 次）：%s%s",
                       aid, attempt, err, "" if left > 0 else "；已达上限，等人工处理")
    try:
        from core import db
        db.set_meta(_ROTATE_2FA_KEY, json.dumps(state, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.exception("[自动订阅] 写入换绑 2FA 重试状态失败")
    return _note_rotate_2fa({"ok": bool(res.get("ok")), "account_id": aid,
                             "attempt": attempt, "error": err})


def _note_rotate_2fa(res: dict) -> dict:
    global _LAST_ROTATE
    res["at"] = _now_sgt().isoformat(timespec="seconds")
    with _LOCK:
        _LAST_ROTATE = res
    return res


# ---- 订阅成功后给还没有 2FA 的号补开 ----
#
# 候选筛选（find_candidates）不看 2FA，注册时 2FA 没开成的号照样会被订掉，付费后
# 账号表里一直没有密钥（2026-12-12 #280：注册后自动开 2FA 被 403 拦下，照样订成
# Team）。已付费、过了等待期还没有 totp_secret 的号，这里排队补开。
#
# 走的是「开启2FA」按钮那条后台队列（core.twofa_service），不是换绑——换绑要旧
# 密钥，这些号本来就没有。等待期、重试次数、退避、跳过名单沿用上面换绑那一套。
# 入队是异步的，结果等 future 完成时经回调记回来。
_SETUP_2FA_KEY = "auto_sub_setup_2fa"     # 账号 id -> {"n": 已试次数, "last": 时间戳, "error": ...}
_SETUP_2FA_TRIGGER = "sub_auto"
_LAST_SETUP_2FA: dict = {}
_SETUP_2FA_LOCK = threading.Lock()        # 回调在 2FA 队列的线程里跑，和调度线程都会改状态


def _setup_2fa_enabled() -> bool:
    return bool(_cfg("AUTO_SUBSCRIBE_SETUP_2FA_AFTER_SUB", True))


def missing_2fa_due(now: float | None = None) -> list[dict]:
    """已付费、库里没有 2FA 密钥、过了等待期的号，按付费时间先后。"""
    from core import db

    now = time.time() if now is None else now
    delay = _rotate_2fa_delay_sec()
    skip = _rotate_2fa_skip_ids()
    out: list[dict] = []
    try:
        raw = db.list_accounts(limit=5000, archived="0")
        rows = raw.get("items") if isinstance(raw, dict) else (raw or [])
    except Exception:  # noqa: BLE001
        logger.exception("[自动订阅] 读取账号失败（订阅后补开 2FA）")
        return out
    for r in rows:
        if str(r.get("totp_secret") or "").strip():
            continue
        aid = int(r.get("id") or 0)
        if aid <= 0 or aid in skip:
            continue
        # 已知停用的号不补：登录只会撞 account_deactivated。口径同 find_candidates
        if (str(r.get("live_check_status") or "") == "deactivated"
                or _is_dead_account_error(str(r.get("live_check_error") or ""))):
            continue
        age = _paid_seconds_ago(r, now)
        if age is None or age < delay:
            continue
        out.append(r)
    out.sort(key=lambda r: str(r.get("paid_at") or ""))
    return out


def _setup_2fa_state() -> dict:
    try:
        state = _meta_json(_SETUP_2FA_KEY, {})
    except Exception:  # noqa: BLE001
        state = {}
    return state if isinstance(state, dict) else {}


def _save_setup_2fa_state(state: dict) -> None:
    try:
        from core import db
        db.set_meta(_SETUP_2FA_KEY, json.dumps(state, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.exception("[自动订阅] 写入补开 2FA 重试状态失败")


def _account_pay_session_active(account_id: int) -> bool:
    """这个号的支付会话还没结束（多半是套餐确认还在轮询）。

    开 2FA 要重新认证，会把支付会话手里的 accessToken 作废，确认线程就会把
    刚付成功的单判成"未生效"并回滚。等待期（10 分钟）本来就比确认窗口
    （约 3.5 分钟）长，这里是多留的一道保险。
    """
    try:
        from core.vcc_pay_session import list_active
        sess = list_active()
        return bool(sess) and int(getattr(sess, "account_id", 0) or 0) == int(account_id)
    except Exception:  # noqa: BLE001
        return False


def _setup_2fa_retry_proxy(acc: dict, attempts: int, previous_error: str) -> str | None:
    """上一次补开是被 403 拦的（出口被 Cloudflare 拦，和号无关）：这次换一个代理池出口。

    账号自己保存的出口不动，只是这一次不用它——后续查活、换绑仍按原来的出口走
    （和 core.totp_rotate_service._fresh_login 的"403 换下一个"同一个思路）。
    按已试次数在池子里往后轮，免得每次都撞同一个备用出口；没有别的出口返回 None。
    """
    if "403" not in str(previous_error or ""):
        return None
    try:
        from config import proxy as proxy_cfg
        saved = str(acc.get("proxy_used") or "").strip()
        alts = [str(p).strip() for p in (getattr(proxy_cfg, "PROXY_POOL", None) or [])
                if str(p).strip() and str(p).strip() != saved]
    except Exception:  # noqa: BLE001 - 读不到池子就沿用原出口
        return None
    if not alts:
        return None
    return alts[(max(1, attempts) - 1) % len(alts)]


def setup_missing_2fa_once(now: float | None = None) -> dict:
    """给"已付费但还没有 2FA"的号排队补开，一次最多一个。

    和 rotate_imported_2fa_once 一样由调度线程每拍在独立线程里触发（见
    start_rotate_2fa_tick）。这里只负责入队，登录 + enroll + 激活在 2FA 队列
    的线程里跑，结果经 future 的回调记回来。
    """
    now = time.time() if now is None else now
    if not _setup_2fa_enabled():
        return _note_setup_2fa({"ok": True, "account_id": None, "reason": "订阅后补开 2FA 未启用"})

    from core import twofa_service

    due = missing_2fa_due(now)
    with _SETUP_2FA_LOCK:
        state = _setup_2fa_state()
        due_keys = {str(int(a.get("id") or 0)) for a in due}
        stale = [k for k in state if k not in due_keys]
        for k in stale:
            state.pop(k, None)       # 已经有密钥/归档了，重试记录留着没用
        if stale:
            _save_setup_2fa_state(state)

    limit = _rotate_2fa_max_attempts()
    picked = None
    for acc in due:
        aid = int(acc.get("id") or 0)
        # 别人的活儿在进行中就让路：「开启2FA」按钮、重启后重排的
        if str(acc.get("totp_setup_status") or "") in {"queued", "running"}:
            continue
        if _account_pay_session_active(aid):
            continue
        rec = state.get(str(aid)) or {}
        n = int(rec.get("n") or 0) if isinstance(rec, dict) else 0
        if n >= limit:
            continue                # 试够了，等人工；status() 的 rotate_2fa.setup_backoff 里看得到
        if n and now - float(rec.get("last") or 0) < _ROTATE_2FA_BACKOFF_SEC * n:
            continue
        picked = (acc, n + 1, rec if isinstance(rec, dict) else {})
        break

    if picked is None:
        return _note_setup_2fa({"ok": True, "account_id": None})

    acc, attempt, rec = picked
    aid = int(acc.get("id") or 0)
    proxy = _setup_2fa_retry_proxy(acc, attempt - 1, str(rec.get("error") or ""))
    if proxy:
        logger.info("[自动订阅] 账号 #%s 上次补开 2FA 被出口拦（403），这次换出口重试：%s",
                    aid, proxy.split("@")[-1])
    else:
        proxy = str(acc.get("proxy_used") or "") or None
    res = twofa_service.enqueue_account_totp_setup(
        account_id=aid,
        email=str(acc.get("email") or ""),
        access_token=str(acc.get("access_token") or "").strip(),
        trigger=_SETUP_2FA_TRIGGER,
        proxy=proxy,
    )
    if res.get("busy"):
        # 刚被别人排上，不算这次失败；下一拍看到 queued/running 自己让路
        return _note_setup_2fa({"ok": True, "account_id": aid, "reason": "已有 2FA 任务在进行"})

    accepted = bool(res.get("accepted"))
    err = "" if accepted else str(res.get("error") or "入队失败")[:200]
    with _SETUP_2FA_LOCK:
        state = _setup_2fa_state()
        state[str(aid)] = {"n": attempt, "last": now, "error": err}   # 先记账，结果回来再改
        _save_setup_2fa_state(state)
    if not accepted:
        logger.warning("[自动订阅] 账号 #%s 订阅后补开 2FA 入队失败（第 %d 次）：%s", aid, attempt, err)
    else:
        future = res.get("future")
        if future is not None:
            future.add_done_callback(lambda done, _aid=aid, _n=attempt: _setup_2fa_done(_aid, _n, done))
        logger.info("[自动订阅] 账号 #%s 已付费且没有 2FA，已排队自动开启（第 %d 次）", aid, attempt)
    return _note_setup_2fa({"ok": accepted, "account_id": aid, "attempt": attempt, "error": err})


def _setup_2fa_done(account_id: int, attempt: int, future) -> None:
    """2FA 队列跑完一次补开：成功清掉重试记录，失败记下原因（在 2FA 队列的线程里跑）。"""
    try:
        if future.cancelled():
            err = "任务被取消"
        else:
            exc = future.exception()
            if exc is not None:
                err = "%s: %s" % (type(exc).__name__, exc)
            else:
                res = future.result() or {}
                err = "" if res.get("ok") else str(res.get("error") or "2FA 设置失败")
        err = err[:200]
        with _SETUP_2FA_LOCK:
            state = _setup_2fa_state()
            rec = state.get(str(account_id)) or {}
            if int(rec.get("n") or 0) != attempt:
                return              # 记录已经被更新的一试覆盖，不碰
            if err:
                state[str(account_id)] = {"n": attempt, "last": time.time(), "error": err}
            else:
                state.pop(str(account_id), None)
            _save_setup_2fa_state(state)
        if err:
            logger.warning("[自动订阅] 账号 #%s 订阅后补开 2FA 失败（第 %d 次）：%s", account_id, attempt, err)
        else:
            logger.info("[自动订阅] 账号 #%s 已付费，自动开启 2FA 完成", account_id)
        _note_setup_2fa({"ok": not err, "account_id": account_id, "attempt": attempt, "error": err})
    except Exception:  # noqa: BLE001 - 回调里抛的异常没人接，只能打进日志
        logger.exception("[自动订阅] 记录补开 2FA 结果失败")


def _note_setup_2fa(res: dict) -> dict:
    global _LAST_SETUP_2FA
    res["at"] = _now_sgt().isoformat(timespec="seconds")
    with _LOCK:
        _LAST_SETUP_2FA = res
    return res


_ROTATE_THREAD: threading.Thread | None = None


def start_rotate_2fa_tick() -> None:
    """调度线程每拍调用：起一个线程做订阅后的 2FA 检查（换绑 + 补开）；上一拍还没结束就不重起。"""
    global _ROTATE_THREAD
    if not _rotate_2fa_enabled() and not _setup_2fa_enabled():
        return
    with _LOCK:
        t = _ROTATE_THREAD
        if t is not None and t.is_alive():
            return
        _ROTATE_THREAD = threading.Thread(target=_rotate_2fa_worker,
                                          name="auto-sub-rotate-2fa", daemon=True)
        _ROTATE_THREAD.start()


def _rotate_2fa_worker() -> None:
    try:
        rotate_imported_2fa_once()
    except Exception:  # noqa: BLE001 - 兜底任务不能拖垮调度线程
        logger.exception("[自动订阅] 订阅后换绑 2FA 检查异常")
    try:
        setup_missing_2fa_once()
    except Exception:  # noqa: BLE001 - 同上，换绑出过异常也要接着查补开
        logger.exception("[自动订阅] 订阅后补开 2FA 检查异常")


def _rotate_2fa_status() -> dict:
    """给 status() 用：待换绑的导入号、待补开 2FA 的付费号、失败退避情况、最近一次结果。"""
    with _LOCK:
        last = dict(_LAST_ROTATE)
        setup_last = dict(_LAST_SETUP_2FA)
    out: dict = {"enabled": _rotate_2fa_enabled(),
                 "delay_min": round(_rotate_2fa_delay_sec() / 60.0, 1),
                 "max_attempts": _rotate_2fa_max_attempts(),
                 "skip_ids": sorted(_rotate_2fa_skip_ids()),
                 "running": _ROTATE_THREAD is not None and _ROTATE_THREAD.is_alive(),
                 "pending": [], "backoff": {}, "last": last,
                 "setup_enabled": _setup_2fa_enabled(),
                 "setup_pending": [], "setup_backoff": {}, "setup_last": setup_last}
    try:
        out["backoff"] = {k: int(v.get("n") or 0) for k, v in _rotate_2fa_state().items()
                          if isinstance(v, dict)}
        out["pending"] = [int(a.get("id") or 0) for a in rotate_2fa_due()]
    except Exception:  # noqa: BLE001 - 状态展示失败不挡住整个 status
        logger.debug("[自动订阅] 读取订阅后换绑 2FA 状态失败", exc_info=True)
    try:
        out["setup_backoff"] = {k: int(v.get("n") or 0) for k, v in _setup_2fa_state().items()
                                if isinstance(v, dict)}
        out["setup_pending"] = [int(a.get("id") or 0) for a in missing_2fa_due()]
    except Exception:  # noqa: BLE001
        logger.debug("[自动订阅] 读取订阅后补开 2FA 状态失败", exc_info=True)
    return out


def _low_balance_threshold() -> float:
    """卡内充足余额门槛（USD）；<= 0 表示关闭低余额优先选卡策略。"""
    try:
        val = float(_cfg("AUTO_SUBSCRIBE_LOW_BALANCE_USD", 18.0) or 0.0)
    except (TypeError, ValueError):
        return 18.0
    return max(0.0, val)


def _account_low_balance_threshold(cfg=None) -> float:
    """触发低余额选卡策略的 VCC 账户余额门槛（USD）。

    不能低于单次自动充值额（VCC_RECHARGE_AMOUNT，默认 20 USD）：
    2026-11-28 00:00 事故——账户余额 18.94 USD 落在 [18, 20) 死区，
    >= 18.0 没触发优先选充足卡，选中低余额卡后 ensure_funds 要充 20 USD
    却因 18.94 < 20.00 连败 3 轮 9 个号。
    卡片自身仍按 _low_balance_threshold()（18 USD）判断是否充足（够付即无需充值）。
    """
    base = _low_balance_threshold()
    if base <= 0:
        return 0.0
    if cfg is None:
        try:
            cfg = _vcc_cfg()
        except Exception:  # noqa: BLE001
            cfg = None
    top_up = 0.0
    if cfg is not None and bool(getattr(cfg, "VCC_AUTO_RECHARGE", True)):
        try:
            top_up = float(getattr(cfg, "VCC_RECHARGE_AMOUNT", 20.0) or 0.0)
        except (TypeError, ValueError):
            top_up = 0.0
    return max(base, top_up)


def _card_balance(card: dict) -> float:
    """从 VCC 卡记录读取可用余额（USD），字段口径与 VccClient._available 一致。"""
    if not isinstance(card, dict):
        return 0.0
    for name in ("availableBalance", "availableAmount", "balance"):
        value = card.get(name)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _query_account_balance(client) -> float | None:
    """查询 VCC 账户可用余额（USD）。查询失败或返回值非法时返回 None。"""
    from decimal import Decimal

    fn = getattr(client, "account_balance", None)
    if not callable(fn):
        return None
    try:
        val = fn()
    except Exception as exc:  # noqa: BLE001 - 查余额失败不阻断订阅，回退默认选卡
        logger.warning("[自动订阅] 查询 VCC 账户余额失败，按默认策略选卡：%s", exc)
        return None
    # 过滤掉未配置的 MagicMock 等非标量对象（float(MagicMock()) 为 1.0，会误触发低余额模式）
    if isinstance(val, bool) or not isinstance(val, (int, float, str, Decimal)):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _pick_card(cards: list[dict], *, min_balance: float = 0.0) -> dict:
    """按 VCC 账户余额状态从候选（已滤黑名单/冻结卡）里选一张。

    min_balance <= 0（账户余额充足，能给空卡充值）：
      纯随机抽一张。2026-11-28 前是"使用次数最少一档里随机"的均衡策略，
      但分档本身就是规律（最常用的卡反而最不常出单），改为无差别随机，
      选卡轨迹更难预测；用量统计照常记录，仅供卡池页展示。

    min_balance > 0（账户余额低于阈值、无法给空卡充值）：
      优先把候选收缩到卡内余额 >= min_balance 的充足卡里，再从使用次数
      最少的一档里随机选一张；若已无余额充足的卡，退回全量候选按同一
      规则选（保持"优先"而非硬拦），避免选中低余额卡后在 ensure_funds
      才因账户充不起钱而失败。
    """
    import random

    if min_balance <= 0:
        pick = random.choice(cards)
        logger.info("[自动订阅] 余额充足随机选卡：候选 %d 张，选中 %s",
                    len(cards), pick.get("cardNoMask"))
        return pick

    pool_src = cards
    prefer_applied = False
    sufficient = [c for c in cards if _card_balance(c) >= min_balance]
    if sufficient:
        pool_src = sufficient
        prefer_applied = True

    usage = card_usage()

    def times(c) -> int:
        mask = str(c.get("cardNoMask") or "")
        tail = "".join(ch for ch in mask if ch.isdigit())[-4:]
        return usage.get(tail, 0)

    fewest = min(times(c) for c in pool_src)
    pool = [c for c in pool_src if times(c) == fewest]
    pick = random.choice(pool)
    if prefer_applied:
        logger.info("[自动订阅] 低余额优先选卡（>= %.2f USD，充足卡 %d/%d 张）："
                    "最少用过 %d 次的有 %d 张，选中 %s（余额 %.2f USD）",
                    min_balance, len(pool_src), len(cards),
                    fewest, len(pool), pick.get("cardNoMask"), _card_balance(pick))
    else:
        logger.info("[自动订阅] 无余额充足（>= %.2f USD）的卡，退回全量候选："
                    "最少用过 %d 次的有 %d 张，选中 %s",
                    min_balance, fewest, len(pool), pick.get("cardNoMask"))
    return pick


def pick_vcc_card_for_payment(client) -> dict:
    """未显式指定卡片时选一张可用 VCC 卡（复用自动订阅的选卡策略：
    账户余额充足时纯随机，低余额时优先卡内充足的卡）。"""
    blacklist = _card_blacklist()
    usable = []
    for c in client.list_cards(page_size=100) or []:
        status = c.get("cardStatus")
        is_active = (status.strip().upper() == "ACTIVE" if isinstance(status, str)
                     else str(status or "") == "1")
        if not is_active:
            continue
        mask = str(c.get("cardNoMask") or "")
        tail = "".join(ch for ch in mask if ch.isdigit())[-4:]
        if tail and tail in blacklist:
            continue
        usable.append(c)
    if not usable:
        return client.pick_card(min_balance=0.0)
    threshold = _low_balance_threshold()
    acct_threshold = _account_low_balance_threshold()
    acct_bal = _query_account_balance(client) if acct_threshold > 0 else None
    prefer_min = threshold if (acct_bal is not None and acct_bal < acct_threshold) else 0.0
    return _pick_card(usable, min_balance=prefer_min)


def _addr_is_payable(client, card: dict) -> bool:
    """这张卡的账单地址能不能用来支付。

    城市和州对不上的地址（如 "Philadelphia, DE"）会被 Stripe 按真实辖区
    收税，920 的八折单变成 993.60，必然撞上金额闸门。在选卡阶段就筛掉，
    比跑到付款页才被拦下省事得多——那一轮要几分钟，还白占一个长链。
    """
    from core.card_address import CardAddressError, fetch_card_address
    mask = str(card.get("cardNoMask") or "")
    try:
        sec = client.card_secrets(str(card.get("cardId") or ""))
        addr = fetch_card_address(sec.get("number") or "")
    except CardAddressError as exc:
        logger.warning("[自动订阅] 卡 %s 取地址失败，跳过：%s", mask, exc)
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("[自动订阅] 卡 %s 取地址异常，跳过：%s: %s",
                       mask, type(exc).__name__, exc)
        return False
    if addr.get("state_mismatch"):
        logger.warning("[自动订阅] 卡 %s 地址城市/州不匹配（%s, %s），"
                       "会被多收税，跳过", mask, addr["city"], addr["state"])
        return False
    return True


# ---- Stripe 连通性前置检查 ----
#
# 结账页靠 https://js.stripe.com/basil/stripe.js 挂载支付表单。2026-12-06 实测
# 部分埃及出口对 chatgpt.com 完全正常，但对 *.stripe.com 的 TLS 握手被线路
# 破坏（curl 报 wrong version number，页面报 ERR_SSL_PROTOCOL_ERROR），结账页
# 只显示 "Unable to load payment form"。新旧接口的池子里都有这类出口，只验
# 国家会选中它：同一出口重填 3 次全失败，再连带后面两个候选一起白占整点
#（当天 22:00 槽 #176/#199 就这么丢的）。支付前必须确认出口取得到 Stripe 脚本。
STRIPE_PROBE_URL = "https://js.stripe.com/basil/stripe.js"
_STRIPE_PROBE_TIMEOUT = 10.0


def _verify_stripe() -> bool:
    return bool(_cfg("AUTO_SUBSCRIBE_VERIFY_STRIPE", True))


def _stripe_reachable(proxy: str) -> tuple[bool, str]:
    """出口能不能建起到 js.stripe.com 的 TLS 并拿到脚本：返回 (可用, 说明)。

    只读探测，不登录不碰卡。用 HEAD：判的是握手和域名通不通，不必在慢出口
    上拉 1 MB 的脚本本体（埃及出口上要 5～8 秒）。别用 Range 取头几 KB：
    响应是 brotli 压缩的，截半段解不出来，content 恒为空。
    """
    from curl_cffi.requests import Session

    t0 = time.monotonic()
    try:
        with Session(impersonate="chrome",
                     proxies={"http": proxy, "https": proxy}) as session:
            resp = session.head(STRIPE_PROBE_URL, timeout=_STRIPE_PROBE_TIMEOUT)
        ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            return True, "%dms" % ms
        return False, "HTTP %s" % resp.status_code
    except Exception as exc:  # noqa: BLE001 - 探测失败按不可用处理
        return False, "%s: %s" % (type(exc).__name__, str(exc)[:80])


def _verified_proxies_in_country(candidates, want_cc: str) -> list[str]:
    """留下真正落在 want_cc 的出口，全部返回（首选在前）。

    落区之后还要取得到 Stripe 脚本（AUTO_SUBSCRIBE_VERIFY_STRIPE），取不到的
    出口结账页挂不出支付表单，等于不能用。

    1024proxy 按地区取，但偶尔会给到别的国家；出口国家和结算货币
    不一致会被 Stripe 直接拒，所以必须逐个实测真实出口再用。
    （与 webui.app._first_proxy_in_country 同款探测，但一个不扔：
    2026-11-19 16:00 登录被风控 403 全灭，才发现原来只留第一个、
    没有备胎可换。）
    """
    import uuid as _uuid

    from config.proxy import normalize_proxy_url
    from core import session as _session_mod
    from core.session import BrowserSession

    want = str(want_cc or "").strip().upper()
    out: list[str] = []
    for raw in candidates or []:
        url = normalize_proxy_url(str(raw or "").strip())
        if not url:
            continue
        env = None
        try:
            # 必须绕过内存地理缓存做实时探活：1024proxy 动态端口会在租约内
            # 断气或漂移到别的国家（2026-11-24 18:00 事故：21048 已超时、
            # 21050/21052 漂移成 PE/BR，却全部 3ms 命中 2 小时前的 EG 缓存）。
            if hasattr(_session_mod, "invalidate_geo_cache"):
                _session_mod.invalidate_geo_cache(url)
            env = BrowserSession(proxy=url, detect_exit_geo=True,
                                 fingerprint_seed=f"pay:{_uuid.uuid4()}")
            geo = env.exit_geo or {}
            got = str(geo.get("country") or "").strip().upper()
            if got and (not want or got == want):
                ok, why = (True, "") if not _verify_stripe() else _stripe_reachable(url)
                if ok:
                    out.append(url)
                else:
                    logger.warning("[自动订阅] 1024proxy 出口 %s 在 %s，但取不到 Stripe 脚本（%s），跳过",
                                   geo.get("ip") or raw, got, why)
            else:
                logger.warning("[自动订阅] 1024proxy 出口 %s 在 %s，要的是 %s，跳过",
                               geo.get("ip") or raw, got or "?", want)
        except Exception as exc:  # noqa: BLE001 - 验不了的跳过
            logger.debug("[自动订阅] 验 1024proxy 出口失败 %s: %s", raw, exc)
        finally:
            if env is not None:
                try:
                    env.close()
                except Exception:  # noqa: BLE001
                    pass
    return out


def start_subscription(account_id: int, *, exclude_card_tail: str = "",
                       avoid_card_tails=()) -> dict:
    """给一个账号走完整订阅流程。

    exclude_card_tail：选卡时排除的卡号后四位。静默拒付重订时传入上轮
    失败的卡尾，避免同一张坏卡连坑两轮。
    avoid_card_tails：这个小时里刚提交失败的卡尾，选卡时先避开。
    和上面那个不同，这是软避让——避开之后一张卡都不剩才退回去照常选。

    步骤和人在界面上点「订阅Team」一致：
      0. 先从池里领优惠码（前置闸门：没码直接失败，不烧任何流程）
      1. 随机选一张余额够付的 VCC 卡
      2. 卡内余额不足时自动充值
      3. 按结算国家取 1024proxy 出口（出口国家必须和结算货币同区）
      4. 生成单席位 Team 长链（用第 0 步领到的码）
      5. 起支付会话；账单地址在会话内按卡号实时查

    返回 {ok, session_id, card, error}。
    """
    import random

    from core import db
    from core.team_checkout_service import (claim_next_promo_code,
                                            release_promo_code)
    from core.vcc_client import build_client_from_config
    from core.vcc_funds import InsufficientFunds, ensure_funds, required_usd

    cfg = _vcc_cfg()
    acc = db.get_account(int(account_id))
    if not acc:
        return {"ok": False, "error": "账号不存在"}
    token = str(acc.get("access_token") or "").strip()
    if not token:
        return {"ok": False, "error": "账号没有 access_token"}

    # ---- 优惠码前置闸门：先领码，再动手 ----
    #
    # 2026-11-20 补跑事故：池里最后一个码被上一个失败的候选领走后卡在
    # using，后面的候选领不到码，却照旧走完选卡、充值、验出口、提链、
    # 起浏览器、登录、填卡的全流程，最后才被金额闸门拦下——上限 920 按
    # 八折价算（EGP 1150×0.8），无码就是原价 1150，必然拦。整轮 3 个
    # 候选约 6 分钟全部白烧。现在没码就在最开始失败，一个字节的代理
    # 流量都不花。
    promo_row = claim_next_promo_code(int(account_id), str(acc.get("email") or ""))
    if not promo_row:
        return {"ok": False,
                "error": "优惠码池没有可用码（前置闸门）：金额上限按八折价计，"
                         "无码必撞闸门，不再空跑流程"}

    def _release_promo(reason: str) -> None:
        # 只退得回还挂在 using 的码：若支付实际提交成功过，_record_promo
        # 已把它升成 used，这里自然是 no-op，不会把真消耗的码二次分派。
        release_promo_code(str(promo_row.get("code") or ""),
                           "账号 #%s：%s" % (account_id, reason))

    # ---- 出口前置验活：先确认有落在结算国家的活出口，再碰卡和充值 ----
    #
    # 2026-11-24 18:00 事故：出口已断气，旧顺序先选卡+自动充 $20 再提链，
    # 4 轮重试把 6 张卡白充了 $120 才发现出口不通。现在先实测出口，没活口
    # 直接退码退出；充值放到长链成功、马上起支付会话之前。
    country = str(_cfg("AUTO_SUBSCRIBE_COUNTRY", "US") or "US").upper()
    from core.team_checkout_service import COUNTRY_CURRENCY
    currency = COUNTRY_CURRENCY.get(country, "")
    if not currency:
        _release_promo("国家 %s 没有内置货币映射" % country)
        return {"ok": False, "error": "国家 %s 没有内置货币映射" % country}

    # 验过落在结算国家的出口全留下：提链/登录失败时换下一个出口重试，
    # 只留一个等于没有备胎（2026-11-19 16:00 的 403 全灭就是这么来的）。
    def _refetch_pay_proxies() -> list[str]:
        from core.team_checkout_service import fetch_1024proxy_ips
        return _verified_proxies_in_country(
            fetch_1024proxy_ips(
                country, 6, minutes=int(getattr(cfg, "VCC_1024PROXY_MINUTES", 60))),
            country)

    pay_proxies: list[str] = []
    try:
        from core.team_checkout_service import fetch_1024proxy_ips
        ips = fetch_1024proxy_ips(
            country, 6, minutes=int(getattr(cfg, "VCC_1024PROXY_MINUTES", 60)))
        pay_proxies = _verified_proxies_in_country(ips, country)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[自动订阅] 取 %s 出口失败：%s", country, exc)
    if not pay_proxies:
        _release_promo("拿不到 %s 出口" % country)
        return {"ok": False,
                "error": "拿不到 %s 出口，无法保证结算国家一致" % country}
    pay_proxy = pay_proxies[0]

    # ---- 选卡（只读）：黑名单之外抽一张，不在此处划钱充值 ----
    #
    # 账户余额充足（>= 低余额阈值）时：从非黑名单卡里纯随机抽一张
    # （2026-11-28 改版，不再按使用次数均衡）；卡内不够会从 VCC 账户划钱。
    # 账户余额低于阈值（默认 18 USD）时：账户已不够给空卡充值，优先从卡内余额
    # 充足（>= 阈值）的卡里按使用次数最少挑，避免选中低余额卡后在 ensure_funds
    # 才因账户充不起钱而失败。
    client = build_client_from_config()
    need = required_usd(cfg)
    blacklist = _card_blacklist()
    avoid = {str(t)[-4:] for t in (avoid_card_tails or ()) if str(t)}
    usable = []
    skipped_black = []
    skipped_hot = []
    for c in client.list_cards(page_size=100) or []:
        if str(c.get("cardStatus") or "").upper() != "ACTIVE":
            continue
        mask = str(c.get("cardNoMask") or "")
        tail = "".join(ch for ch in mask if ch.isdigit())[-4:]
        if tail and tail in blacklist:
            skipped_black.append(tail)
            continue
        if exclude_card_tail and tail == exclude_card_tail:
            logger.info("[自动订阅] 卡尾 %s 上轮静默拒付，本轮重订排除", tail)
            continue
        if tail in avoid:
            skipped_hot.append(c)
            continue
        usable.append(c)
    if skipped_black:
        logger.info("[自动订阅] 黑名单跳过 %d 张卡：%s",
                    len(skipped_black), ",".join(sorted(set(skipped_black))))
    if skipped_hot:
        hot_tails = ",".join(sorted({_card_tail(c.get("cardNoMask")) for c in skipped_hot}))
        if usable:
            logger.info("[自动订阅] 本小时刚提交失败的卡先避开：%s", hot_tails)
        else:
            # 避开之后一张不剩：总比没卡强，退回去照常选
            logger.warning("[自动订阅] 除本小时刚提交失败的卡（%s）外没有别的可用卡，退回照常选",
                           hot_tails)
            usable = skipped_hot
            skipped_hot = []
    if not usable:
        _release_promo("没有可用的 VCC 卡")
        return {"ok": False,
                "error": "没有可用的 VCC 卡（黑名单跳过 %d 张）" % len(skipped_black)}

    low_bal_threshold = _low_balance_threshold()
    acct_threshold = _account_low_balance_threshold(cfg)
    acct_bal = _query_account_balance(client) if acct_threshold > 0 else None
    prefer_min_balance = 0.0
    if acct_bal is not None and acct_bal < acct_threshold:
        prefer_min_balance = low_bal_threshold
        rich_cnt = sum(1 for c in usable if _card_balance(c) >= prefer_min_balance)
        logger.info("[自动订阅] VCC 账户余额 %.2f USD < %.2f USD（低余额/充值门槛），"
                    "优先从余额充足（>= %.2f USD）的卡里选使用次数少的（充足卡 %d/%d 张）",
                    acct_bal, acct_threshold, prefer_min_balance,
                    rich_cnt, len(usable))

    pick = _pick_card(usable, min_balance=prefer_min_balance)
    card_id = str(pick.get("cardId") or "")
    card_mask = str(pick.get("cardNoMask") or "")

    # 地址不可用就换一张：按使用次数依次往下试，别卡在同一张坏卡上
    if not _addr_is_payable(client, pick):
        rest = [c for c in usable if c is not pick]
        for _ in range(len(rest)):
            pick = _pick_card(rest, min_balance=prefer_min_balance)
            if _addr_is_payable(client, pick):
                break
            rest = [c for c in rest if c is not pick]
        else:
            _release_promo("所有卡的账单地址都不可用")
            return {"ok": False,
                    "error": "所有卡的账单地址都不可用（城市/州不匹配或取不到）"}
        card_id = str(pick.get("cardId") or "")
        card_mask = str(pick.get("cardNoMask") or "")

    logger.info("[自动订阅] 选中卡 %s（余额 %s，候选 %d 张，需 %.2f USD）",
                card_mask, pick.get("balance"), len(usable), need)

    # ---- 生成长链（单席位）：传入全部活出口兜底切换 ----
    from core.team_checkout_service import generate_team_checkout_link
    res = generate_team_checkout_link(
        token=token,
        proxy_address=pay_proxy,
        proxy_candidates=pay_proxies,
        workspace=str(_cfg("AUTO_SUBSCRIBE_WORKSPACE", "MyTeam")),
        seats=2,                 # 服务端支持时会自动降到 1 席
        country=country,
        currency=currency,
        promo_assigned=promo_row,  # 用前置闸门领好的码，别让它再领一个
        use_1024proxy=False,     # 已显式给出口，别再让它自己取
        account_id=int(account_id),
        account_email=acc.get("email"),
        account_proxy=str(acc.get("proxy_used") or ""),
        # 提链阶段不要顺手付掉：单席位结账页必须有登录态才打得开，
        # 而提链内置的支付是裸 pay_checkout、不带 cookie，打开只会落到
        # /auth/login 并把这张链白烧掉。支付统一交给下面的 pay-session，
        # 它会先真登录、注入 session-token 再填表。
        auto_pay=False,
    )
    if not res.get("ok"):
        # 提链失败时 generate 内部已把 assigned 码退回 unused/expired；
        # 这里再兜一次底（码不在 using 时是 no-op）。
        _release_promo("生成长链失败：%s" % res.get("error"))
        return {"ok": False, "error": "生成长链失败：%s" % res.get("error")}

    url = str(res.get("url") or "")
    seats = res.get("seats")
    if seats and int(seats) > 1:
        _release_promo("该账号本次只拿到 %s 席，已放弃" % seats)
        return {"ok": False,
                "error": "该账号本次只拿到 %s 席，不符合单席位条件，已放弃" % seats}
    # 把刚提链跑通的活出口晋升到首位，支付会话优先复用它，其余继续当备胎
    used_checkout_proxy = str(res.get("proxy_used") or "").strip()
    if used_checkout_proxy and used_checkout_proxy in pay_proxies and used_checkout_proxy != pay_proxies[0]:
        pay_proxies = [used_checkout_proxy] + [p for p in pay_proxies if p != used_checkout_proxy]
        pay_proxy = pay_proxies[0]
        logger.info("[自动订阅] 提链切到活出口 %s，支付会话将优先复用它", pay_proxy)
    db.update_account_team_checkout(int(account_id), {"url": url})
    logger.info("[自动订阅] 长链已生成（%s 席，%s/%s）：账号 #%s",
                seats or "?", country, currency, account_id)

    # ---- 余额兜底：确认长链已就绪、马上起支付会话才划钱充值 ----
    try:
        check = ensure_funds(client, card_id, cfg)
        if check.recharged:
            logger.warning("[自动订阅] 已自动充值 %.2f USD 到卡 %s",
                           check.recharged, card_mask)
    except InsufficientFunds as exc:
        _release_promo("余额不足：%s" % exc)
        return {"ok": False, "error": "余额不足：%s" % exc}

    # ---- 起支付会话；账单地址在会话内按卡号查 ----
    #
    # 金额闸门按结算货币计（EG 区就是 EGP）。备款额 VCC_FUNDING_USD=18
    # 是另一个口径——那是给卡充钱用的 USD，920 EGP ≈ 17.17 USD，两者对得上。
    run_cfg = _with_card(cfg, card_id)
    cap = float(_cfg("AUTO_SUBSCRIBE_MAX_AMOUNT", 0.0) or 0.0)
    if cap > 0:
        run_cfg.VCC_MAX_CHARGE = cap
        run_cfg.VCC_EXPECTED_CURRENCY = currency
        logger.info("[自动订阅] 金额闸门：最多 %s %.2f", currency, cap)
        # 闸门把住了金额和币种，就不必再等人点确认——自动流程没人盯着，
        # 停在"等待确认"只会让会话超时回收，整单白跑。
        # 闸门没过时 _wait_and_submit 仍然会停下等人，不会盲目提交。
        run_cfg.VCC_AUTO_CONFIRM = True
    else:
        # 没设上限就不敢自动付：那等于没有任何金额校验
        run_cfg.VCC_AUTO_CONFIRM = False
        logger.warning("[自动订阅] 未设金额上限，将停在等待确认")

    from core.vcc_pay_session import (ST_AWAITING_CONFIRM, ST_AWAITING_HUMAN,
                                      ST_AWAITING_OTP, ST_CANCELLED, ST_DONE,
                                      ST_FAILED, send_command, start_session)
    sess = start_session(
        account_id=int(account_id),
        email=str(acc.get("email") or ""),
        checkout_url=url,
        proxy=pay_proxy,
        cfg=run_cfg,
        promo_code=str(res.get("promo_used") or ""),
        extra_proxies=pay_proxies[1:],
        refetch_proxies=_refetch_pay_proxies,
    )
    # 会话真起来了才记一次使用：前面任何一步失败都不该占用配额，
    # 否则失败几次就会把一张好卡挤到"用得最多"那一档去。
    note_card_used(card_mask)

    # ---- 同步等结果：失败要让调度器看到，而不是"已发起"就完 ----
    #
    # 2026-11-19 16:00 的教训：支付会话在 worker 线程里异步炸掉（登录
    # 403 全灭），调度器只拿到"已发起"就把整点标成已处理，失败完全静默。
    # 终态必然可达——各等待环节都有超时（会话级 900s），这里 30 分钟兜底。
    terminal = (ST_DONE, ST_FAILED, ST_CANCELLED)
    deadline = time.time() + float(_cfg("AUTO_SUBSCRIBE_PAY_WAIT_SEC", 1800.0)
                                   or 1800.0)
    while time.time() < deadline and sess.state not in terminal:
        # 闸门拦截的会话永远停在 awaiting_confirm：worker 不提交也不终态，
        # 傻等只会把整轮卡死 30 分钟（11-20 #165、11-23 #91 两次实证）。
        # 闸门没过 = 绝不会扣款，按环境类失败立即放行换下一个候选；
        # 码没被消耗，留给 reclaim_stale_promo_codes 退回。
        if getattr(sess, "gate_error", ""):
            break
        time.sleep(5.0)
    if getattr(sess, "gate_error", "") and sess.state not in terminal:
        return {"ok": False, "session_id": getattr(sess, "sid", ""),
                "card": card_mask, "seats": seats,
                "error": "金额闸门拦截（%s），未提交" % sess.gate_error}
    if sess.state not in terminal:
        # 停在等待人工状态（awaiting_confirm / awaiting_human / awaiting_otp）
        # 说明卡在人工步骤未完成，绝不能按"已发起"吞掉整点（2026-11-27 20:00 事故）：
        # 主动取消会话、退回优惠码，按失败返回让后续重试。
        if sess.state in (ST_AWAITING_CONFIRM, ST_AWAITING_HUMAN, ST_AWAITING_OTP):
            try:
                send_command(getattr(sess, "sid", ""), "cancel")
            except Exception:  # noqa: BLE001
                pass
            _release_promo("等待支付会话超时（仍停在 %s），已取消" % sess.state)
            return {"ok": False, "session_id": getattr(sess, "sid", ""),
                    "card": card_mask, "seats": seats,
                    "error": "支付会话等待超时（停在 %s），已取消" % sess.state}
        # 真正处于 submitting 等未知态时，保守按"已发起、结果未知"占用整点防重扣
        cap_note = "，上限 %s %.2f" % (currency, cap) if cap > 0 else ""
        return {"ok": True, "session_id": getattr(sess, "sid", ""),
                "card": card_mask, "seats": seats,
                "message": "支付会话仍在进行（%s），结果未知——已发起支付会话"
                           "（卡 %s%s）" % (sess.state, card_mask, cap_note)}
    if sess.state == ST_DONE:
        return {"ok": True, "session_id": getattr(sess, "sid", ""),
                "card": card_mask, "seats": seats,
                "message": "支付完成（卡 %s）：%s" % (card_mask, sess.message)}
    reason = "已取消，未提交" if sess.state == ST_CANCELLED else sess.message
    # 支付没提交成功 = 码没被 OpenAI 消耗，退回池子。
    # 2026-11-20 事故：失败候选的码一直挂在 using，把整个池子堵死，
    # 后面的候选领不到码、按原价跑完全程才被闸门拦下。若支付其实提交
    # 成功过（_record_promo 已升 used），这里是 no-op，不会误退。
    _release_promo("支付会话终态 %s：%s" % (sess.state, reason))
    # 风控拦截是卡级的（被拦过的卡此后再没通过过）：把这张卡隔离起来，
    # 同一轮里换号重试时选卡就不再用它。
    record_card_block(card_mask, reason)
    # card_failed：这张卡在提交阶段走到了失败（点了付款之后才倒下）。调度器据此
    # 把它记进"本小时避让名单"，换下一个候选时不再用（见 _note_hot_card）。
    # 填卡之前就失败的（等不到 Stripe 表单之类）和卡无关，不记。
    return {"ok": False, "session_id": getattr(sess, "sid", ""),
            "card": card_mask, "seats": seats, "card_failed": _is_submit_failure(reason),
            "error": "支付会话失败（卡 %s）：%s" % (card_mask, reason)}


def _with_card(cfg, card_id: str):
    """复制一份配置并钉住本次要用的卡。

    不能直接改全局 cfg：那会影响其他正在跑的流程。
    """
    import copy
    import types

    clone = types.SimpleNamespace()
    for key in dir(cfg):
        if key.isupper():
            try:
                setattr(clone, key, copy.copy(getattr(cfg, key)))
            except Exception:  # noqa: BLE001
                setattr(clone, key, getattr(cfg, key))
    clone.VCC_CARD_ID = card_id
    return clone


def _vcc_cfg():
    from config import vcc
    return vcc


def status() -> dict:
    nxt = next_run_at()
    with _LOCK:
        last = dict(_LAST)
    try:
        n = len(find_candidates())
    except Exception:  # noqa: BLE001
        n = -1
    pending = _pending_retry()
    return {
        "enabled": is_enabled(),
        "hours": _hours(),
        "timezone": "Asia/Singapore (UTC+8)",
        "next_run_at": nxt.isoformat(timespec="seconds") if nxt else None,
        "candidates": n,
        "card_usage": card_usage(),
        "card_blacklist": sorted(_card_blacklist()),
        "card_blacklist_auto": sorted(auto_blacklist()),
        "card_declines": _meta_json(_CARD_DECLINES_KEY, {}),
        "card_blocked": sorted(blocked_cards()),
        "card_block_days": _card_block_days(),
        "risk_blocks": _risk_blocks(_slot_id(_now_sgt())),
        "risk_block_limit": _risk_block_limit(),
        "verify_stripe": _verify_stripe(),
        "offer_rejected_accounts": offer_rejections(),
        "retry": ({"account_id": pending[0], "card_tail": pending[1],
                   "attempts": pending[2]} if pending else None),
        "rotate_2fa": _rotate_2fa_status(),
        "low_balance_threshold_usd": _low_balance_threshold(),
        # 最近一次资金闸门的结果（随每轮检查刷新，不额外查 VCC）和本小时的避让名单
        "funds_gate": dict(_FUNDS_LAST),
        "hot_cards": sorted(_hot_cards(_slot_id(_now_sgt()))),
        "running": _THREAD is not None and _THREAD.is_alive(),
        "last_action": last,
    }


def _loop() -> None:
    logger.info("[自动订阅] 调度线程已启动，计划时刻（新加坡）：%s", _hours())
    while True:
        # 每分钟醒一次就够：整点判断精确到小时
        _WAKE.wait(timeout=float(_cfg("AUTO_SUBSCRIBE_POLL_INTERVAL", 60.0)))
        _WAKE.clear()
        try:
            res = run_once()
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "acted": False,
                   "reason": "%s: %s" % (type(exc).__name__, exc)}
            logger.exception("[自动订阅] 调度循环异常")
        res["checked_at"] = _now_sgt().isoformat(timespec="seconds")
        with _LOCK:
            global _LAST
            _LAST = res
        # 订阅后的 2FA 换绑/补开另起线程、排在整点判断之后：不推迟订阅，上一拍还没干完就不重起
        try:
            start_rotate_2fa_tick()
        except Exception:  # noqa: BLE001 - 兜底任务不能拖垮调度线程
            logger.exception("[自动订阅] 订阅后换绑 2FA 检查异常")


def start() -> None:
    """启动调度线程；重复调用无副作用。"""
    global _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        _THREAD = threading.Thread(target=_loop, name="auto-subscribe",
                                   daemon=True)
        _THREAD.start()
