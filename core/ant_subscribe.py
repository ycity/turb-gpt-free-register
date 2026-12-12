# -*- coding: utf-8 -*-
"""AntBrowser(节点) 自动订阅。

2026-11-20 手动链路（#153）的固化版；2026-12-02 按节点直连埃及出口的手动复跑
（#148，单步 CDP 逐段验证）重写。流程与坑位见
docs/antbrowser-manual-subscribe-playbook.md，这里只写结论。

三个子命令（编排见宿主机 scripts/ant_auto_subscribe.sh）：
  prep   <id>   领码 + 租 EG 出口(120min) + 选卡 → state.json
  drive  <id>   读 state：起实例(浏览器直连 EG 出口) → 协议登录注入 → 验 session →
                现提单席位链秒开 → 填卡/地址 → 税后金额闸门(≤920 EGP) → 提交 →
                success-team 落定 → 记账 + 套餐确认
  release <id>  兜底退码

退出码：0 成功 / 1 失败（码已退回） / 2 前置条件不满足 / 3 提交后结果未知
（不退码不记账，人工核对卡扣款）/ 4 页面报成功但套餐没生效（登记已回滚、码已
退回，扣没扣钱以卡交易流水为准）/ 5 确认支付时优惠码被拒（未扣款，码退回池；
疑似账号不符合优惠条件，账号留给人工判断）。

浏览器出口：节点 IP 已进 1024proxy 白名单（2026-12-02），实例直接用埃及出口，
不再需要 SSH -R 借道。ANT_SUBSCRIBE_BORROW=1 可回到借道（宿主机先起
127.0.0.1:17004 的转发）。

节点上的两件怪事（坑25/26）决定了这里的写法：
  - 渲染子进程反复 Page crashed：主页面不死，但会打断一切 Playwright 侧的等待。
    所以等待都在本进程 sleep，原子操作遇到崩溃就重试，填卡分块输入、每块回读。
  - CDP 连接空闲约 3 分钟会自己断：空转时发心跳；提交之后、结果未知之前，
    无论怎么退出都不许停实例（页面可能还在处理，掐了这笔钱就说不清）。
"""
import json
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, "/app")

COUNTRY = "EG"
CURRENCY = "EGP"
BORROW_PROXY = "http://127.0.0.1:17004"   # 借道模式：宿主机 SSH -R 转发到节点的端口
# 坑25：节点渲染子进程反复崩溃。关掉 GPU 后首页的崩溃归零（结账页仍有，靠
# 分块续传扛），所以默认带上。
EXTRA_LAUNCH_ARGS = ["--disable-gpu"]
LOGIN_TIMEOUT = 300.0
SUBMIT_TIMEOUT = 240.0
# 开链到支付表单挂好的总时限。#236 实测：domcontentloaded 后 12s 才出套餐内容、
# 23s 才挂 Stripe iframe、30s 才有卡号框；地址区块比卡号框还晚。
FORM_WAIT_SEC = 150.0
NODE_FREE_WAIT_SEC = 180.0   # 开实例前等节点上的注册/2FA 任务让位的最长时间
SLOT_GUARD_MIN = 12          # 离自动订阅整点槽不足这么多分钟就不启动（一跑 5–10 分钟）
# 表单出来到点订阅的最短时长（随机取）。2026-12-02 #240：脚本 30–45 秒填完就提交，
# 两张有余额的卡都被判 "Payment was not approved"；13 分钟后同一账号走 Cloak 慢节奏
# 一次就过。手动慢跑（#153/#148）也都成功。
HUMAN_SUBMIT_SEC = (100.0, 160.0)
# 点击被吞（没发起支付请求、按钮回到空闲）时的重点：最多再点几次 / 间隔 / 距表单挂好的上限
SWALLOWED_CLICK_RETRIES = 3
SWALLOWED_CLICK_RETRY_GAP_SEC = 120
SWALLOWED_CLICK_MAX_AGE = 600.0
EXIT_HISTORY = "ant-auto-exits.json"   # 最近几次浏览器用的入口（日志根目录下），轮换用
STATE_MAX_AGE_SEC = 90 * 60
HEARTBEAT_SEC = 5.0
LOCK_FILE = "/tmp/ant-subscribe.lock"      # 节点统一 CDP 入口一次只服务一个实例
DECLINE_WORDS = ("not approved", "declined", "insufficient funds",
                 "expired card", "incorrect_cvc", "processing error",
                 "无法处理", "被拒绝", "未获批准")
# 确认支付时 OpenAI 拒收优惠码的弹窗（2026-12-02 #236）："This offer can’t be applied.
# You can still subscribe without the offer."——不跳成功页、不扣款、按钮回到可点，
# 不处理的话 _settle 会干等到超时报"结果未知"。弹窗里的撇号是弯的。
OFFER_REJECT_MARKERS = ("be applied", "offer is no longer valid",
                        "offer has expired", "offer is expired",
                        "优惠无法", "无法使用优惠")


def log(step: str, msg: str) -> None:
    print(f"[ant-sub][{step}] {msg}", flush=True)


def state_dir(account_id: int) -> Path:
    import os
    d = Path(os.environ.get("ANT_SUBSCRIBE_LOG_ROOT") or "/app/logs") \
        / f"ant-auto-{account_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_account(account_id: int) -> dict:
    from core import db
    acc = db.get_account(int(account_id))
    if not acc:
        raise SystemExit(f"账号 #{account_id} 不存在")
    if not str(acc.get("access_token") or "").strip():
        raise SystemExit("账号没有 access_token，先查活刷新")
    if not str(acc.get("password") or "") and \
            not str(acc.get("email_source") or "").strip():
        raise SystemExit("账号既没有 password 也没有 email_source，无法登录")
    return acc


def borrow_mode() -> bool:
    from config.env_loader import env_bool
    return env_bool("ANT_SUBSCRIBE_BORROW", False)


def browser_proxy(state: dict) -> str:
    """浏览器实例用的代理：默认直连 EG 出口；借道模式走宿主机转发。"""
    if borrow_mode():
        return BORROW_PROXY
    return f"http://{state['exit_hostport']}"


# ------------------------------------------------------------------
# 崩溃容忍（坑25）：等待放本进程，原子操作可重试
# ------------------------------------------------------------------

def _crashed(exc) -> bool:
    return "crashed" in str(exc).lower()


def _retry(fn, tries: int = 4, pause: float = 0.5):
    """原子操作遇到 Page crashed 就稍等重试；其它异常照常抛。"""
    last = None
    for _ in range(max(1, int(tries))):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            if not _crashed(exc):
                raise
            last = exc
            time.sleep(pause)
    raise last


def _sleep(page, sec: float, *, heartbeat: float = HEARTBEAT_SEC) -> None:
    """本进程 sleep，并定期发一个最轻的页面请求（坑26：连接空闲会自己断）。"""
    end = time.time() + float(sec)
    last = time.time()
    while time.time() < end:
        time.sleep(min(0.5, max(0.05, end - time.time())))
        if heartbeat > 0 and time.time() - last >= heartbeat:
            last = time.time()
            try:
                _retry(lambda: page.evaluate("1"), 2, 0.3)
            except Exception:  # noqa: BLE001 - 心跳失败不影响等待
                pass


def _pause(page, lo: float, hi: float) -> float:
    """人味停顿：随机等一会儿（带心跳），返回实际秒数。"""
    sec = random.uniform(float(lo), float(hi))
    _sleep(page, sec)
    return sec


def _scroll_review(page) -> None:
    """提交前像人一样上下看一眼订单。用 JS 滚动，不用 mouse.wheel。"""
    for dy in (260, 180, -440):
        try:
            _retry(lambda dy=dy: page.evaluate(
                f"window.scrollBy({{top:{dy},behavior:'smooth'}})"), 2, 0.4)
        except Exception:  # noqa: BLE001 - 滚不动就算了
            return
        time.sleep(random.uniform(0.9, 1.8))


def _wait_form(fn, wait_sec: float, what: str):
    """按总时限等结账页的某个表单：没等到（普通超时）和 Page crashed 都续等。

    find_elements_frame 到点没找到抛的是普通 RuntimeError，不是 Page crashed，
    _retry 不会重试——首版 _pay_frame 只给了 6s，而表单 30s 才出来，#236 就这么
    白失败了一次。
    """
    start = time.time()
    end = start + float(wait_sec)
    next_log = start + 15
    while True:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            if time.time() >= end:
                raise
            if _crashed(exc):
                time.sleep(0.6)
        if time.time() >= next_log:
            next_log = time.time() + 15
            log("checkout", f"{what}还没出来，继续等（已 {int(time.time() - start)}s）")


def _pay_frame(page, *, wait_sec: float = FORM_WAIT_SEC):
    """等支付表单真正挂上来，返回带卡号框的那个 Stripe iframe。"""
    from core.elements_checkout import find_elements_frame
    return _wait_form(lambda: find_elements_frame(page, timeout_ms=6000),
                      wait_sec, "支付表单")


def _addr_frame(page, *, wait_sec: float = FORM_WAIT_SEC):
    """账单地址所在的 iframe：比卡号框渲染得晚，同样按总时限续等。"""
    from core.elements_checkout import find_address_frame

    def _find():
        frame = find_address_frame(page, timeout_ms=10000)
        if frame is None:
            raise RuntimeError("等不到账单地址 iframe（Stripe iframe 没渲染出来）")
        return frame

    return _wait_form(_find, wait_sec, "账单地址表单")


def _type_digits(frame, sel: str, want: str, *, chunk: int = 4, rounds: int = 6,
                 sleep=time.sleep, human: bool = False) -> dict:
    """在 Stripe Elements 的小框里输一串数字，小块输入、每块回读。

    打断（Page crashed）多半发生在连续输入的途中；以实际读到的内容为准，
    从已确认的位置续输，不从头来。输入乱了（多/少/错位）才整个重来。
    human=True：块长 3–5、键间 75–135ms、块间停顿都带随机，像人敲卡号。
    """
    from core.elements_checkout import _digits

    el = frame.locator(sel).first
    crashes = 0
    got = ""
    for _r in range(1, rounds + 1):
        try:
            _retry(lambda: el.click(timeout=5000), 3)
        except Exception:  # noqa: BLE001 - 被遮挡就退回直接 focus
            try:
                el.focus()
            except Exception:  # noqa: BLE001
                pass

        def _clear():
            el.press("Control+a")
            el.press("Delete")

        _retry(_clear, 3)
        sleep(0.3)
        got = ""
        ok = True
        pos = 0
        for _guard in range(60):          # 以实际回读到的位数推进，防死循环
            if pos >= len(want):
                break
            size = random.randint(3, 5) if human else chunk
            part = want[pos:pos + size]
            try:
                el.type(part, delay=random.randint(75, 135) if human else 60, timeout=5000)
            except Exception as exc:  # noqa: BLE001
                if not _crashed(exc):
                    raise
                crashes += 1
                sleep(0.6)
            sleep(random.uniform(0.2, 0.55) if human else 0.25)
            try:
                got = _retry(lambda: _digits(el.input_value(timeout=3000)), 3, 0.5)
            except Exception:  # noqa: BLE001
                got = ""
            if not want.startswith(got):
                ok = False
                break
            # 没打进去就原地重试；打进去几个就往前走几个
            pos = len(got)
        if ok and len(got) == len(want):
            return {"ok": True, "round": _r, "crashes": crashes, "len": len(want)}
        sleep(0.5)
    return {"ok": False, "rounds": rounds, "crashes": crashes, "got_len": len(got)}


def fill_card(page, card: dict, *, human: bool = False) -> dict:
    """卡号三要素，逐项回读校验。有效期用两位年（Stripe 的 MM / YY 框只收两位）。"""
    from core.elements_checkout import SEL_EL_CVC, SEL_EL_EXPIRY, SEL_EL_NUMBER, _digits
    frame = _pay_frame(page)
    mm = str(card.get("exp_month", "")).zfill(2)[-2:]
    yy = str(card.get("exp_year", ""))[-2:]
    fields = (("number", SEL_EL_NUMBER, _digits(card.get("number", ""))),
              ("expiry", SEL_EL_EXPIRY, mm + yy),
              ("cvc", SEL_EL_CVC, _digits(card.get("cvc", ""))))
    out = {}
    for kind, sel, want in fields:
        res = _type_digits(frame, sel, want, human=human)
        if not res.get("ok"):
            raise RuntimeError(
                f"填 {kind} 失败：回读 {res.get('got_len')} 位，期望 {len(want)} 位")
        out[kind] = True
        if human and kind != "cvc":
            time.sleep(random.uniform(1.5, 3.5))     # 换一个输入框之前停一下
    log("fill", "卡片三要素已填好并回读校验通过")
    return out


_STATE_PICK_JS = """([sel, want]) => {
  const el = document.querySelector(sel); if (!el) return '';
  const w = String(want).trim().toLowerCase(); let hit = null;
  for (const o of el.options) {
    if (String(o.value).trim().toLowerCase() === w ||
        String(o.text).trim().toLowerCase() === w) { hit = o.value; break; }
  }
  if (hit === null) return '';
  const desc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value');
  if (desc && desc.set) desc.set.call(el, hit); else el.value = hit;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return el.value; }"""


def fill_address(frame, billing: dict, *, sleep=time.sleep) -> dict:
    """逐字段填账单地址（美国卡的地址），每步一次性求值，被打断可重入。

    国家必须先选：州下拉按国家重建，顺序反了选不到州。
    改地址会触发税重算，调用方要在返回之后、等稳定了再读金额。
    """
    from core.elements_checkout import (SEL_AD_CITY, SEL_AD_COUNTRY,
                                        SEL_AD_LINE1, SEL_AD_LINE2,
                                        SEL_AD_NAME, SEL_AD_POSTAL,
                                        SEL_AD_STATE, _js_fill, _js_select)
    out = {}
    country = str(billing.get("country") or "").strip().upper()
    if not country:
        raise RuntimeError("账单国家为空")
    got = _retry(lambda: _js_select(frame, SEL_AD_COUNTRY, country), 4, 0.6)
    out["country"] = got.strip().upper() == country
    if not out["country"]:
        raise RuntimeError(f"选账单国家 {country} 失败，页面实际 {got or '空'}")
    sleep(1.8)        # 州下拉按国家重建
    for sel, key in ((SEL_AD_NAME, "name"), (SEL_AD_LINE1, "line1"),
                     (SEL_AD_LINE2, "line2"), (SEL_AD_CITY, "city"),
                     (SEL_AD_POSTAL, "postal")):
        val = str(billing.get(key) or "").strip()
        if not val:
            out[key] = True
            continue
        got = ""
        for _ in range(3):
            got = _retry(lambda sel=sel, val=val: _js_fill(frame, sel, val), 4, 0.6)
            if got.strip() == val:
                break
            sleep(0.4)
        out[key] = (got.strip() == val)
        sleep(0.3)
    state = str(billing.get("state") or "").strip()
    if state:
        out["state"] = bool(_retry(
            lambda: frame.evaluate(_STATE_PICK_JS, [SEL_AD_STATE, state]), 4, 0.6))
    sleep(2.5)        # 等税重算
    return out


def gate_ok(cur, amt, cap) -> bool:
    """金额闸门：币种必须是 EGP、金额可读且不超过上限。"""
    try:
        value = float(amt)
    except (TypeError, ValueError):
        return False
    return (bool(cur) and str(cur).upper() == CURRENCY
            and value > 0 and value <= float(cap) + 0.01)


def cleanup_plan(*, submitted: bool, outcome_known: bool, success: bool) -> str:
    """实例怎么收尾：delete（成功，全清）/ stop（没提交，留现场排查）/
    keep（已提交但结果未知——浏览器不能掐，页面可能还在处理）。"""
    if success:
        return "delete"
    if submitted and not outcome_known:
        return "keep"
    return "stop"


class _Shim:
    """PaySession 替身：打码/3DS/套餐确认只需要这几个属性。"""

    def __init__(self, sid: str, account_id: int, email: str, promo: str,
                 card_mask: str = ""):
        self.sid = sid
        self.account_id = account_id
        self.email = email
        self.promo_code = promo
        self.card_mask = card_mask      # 回滚时按卡尾记静默拒付要用
        self.state = self.message = self.gate_error = ""
        self.submitted = False
        self.shot_b64 = ""
        self._cmd = __import__("queue").Queue()
        self.updated_at = time.time()


# ------------------------------------------------------------------
# prep：领码 + 出口 + 选卡
# ------------------------------------------------------------------

def slot_conflict(now=None) -> tuple[bool, str]:
    """离自动订阅的整点槽太近：Ant 一跑 5–10 分钟，紧挨着整点启动会和它撞车。"""
    from core import auto_subscribe_scheduler as sched
    try:
        if not sched.is_enabled():
            return False, ""
        nxt = sched.next_run_at(now)
    except Exception:  # noqa: BLE001 - 判断不了就不拦
        return False, ""
    if not nxt:
        return False, ""
    mins = (nxt - (now or sched._now_sgt())).total_seconds() / 60.0
    if mins < SLOT_GUARD_MIN:
        return True, f"{nxt:%H:%M} 是自动订阅的整点槽（还有 {mins:.0f} 分钟）"
    return False, ""


def _exit_history_path() -> Path:
    import os
    return Path(os.environ.get("ANT_SUBSCRIBE_LOG_ROOT") or "/app/logs") / EXIT_HISTORY


def _rotate_browser_exit(exits: list) -> list:
    """浏览器入口轮换：最近用过的排后面。

    1024proxy 每次租到的常是同样几条入口，同一入口对节点又是粘性 IP（坑23）——
    一天里反复用同一个 IP 提交支付容易被风控。2026-12-02 五次提交全打在同一个 IP 上。
    """
    exits = [str(e) for e in exits if e]
    try:
        used = [str(x) for x in
                json.loads(_exit_history_path().read_text(encoding="utf-8"))][-4:]
    except Exception:  # noqa: BLE001
        used = []

    def rank(e: str) -> int:
        hp = e.rsplit("//", 1)[-1]
        return used.index(hp) if hp in used else -1

    return sorted(exits, key=rank)        # 稳定排序：没用过的保持原序排前面


def _remember_browser_exit(hostport: str) -> None:
    p = _exit_history_path()
    try:
        used = [str(x) for x in json.loads(p.read_text(encoding="utf-8"))]
    except Exception:  # noqa: BLE001
        used = []
    used.append(str(hostport))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(used[-8:]), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 记不上不影响订阅
        pass


def _tail4(mask) -> str:
    return "".join(ch for ch in str(mask or "") if ch.isdigit())[-4:]


def _card_knobs() -> tuple[str, set]:
    """手动选卡的两个口子（环境变量或 .env），排查拒付时用：

      ANT_SUBSCRIBE_CARD_TAIL=9516           优先用这张卡（余额不够照常充值）
      ANT_SUBSCRIBE_EXCLUDE_TAILS=5290,1022  这些卡这次不用（比如刚被拒过的）
    """
    from config.env_loader import env_str
    prefer = _tail4(env_str("ANT_SUBSCRIBE_CARD_TAIL", ""))
    raw = env_str("ANT_SUBSCRIBE_EXCLUDE_TAILS", "").replace("，", ",")
    exclude = {_tail4(p) for p in raw.split(",")}
    return prefer, {t for t in exclude if t}


def _attach_profile() -> str:
    """接到节点上已在跑的实例上继续（手动单步走通后别再登录一遍）。

    ANT_SUBSCRIBE_ATTACH=<profileId>：drive 不新开实例，对这个实例再 POST 一次
    session 挂上统一 CDP 入口；里面已有登录态就跳过登录，提链/填卡/收尾照常。
    """
    from config.env_loader import env_str
    return str(env_str("ANT_SUBSCRIBE_ATTACH", "") or "").strip()


def _browser_login_first() -> bool:
    """ANT_SUBSCRIBE_BROWSER_LOGIN=1：有密码+2FA 的号也跳过协议注入，直接走浏览器登录链。"""
    from config.env_loader import env_bool
    return env_bool("ANT_SUBSCRIBE_BROWSER_LOGIN", False)


def _chat_password(acc: dict) -> str:
    """ChatGPT 的登录密码（extra_json.registration_password），不是 acc.password。

    2026-12-03 #270：浏览器登录链一直拿 acc.password 往 ChatGPT 的密码页里填，而那是
    邮箱密码（另码），页面报"电子邮件地址或密码不正确"；协议登录用的是注册密码所以
    没事。之前几单能过是因为走了邮箱 OTP，压根没碰密码页。
    """
    try:
        from core.db import _extract_registration_password
        return str(_extract_registration_password(acc) or "").strip()
    except Exception:  # noqa: BLE001
        ex = acc.get("extra_json") or {}
        if isinstance(ex, str):
            try:
                ex = json.loads(ex)
            except Exception:  # noqa: BLE001
                ex = {}
        return str((ex or {}).get("registration_password") or "").strip()


def _pick_prep_card(client, declines: dict, min_balance: float, is_payable,
                    *, prefer: str = "", exclude=frozenset()):
    """prep 的选卡：没拉黑、余额够（低余额模式下）、账单地址可付，优先没被静默拒付过的。

    账单地址每张卡要两次网络请求才查得到，所以不整批查：先按余额和黑名单筛出
    候选，随机打乱后逐张查地址，查到第一张可用的就停（= 在可用卡里随机抽）。
    返回 (选中的卡, 地址不可付被跳过的卡尾)；一张都没有时卡为 None。
    prefer 指定的卡只要还在候选里就先用它；exclude 里的卡尾这次不参与（含换卡重试）。
    """
    from core.auto_subscribe_scheduler import _card_balance, _card_blacklist

    blacklist = _card_blacklist()
    cands: list = []
    for c in client.list_cards(page_size=100) or []:
        if str(c.get("cardStatus") or "").upper() != "ACTIVE":
            continue
        t = _tail4(c.get("cardNoMask"))
        if t and (t in blacklist or t in exclude):
            continue
        if min_balance and _card_balance(c) < min_balance:
            continue
        cands.append((t, c))

    if prefer:
        for t, c in cands:
            if t == prefer and is_payable(client, c):
                log("prep", f"按 ANT_SUBSCRIBE_CARD_TAIL 指定用卡 {c.get('cardNoMask')}")
                return c, []
        log("prep", f"指定的卡尾 {prefer} 不在可用候选里，改随机")

    clean, dirty = [], []
    for t, c in cands:
        (dirty if int(declines.get(t) or 0) else clean).append(c)
    skipped: list = []
    for pool in (clean, dirty):          # 先在没被拒付过的里抽，都没有才轮到其余
        random.shuffle(pool)
        for c in pool:
            if is_payable(client, c):
                log("prep", f"候选 {len(clean) + len(dirty)} 张"
                            f"（没被静默拒付过 {len(clean)} 张），"
                            f"地址不可付跳过 {len(skipped)} 张")
                return c, skipped
            skipped.append(_tail4(c.get("cardNoMask")))
    return None, skipped


def _needs_recharge(pick: dict, need: float, low_balance: bool) -> bool:
    from core.auto_subscribe_scheduler import _card_balance
    return (not low_balance) and _card_balance(pick) < need


def cmd_prep(account_id: int) -> int:
    from core.auto_subscribe_scheduler import (
        _CARD_DECLINES_KEY, _account_low_balance_threshold, _addr_is_payable,
        _card_balance, _meta_json, _query_account_balance,
        _verified_proxies_in_country)
    from core.team_checkout_service import (claim_next_promo_code,
                                            fetch_1024proxy_ips,
                                            release_promo_code)
    from core.vcc_client import build_client_from_config
    from core.vcc_funds import required_usd
    from config import vcc as cfg
    from config.env_loader import env_bool

    conflict, why = slot_conflict()
    if conflict and not env_bool("ANT_SUBSCRIBE_IGNORE_SLOT", False):
        log("prep", f"{why}；为避免和它撞车不启动（整点过后再试，"
                    f"或设 ANT_SUBSCRIBE_IGNORE_SLOT=1 强制）")
        return 2

    acc = load_account(account_id)
    email = str(acc.get("email") or "")

    promo = claim_next_promo_code(int(account_id), email)
    if not promo:
        log("prep", "优惠码池没有可用码")
        return 2

    def give_up(reason: str) -> int:
        ok = release_promo_code(str(promo["code"]), f"ant-sub prep: {reason}")
        log("prep", f"放弃：{reason}（退码={ok}）")
        return 2

    exits = _verified_proxies_in_country(
        fetch_1024proxy_ips(COUNTRY, 4, minutes=120), COUNTRY)
    if not exits:
        return give_up("没有可用 EG 出口")
    log("prep", f"领码 {promo['code']} (id={promo['id']})；EG 出口 {len(exits)} 个")
    exits = _rotate_browser_exit(exits)       # 浏览器入口轮换，最近用过的排后面

    # 账户充不起一次充值时，只能用卡内余额本来就够的卡（低余额模式）
    client = build_client_from_config()
    need = float(required_usd(cfg))
    acct_threshold = _account_low_balance_threshold(cfg)
    acct_bal = _query_account_balance(client) if acct_threshold > 0 else None
    low_balance = acct_bal is not None and acct_bal < acct_threshold
    log("prep", f"需 {need:.2f} USD；VCC 账户余额 {acct_bal}；低余额模式={low_balance}")

    prefer, exclude = _card_knobs()
    if exclude:
        log("prep", f"ANT_SUBSCRIBE_EXCLUDE_TAILS：本次不用卡尾 {sorted(exclude)}")
    pick, skipped = _pick_prep_card(
        client, _meta_json(_CARD_DECLINES_KEY, {}) or {},
        need if low_balance else 0.0, _addr_is_payable,
        prefer=prefer, exclude=exclude)
    if not pick:
        return give_up("没有余额够且账单地址可付的 VCC 卡"
                       f"（地址不可付 {len(skipped)} 张：{skipped}）")
    if _needs_recharge(pick, need, low_balance):
        from core.vcc_funds import ensure_funds
        chk = ensure_funds(client, str(pick.get("cardId")), cfg)
        if chk.recharged:
            log("prep", f"已充值 {chk.recharged} USD 到 {pick.get('cardNoMask')}")

    state = {
        "account_id": int(account_id), "email": email,
        "promo": str(promo["code"]), "promo_id": int(promo["id"]),
        "exit_hostport": exits[0].rsplit("//", 1)[-1],
        "exits": [str(e) for e in exits],
        "card_id": str(pick.get("cardId") or ""),
        "card_mask": str(pick.get("cardNoMask") or ""),
        "card_balance": _card_balance(pick),
        "exclude_tails": sorted(exclude),      # 换卡重试时也不用这些
        "created_at": time.time(),
    }
    (state_dir(account_id) / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    _remember_browser_exit(state["exit_hostport"])
    log("prep", f"state 已写：卡 {state['card_mask']}（余额 {state['card_balance']:.2f}）"
                f" 出口 {state['exit_hostport']}")
    return 0


def cmd_release(account_id: int, reason: str = "手动退码") -> int:
    from core.team_checkout_service import release_promo_code
    f = state_dir(account_id) / "state.json"
    if not f.exists():
        log("release", "没有 state 文件")
        return 2
    state = json.loads(f.read_text(encoding="utf-8"))
    ok = release_promo_code(state["promo"], f"ant-sub #{account_id}: {reason}")
    log("release", f"{state['promo']} 退码={ok}")
    return 0 if ok else 1


# ------------------------------------------------------------------
# drive：浏览器全流程
# ------------------------------------------------------------------

def _exit_alive(exit_hp: str, timeout: float = 12.0) -> bool:
    """出口是否还活着：经它请求一个轻量公网端点。

    2026-11-21 #155 事故：出口在会话中途断气，页面早已渲染所以看着正常，
    提交支付却挂 4 分钟后被判 "Payment was not approved"，零扣款。
    租约 120 分钟 ≠ 全程健康，提链前、提交前各检一次。
    """
    import urllib.request
    proxies = {"http": f"http://{exit_hp}", "https": f"http://{exit_hp}"}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    try:
        with opener.open("http://api.ipify.org", timeout=timeout) as resp:
            ip = (resp.read() or b"").decode("utf-8", "replace").strip()
        return bool(ip)
    except Exception as exc:  # noqa: BLE001
        log("exit", f"出口 {exit_hp} 健康检查失败: {str(exc)[:100]}")
        return False


def _order_exits_by_liveness(exits: list, timeout: float = 6.0) -> list:
    """出口按"活着"排前：并行探一遍，死的排后面（不丢，留给后面兜底）。

    2026-12-02 四次实跑有三次在第 1 条入口上白等 40 秒才换出口（服务器侧那条粘性
    IP 一直超时）。协议登录和提链都该从活的开始试。
    """
    from concurrent.futures import ThreadPoolExecutor
    exits = [str(e) for e in exits if e]
    if len(exits) <= 1:
        return exits
    try:
        with ThreadPoolExecutor(max_workers=len(exits)) as pool:
            flags = list(pool.map(
                lambda e: _exit_alive(e.rsplit("//", 1)[-1], timeout), exits))
    except Exception:  # noqa: BLE001 - 探活失败就按原序
        return exits
    return ([e for e, ok in zip(exits, flags) if ok]
            + [e for e, ok in zip(exits, flags) if not ok])


def _shot(page, d: Path, name: str) -> None:
    def _take():
        page.screenshot(path=str(d / f"{name}.png"))

    try:
        _retry(_take, 3, 0.8)
        log("shot", name)
    except Exception as exc:  # noqa: BLE001
        log("shot", f"{name} 失败: {str(exc)[:80]}")


def _snippet(page, n: int = 160) -> str:
    """页面文字开头，排障用；读不到也不抛。"""
    try:
        return " ".join((page.inner_text("body", timeout=3000) or "").split())[:n]
    except Exception:  # noqa: BLE001
        return "<读不到页面文字>"


def _snapshot(page, d: Path, name: str) -> None:
    """失败现场：截图 + URL + 页面文字开头。#236 首跑没留下任何现场，只能靠复跑排查。"""
    _shot(page, d, name)
    try:
        txt = " ".join((page.inner_text("body", timeout=3000) or "").split())[:200]
    except Exception as exc:  # noqa: BLE001
        txt = f"<{type(exc).__name__}: {str(exc)[:60]}>"
    try:
        url = str(page.url or "")[:100]
    except Exception as exc:  # noqa: BLE001
        url = f"<{type(exc).__name__}>"
    log("drive", f"现场 {name}：url={url} 页面={txt}")


def _wait_challenge(page, step: str, timeout: float = 60.0) -> None:
    from core.ant_node_bridge import _detect_challenge, _wait_out_challenge
    try:
        if _retry(lambda: _detect_challenge(page).get("active"), 3, 0.8):
            log(step, "CF 质询中，等待通过…")
            _retry(lambda: _wait_out_challenge(page, timeout=timeout, step=step),
                   4, 1.0)
    except Exception as exc:  # noqa: BLE001 - 质询探测失败不挡流程
        log(step, f"质询探测异常（继续）: {str(exc)[:80]}")


def _goto(page, url: str) -> str:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:  # noqa: BLE001
        # 导航途中被崩打断、或 domcontentloaded 事件没等到，页面多半已到位
        # （2026-12-02 #268：chatgpt.com 已登录页全渲染出来，只是事件 45s 没触发）。
        # 后面的步骤各自验状态，这里不拦。
        if not (_crashed(exc) or "Timeout" in type(exc).__name__
                or "exceeded" in str(exc)):
            raise
        time.sleep(1.5)
    return _retry(lambda: page.url)


def _browser_loc(page) -> str:
    """浏览器实际出口的国家码（Cloudflare trace 的 loc=）；拿不到返回空串。

    坑23/24：同一入口对服务器和对节点是两个 IP，prep 的国家校验只证明服务器那一侧，
    浏览器这一侧得在 chatgpt.com 同源下自己看一眼。请求带 10 秒超时。
    """
    try:
        txt = _retry(lambda: page.evaluate(
            "new Promise(res => { const t = setTimeout(() => res(''), 10000);"
            " fetch('/cdn-cgi/trace').then(r => r.text())"
            ".then(s => { clearTimeout(t); res(s); }).catch(() => { clearTimeout(t); res(''); }); })"),
            2, 0.5)
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(r"^loc=([A-Za-z]{2})", str(txt or ""), re.M)
    return m.group(1).upper() if m else ""


# 必须是"裸箭头函数"形态，由 Playwright 识别成函数后再调用。2026-12-02 #275：写成
# `(() => new Promise(...))()` 自执行形态时，Playwright 把整串当函数体去调用，抛
# "(intermediate value) is not a function"，被 _session_state 吞成 anon——三个号注入
# 的 session 明明是好的，全被误判成"为空"，白走了一遍浏览器登录（邮箱 OTP + TOTP）。
_SESSION_JS = """() => new Promise(res => {
  const t = setTimeout(() => res('timeout'), %d);
  fetch('/api/auth/session').then(r => r.json())
    .then(j => { clearTimeout(t); res(j && j.user ? 'ok' : 'anon'); })
    .catch(() => { clearTimeout(t); res('anon'); });
})"""


def _session_state(page, timeout_ms: int = 15000) -> str:
    """"ok" 已登录 / "anon" 未登录或请求失败 / "timeout" 接口不返回。

    page.evaluate 等一个 Promise 是没有超时的：2026-12-02 #269 在出口 36906 上
    /api/auth/session 永不返回，drive 挂在这一步，只能人工杀。所以超时放在 JS 里。
    """
    try:
        return str(_retry(lambda: page.evaluate(_SESSION_JS % int(timeout_ms)), 2, 0.5)
                   or "anon")
    except Exception:  # noqa: BLE001
        return "anon"


def _session_ok(page) -> bool:
    """仅凭 URL 判断登录 = 假阳性（坑8）；只认 /api/auth/session 非 {}。"""
    return _session_state(page) == "ok"


def _protocol_cookies(email: str, exits: list) -> tuple[list, str]:
    """协议登录（密码+TOTP）取可注入浏览器的 cookie；返回 (cookies, 实际跑通的出口)。

    坑24：同一批埃及出口里有的对协议客户端 403（authorize 即 403，不是废号），
    所以按出口逐条换着试。
    """
    from core.vcc_pay_session import _login_cookies_for
    used: list = []
    try:
        cookies = _login_cookies_for(email, list(exits), rounds=max(1, len(exits)),
                                     gap=8.0, used_proxy_out=used)
    except Exception as exc:  # noqa: BLE001
        log("login", f"协议登录异常: {type(exc).__name__}: {str(exc)[:120]}")
        return [], ""
    return list(cookies or []), (str(used[0]) if used else "")


def _gen_link(acc: dict, state: dict) -> dict | None:
    """现提单席位链。逐条出口试：有的出口对接口 403，提链只认埃及出口。
    账号级问题（令牌失效/被吊销）换出口也没用，直接返回 None。"""
    from core.team_checkout_service import generate_team_checkout_link
    exits = [str(e) for e in (state.get("exits") or []) if e] \
        or [f"http://{state['exit_hostport']}"]
    for ex in exits:
        hostport = ex.rsplit("//", 1)[-1]
        try:
            res = generate_team_checkout_link(
                token=str(acc.get("access_token") or ""),
                proxy_address=f"http://{hostport}",
                workspace="MyTeam", seats=2, country=COUNTRY, currency=CURRENCY,
                promo_assigned={"id": int(state["promo_id"]),
                                "code": state["promo"]},
                use_1024proxy=False,
                account_id=int(state["account_id"]),
                account_email=state["email"],
                account_proxy=str(acc.get("proxy_used") or ""),
                auto_pay=False) or {}
        except Exception as exc:  # noqa: BLE001
            res = {"error": f"{type(exc).__name__}: {exc}"}
        if res.get("ok"):
            if int(res.get("seats") or 2) != 1:
                log("link", f"拿到 {res.get('seats')} 席，不是单席位链")
                return None
            log("link", f"提链成功（出口 {hostport}）")
            return {"url": str(res["url"]), "exit": hostport}
        err = str(res.get("error") or "")
        log("link", f"出口 {hostport} 提链不成：{err[:90]}")
        if "TOKEN_EXPIRED" in err or "token_revoked" in err:
            return None
    return None


def _read_total(page) -> tuple:
    from core.elements_checkout import read_elements_total
    return _retry(lambda: read_elements_total(page, fallback_currency=CURRENCY), 4)


def _funded_cards(client, exclude_mask: str, *, exclude_tails=()) -> list:
    """拒付后换卡用：其余余额够、没拉黑的卡；exclude_tails 里的这次也不用。"""
    from core.auto_subscribe_scheduler import _card_blacklist
    from core.vcc_funds import required_usd
    from config import vcc as cfg
    try:
        need = float(required_usd(cfg))
    except Exception:  # noqa: BLE001
        need = 18.0
    bl = _card_blacklist()
    out = []
    for c in client.list_cards(page_size=100) or []:
        if str(c.get("cardStatus") or "").upper() != "ACTIVE":
            continue
        mask = str(c.get("cardNoMask") or "")
        if mask == exclude_mask:
            continue
        tail = "".join(ch for ch in mask if ch.isdigit())[-4:]
        if tail and (tail in bl or tail in exclude_tails):
            continue
        if float(c.get("balance") or 0) >= need:
            out.append(c)
    return out


def _settle(page, shim, cfg, client, card_id: str) -> str:
    """提交后等落定：success / declined / captcha / timeout。"""
    from core.vcc_pay_session import (_detect_captcha, _find_3ds_frame,
                                      _handle_3ds_interactive,
                                      _try_solve_captcha)
    deadline = time.time() + SUBMIT_TIMEOUT
    while time.time() < deadline:
        try:
            if "success" in str(page.url or ""):
                return "success"
            if _detect_captcha(page):
                log("submit", "出现人机验证，尝试打码…")
                if not _try_solve_captcha(page, shim, cfg):
                    return "captcha"
                time.sleep(8)
                continue
            # 必须解包再判：找不到时它返回 (None, "")，整体判真恒为 True
            # （旧版脚本就是这么写的，每轮轮询都白跑一趟 3DS 处理）。
            frame_3ds, _sel = _find_3ds_frame(page)
            if frame_3ds is not None:
                log("submit", "出现 3DS，走交互处理…")
                _handle_3ds_interactive(page, shim, cfg, client, card_id)
                time.sleep(10)
                continue
            txt = page.inner_text("body", timeout=3000) or ""
        except Exception as exc:  # noqa: BLE001 - Page crashed：下一轮再看
            if not _crashed(exc):
                raise
            time.sleep(1)
            continue
        low = txt.lower()
        hit = next((k for k in OFFER_REJECT_MARKERS if k in low), "")
        if hit:
            log("submit", f"优惠码在支付确认时被拒（命中 {hit!r}）")
            return "offer_rejected"
        bad = [k for k in DECLINE_WORDS if k in low]
        if bad:
            log("submit", f"支付被拒: {bad[0]}")
            return "declined"
        _sleep(page, 5)
    return "timeout"


def _bookkeep(state: dict, shim) -> bool:
    """记账 + 套餐确认。没生效就回滚登记、记一次静默拒付、登记待重订。"""
    from core import db
    from core.auto_subscribe_scheduler import (note_card_used, record_card_success,
                                               reset_retry_attempts)
    from core.team_checkout_service import record_used_promo_code
    from core.vcc_pay_session import (_rollback_payment_records,
                                      _verify_payment_effective)
    aid = int(state["account_id"])
    record_used_promo_code(state["promo"], account_id=aid,
                           account_email=state["email"])
    db.set_account_paid_at(aid)
    db.set_account_pay_card(aid, f"VCC-{str(state['card_mask'])[-4:]}")
    db.update_account_team_checkout(aid, clear=True)     # 付过的链即作废
    note_card_used(state["card_mask"])
    log("done", "记账完成，开始套餐确认…")
    effective = _verify_payment_effective(shim, aid)
    if effective:
        record_card_success(state["card_mask"])
        reset_retry_attempts()
    else:
        _rollback_payment_records(shim, note_decline=True)
    log("done", f"套餐确认 effective={effective}")
    return bool(effective)


def _wait_node_free(ant, *, wait_sec: float = NODE_FREE_WAIT_SEC) -> bool:
    """开自己的实例前，先等节点上别人的实例结束。True = 开工时节点是空的。

    节点统一 CDP 入口只有一个"活动实例"位，新开实例会把位子抢过来：对方已建立的
    连接不受影响，但对方此刻若重连就会连到我们的实例上。2026-12-02 #236 首跑恰好
    与注册 Job 328 撞车（两边都没坏），不赌运气，先等；等不到再照常开。
    """
    end = time.time() + float(wait_sec)
    while True:
        try:
            act = ant.active_profile() or {}
        except Exception as exc:  # noqa: BLE001 - 查不到状态就别拦
            log("ant", f"节点活动实例查询失败（照常开实例）: {str(exc)[:80]}")
            return True
        if not act.get("running"):
            return True
        if time.time() >= end:
            log("ant", f"等了 {int(wait_sec)}s 节点仍被占用，照常开实例"
                       "（连接各自绑定实例，实测可并行）")
            return False
        log("ant", f"节点上有别的实例在跑（{str(act.get('profileId') or '')[:8]}…），等它结束")
        time.sleep(10)


class _NodeLock:
    """节点统一 CDP 入口一次只服务一个活动实例：同一时间只允许一个 drive。"""

    def __enter__(self):
        import fcntl
        self._fh = open(LOCK_FILE, "w")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fh.close()
            raise SystemExit("已有另一个 ant-subscribe 在跑（节点一次只能驱动一个实例）")
        return self

    def __exit__(self, *exc):
        import fcntl
        try:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        self._fh.close()
        return False


class SubmitUncertain(RuntimeError):
    """可能已经点到了订阅，但页面没有表现出开始处理——按"已提交、结果未知"处理。"""


class _NetTap:
    """提交期间把支付相关接口的返回记下来。

    被拒时页面只有一句 "Payment was not approved"，真正的原因（发卡行 / Stripe 风控 /
    OpenAI 自己的拦截，各自错误码不同）在确认接口的返回体里。2026-12-02 Ant 路径连拒
    8 笔而 Cloak 正常，就是因为没抓到这个，只能猜。只在主流程里读返回体（事件回调里
    调同步 API 容易死锁），长数字串打码。
    """

    PAT = re.compile(r"/payments/|/checkout|payment_intent|confirmation_token|"
                     r"setup_intent|/confirm", re.I)

    def __init__(self):
        self._resps = []
        self.rows: list = []

    def attach(self, page) -> None:
        page.on("response", self._on_response)

    def _on_response(self, resp) -> None:
        try:
            if resp.request.resource_type not in ("xhr", "fetch"):
                return
            if self.PAT.search(str(resp.url)):
                self._resps.append(resp)
        except Exception:  # noqa: BLE001 - 监听器不能影响主流程
            pass

    def drain(self) -> list:
        """把监听到的返回读成 (状态码, URL, 打码后的返回体)。"""
        out = []
        for resp in self._resps[-20:]:
            try:
                body = resp.text()[:1200]
            except Exception as exc:  # noqa: BLE001
                body = f"<读不到返回体 {type(exc).__name__}>"
            out.append((resp.status, str(resp.url)[:120],
                        re.sub(r"\d{12,19}", "<num>", body)))
        self.rows.extend(out)
        return out

    def dump(self, step: str, limit: int = 12) -> None:
        self.drain()
        for status, url, body in self.rows[-limit:]:
            log(step, f"[{status}] {url} :: {body[:700]}")


_FLOW_MARKS = ("/checkout/confirm", "confirmation_tokens")


def _capture_confirm(page, click, *, wait_sec: float = 60.0):
    """点订阅的同时等确认接口的返回，当场把返回体记进日志。

    2026-12-02 #274：_NetTap 是事后才读返回体，那时 Stripe 的 iframe 已经卸了，只能
    拿到 TargetClosedError，被拒原因又没抓到。确认接口（/checkout/confirm）的返回
    必须在点击后的那一刻读。

    返回值：confirm 的 Response（已记日志）/ 只等到 confirmation_token 的 Response
    （支付流程已启动、确认还没来，交给 settle）/ None——点击后连 token 请求都没发，
    这次点击被吞了（2026-12-03 #273：新实例第一次点就是这样，等 4 分钟也不会有结果）。
    """
    first = {"resp": None}

    def _on_response(r) -> None:
        if first["resp"] is None and any(k in str(r.url) for k in _FLOW_MARKS) \
                and r.request.resource_type in ("xhr", "fetch"):
            first["resp"] = r

    page.on("response", _on_response)
    try:
        try:
            with page.expect_response(
                    lambda r: "/checkout/confirm" in str(r.url)
                    and r.request.resource_type in ("xhr", "fetch"),
                    timeout=wait_sec * 1000) as confirmed:
                click()
            resp = confirmed.value
        except SubmitUncertain:
            raise
        except Exception:  # noqa: BLE001 - 没等到 confirm
            resp = None
        if resp is not None and "/checkout/confirm" in str(resp.url):
            try:
                body = re.sub(r"\d{12,19}", "<num>", resp.text()[:1200])
                log("net", f"[{resp.status}] {str(resp.url)[:120]} :: {body}")
            except Exception as exc:  # noqa: BLE001
                log("net", f"确认接口返回体读不到（{type(exc).__name__}）")
            return resp
        return first["resp"]           # 流程已启动（只等到 token）或 None（点击被吞）
    finally:
        page.remove_listener("response", _on_response)


def _idle_submit(page) -> bool:
    """订阅按钮回到空闲态：可用、不忙、没弹窗。文案随界面语言变（Subscribe / 订阅），不看文案。"""
    parts = _submit_state(page).split("|")
    return len(parts) >= 4 and parts[0] == "on" and parts[2] != "true" and not parts[3]


_OUTCOME_MARKERS = ("not approved", "payment failed", "支付失败", "未获批准")


def _page_says_outcome(page) -> bool:
    """页面上已经有支付结果文案或成功 URL——即使没抓到请求也不能下"没提交"的结论。"""
    if "success" in str(getattr(page, "url", "") or "").lower():
        return True
    try:
        txt = (page.inner_text("body") or "").lower()
    except Exception:  # noqa: BLE001 - 读不到页面就别下"没提交"的结论
        return True
    return any(m in txt for m in _OUTCOME_MARKERS)


def _submit_state(page) -> str:
    """订阅按钮的状态快照：禁用与否 / 文案 / 忙碌标记 / 页面上有没有弹窗。"""
    from core.elements_checkout import SEL_EL_SUBMIT
    js = ("(() => { const b = document.querySelector(%s); if (!b) return 'gone';"
          " const d = document.querySelector('[role=\"dialog\"],[role=\"alertdialog\"]');"
          " return [b.disabled ? 'off' : 'on', (b.innerText || '').trim().slice(0, 24),"
          " b.getAttribute('aria-busy') || '',"
          " d ? 'dialog:' + (d.innerText || '').trim().slice(0, 40) : ''].join('|'); })()"
          % json.dumps(SEL_EL_SUBMIT))
    try:
        return str(_retry(lambda: page.evaluate(js), 3, 0.5) or "")
    except Exception:  # noqa: BLE001
        return ""


def _wait_submit_started(page, before: str, timeout: float) -> bool:
    """按钮状态相对点击前变了（禁用 / 转圈 / 弹窗）= 页面开始处理了。"""
    if not before:
        return True                      # 读不到基线就当处理了，宁可不重复点
    end = time.time() + float(timeout)
    while time.time() < end:
        now = _submit_state(page)
        if now and now != before:
            return True
        time.sleep(0.7)
    return False


def _click_submit(page) -> None:
    """像人一样点「订阅」，且必须恰好点一次。

    鼠标先移过去再按下。鼠标操作途中被 Page crashed 打断时不能盲目再点：先看按钮
    状态变没变，变了就不点了。点完确认页面开始处理，否则抛 SubmitUncertain
    （调用方当作"已提交、结果未知"，不退码）。
    """
    from core.elements_checkout import SEL_EL_SUBMIT
    before = _submit_state(page)
    btn = page.locator(SEL_EL_SUBMIT).first
    box = None
    try:
        _retry(lambda: btn.scroll_into_view_if_needed(timeout=5000), 2, 0.4)
        box = _retry(lambda: btn.bounding_box(), 2, 0.4)
    except Exception as exc:  # noqa: BLE001 - 位置拿不到就走 locator 点击
        if not _crashed(exc):
            raise
    if box:
        x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
        y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
        try:
            page.mouse.move(x, y, steps=random.randint(18, 30))
            time.sleep(random.uniform(0.25, 0.6))
            page.mouse.down()
            time.sleep(random.uniform(0.06, 0.14))
            page.mouse.up()
        except Exception as exc:  # noqa: BLE001 - 打断了：可能已经点上了，先看状态
            if not _crashed(exc):
                raise
            time.sleep(1.0)
        if _wait_submit_started(page, before, 6.0):
            return
    # 鼠标没点上（被遮挡 / 位置拿不到）：退回 locator 强制点击；崩溃重试前先看状态
    for _ in range(3):
        try:
            btn.click(timeout=8000, force=True)
            break
        except Exception as exc:  # noqa: BLE001
            if not _crashed(exc):
                raise
            if _wait_submit_started(page, before, 3.0):
                return
            time.sleep(0.6)
    else:
        raise SubmitUncertain("点击订阅时页面反复崩溃")
    if not _wait_submit_started(page, before, 15.0):
        raise SubmitUncertain("点了订阅但页面没有开始处理（按钮状态没变、也没有弹窗）")


def _review_before_submit(page, since_at: float, *, target: float | None = None) -> float:
    """提交前把节奏放慢到人味最短时长，期间上下看一眼页面。返回实际等待秒数。"""
    if target is None:
        target = random.uniform(*HUMAN_SUBMIT_SEC)
    left = float(target) - (time.time() - since_at)
    if left > 0:
        _scroll_review(page)
        _sleep(page, left)
    return max(0.0, left)


def cmd_drive(account_id: int) -> int:
    from config import vcc as cfg
    from config.auto_subscribe import AUTO_SUBSCRIBE_MAX_AMOUNT as CAP
    from core.card_address import fetch_card_address
    from core.elements_checkout import read_seat_quantity
    from core.team_checkout_service import release_promo_code
    from core.vcc_client import build_client_from_config
    from core.ant_browser_client import AntBrowserClient

    d = state_dir(account_id)
    f = d / "state.json"
    if not f.exists():
        log("drive", "没有 state.json，先跑 prep")
        return 2
    state = json.loads(f.read_text(encoding="utf-8"))
    if time.time() - float(state.get("created_at") or 0) > STATE_MAX_AGE_SEC:
        log("drive", "state 已超 90 分钟，重跑 prep")
        return 2

    acc = load_account(account_id)
    email, promo = state["email"], state["promo"]
    mask, card_id = str(state["card_mask"]), str(state["card_id"])
    shim = _Shim(f"ant{account_id}-{int(time.time())}", int(account_id),
                 email, promo, card_mask=mask)
    page = None                      # 失败时要留现场（fail 里用）

    def release(reason: str) -> None:
        ok = release_promo_code(promo, f"ant-sub #{account_id}: {reason}")
        log("drive", f"退码 {promo} = {ok}（{reason}）")

    def fail(reason: str) -> int:
        """没提交（或确定没扣款）的失败：留现场、退码收手。"""
        if page is not None:
            _snapshot(page, d, "90_fail")
        release(reason)
        return 1

    with _NodeLock():
        ant = AntBrowserClient()
        attach = _attach_profile()
        if attach:
            try:
                opened = ant.open_profile(attach)
                opened.created_by_run = True      # 收尾按"本轮创建"走 cleanup_profile，删不删跟全局开关
            except Exception as exc:  # noqa: BLE001
                log("ant", f"attach 实例 {attach[:8]} 失败：{type(exc).__name__}: {str(exc)[:120]}")
                return fail("attach 实例失败")
            log("ant", f"attach 到实例 {opened.profile_id}")
        else:
            _wait_node_free(ant)
            try:
                opened = ant.open_profile(proxy_url=browser_proxy(state),
                                          launch_args=EXTRA_LAUNCH_ARGS,
                                          email=f"auto-{account_id}-{email}")
            except Exception as exc:  # noqa: BLE001 - 实例没起来也得退码，别把码卡在 using
                log("ant", f"实例启动失败：{type(exc).__name__}: {str(exc)[:120]}")
                return fail("实例启动失败")
            log("ant", f"实例 {opened.profile_id} 已启动（代理 {browser_proxy(state)}）")
        state["profile_id"] = opened.profile_id    # 失败留现场后可 ANT_SUBSCRIBE_ATTACH 接着跑
        f.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        browser = None
        submitted = outcome_known = success = False
        try:
            browser = pw.chromium.connect_over_cdp(opened.cdp_url, timeout=30000)
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            page.set_default_timeout(int(float(getattr(cfg, "VCC_PAGE_TIMEOUT", 60) or 60) * 1000))
            tap = _NetTap()
            tap.attach(page)

            # ---- 浏览器这一侧的出口必须是埃及（prep 只证明了服务器那一侧，坑23/24）----
            _goto(page, "https://chatgpt.com/")
            _wait_challenge(page, "boot")
            loc = _browser_loc(page)
            log("ant", f"浏览器出口 {loc or '未知'}（入口 {state['exit_hostport']}）")
            if loc and loc != COUNTRY:
                return fail(f"浏览器出口不是 {COUNTRY}（实际 {loc}，"
                            f"入口 {state['exit_hostport']}）")
            # 接口可达性也要在浏览器这一侧看：服务器侧探活过了不代表节点侧能用。
            # 2026-12-02 #269：36906 能开页面、trace 也是 EG，但 /api/auth/session 永不返回。
            if _session_state(page) == "timeout":
                return fail(f"出口 {state['exit_hostport']} 对 chatgpt.com 接口无响应，"
                            f"换出口再试")

            # ---- 登录（2026-11-20 定稿）：有密码+2FA 优先协议登录注入 cookie ----
            # 更快、少一次页面暴露；akmoz 邮箱会回收，邮件 OTP 不可依赖。
            # 浏览器登录链留给无密码账号，以及注入后 session 不成立的时候。
            # 坑23：直连模式下协议登录与浏览器是两个埃及 IP；注入后必须验 session。
            exits = _order_exits_by_liveness(
                state.get("exits") or [f"http://{state['exit_hostport']}"])
            password = _chat_password(acc) or str(acc.get("password") or "")
            totp_secret = str(acc.get("totp_secret") or "")
            login_ok = False
            if attach:
                # 页面刚开时 /api/auth/session 偶尔还没就绪：多探几轮。attach 的前提就是
                # 实例里有登录态，探不到直接收手，别再往里注入协议 cookie 把好 session 冲掉。
                for i in range(3):
                    probe = _session_state(page)
                    if probe == "ok":
                        login_ok = True
                        break
                    if i < 2:
                        log("login", f"attach 模式 session 未就绪（{probe}），再探 {i + 1}/2")
                        _sleep(page, 4)
                if not login_ok:
                    return fail("attach 模式：实例里没有登录态（先手动登录再 attach）")
                log("login", "attach 模式：实例里已有登录态，跳过登录")
            if not login_ok and password and _browser_login_first():
                # 2026-12-03 #273：只注入协议 cookie 的会话，确认接口回 {"status":"blocked"}
                # （OpenAI 自己的风控，不是发卡行）；而当天两单成功的实例都先在浏览器里走过
                # 一遍登录（邮箱 OTP + TOTP）。这个口子跳过注入、直接走浏览器登录链。
                log("login", "ANT_SUBSCRIBE_BROWSER_LOGIN=1：跳过协议注入，直接走浏览器登录")
                login_ok = _login(page, email, password, totp_secret,
                                  str(acc.get("email_source") or ""))
            if not login_ok and password and totp_secret:
                log("login", "有密码+2FA：走协议登录（密码+TOTP）注入 cookie")
                cookies, used = _protocol_cookies(email, exits)
                if cookies:
                    _retry(lambda: ctx.add_cookies(list(cookies)), 3, 0.8)
                    log("login", f"注入 {len(cookies)} 个协议 cookie（出口 {used or '?'}）")
                    _goto(page, "https://chatgpt.com/")
                    _wait_challenge(page, "login")
                    probe = _session_state(page)
                    if probe == "ok":
                        login_ok = True
                        log("login", "协议 cookie 注入后 session 验证通过")
                    elif probe == "timeout":
                        return fail(f"出口 {state['exit_hostport']} 对 chatgpt.com 接口无响应，"
                                    f"换出口再试")
                    else:
                        log("login", "注入后 session 为空，改走浏览器登录")
            if not login_ok:
                login_ok = _login(page, email, password, totp_secret,
                                  str(acc.get("email_source") or ""))
            if not login_ok:
                return fail("登录失败（协议优先+浏览器兜底都没成）")
            _shot(page, d, "10_logged_in")

            # ---- 现提链、秒开（坑9：链有时效）----
            if not _exit_alive(state["exit_hostport"]):
                return fail(f"出口 {state['exit_hostport']} 已失活，不进入支付")
            got = _gen_link(acc, dict(state, exits=exits))
            if not got:
                return fail("提链失败（逐条出口都没成）")
            log("link", f"单席位链 {got['url'][:70]}…")
            _goto(page, got["url"])
            _wait_challenge(page, "checkout")
            if "auth/login" in str(page.url or ""):
                return fail("开链被重定向到登录页")
            try:
                _pay_frame(page)          # 等支付表单真正挂上来
            except Exception as exc:  # noqa: BLE001
                return fail(f"结账页没渲染出支付表单：{str(exc)[:80]}")
            _shot(page, d, "11_checkout")
            seats = _retry(lambda: read_seat_quantity(page), 4)
            if seats is not None and seats != 1:
                return fail(f"页面 {seats} 席")

            # ---- 填卡/地址 → 金额闸门 → 提交；拒付换一张有余额卡重来一次 ----
            # 2026-11-20 #155 实测：好卡也会 "Payment was not approved"（账户/尝试
            # 级风控），换一张有余额卡重填重交是唯一自动化对策；两连拒就收手。
            client = build_client_from_config()
            outcome = ""
            form_at = time.time()                # 人味节奏从表单出来起算
            for card_round in (1, 2):
                if card_round == 1:
                    _pause(page, 6, 14)          # 先看一会儿页面
                else:
                    _pause(page, 15, 30)         # 刚被拒付，别马上再交
                card = client.card_secrets(card_id)
                fill_card(page, card, human=True)
                _shot(page, d, f"12_card_filled_r{card_round}")
                _pause(page, 2, 5)
                addr = fill_address(_addr_frame(page),
                                    fetch_card_address(card.get("number") or ""))
                bad = [k for k in ("country", "line1", "city") if not addr.get(k)]
                if bad:
                    return fail(f"账单地址没填全：{bad}")
                _shot(page, d, f"13_address_filled_r{card_round}")
                _pause(page, 3, 7)
                cur, amt = _read_total(page)
                log("gate", f"应付 {cur} {amt}")
                if not gate_ok(cur, amt, CAP):
                    return fail(f"金额闸门未过: {cur} {amt} > {CAP}")

                # 人味节奏：表单出来到点订阅至少 HUMAN_SUBMIT_SEC
                waited = _review_before_submit(page, form_at)
                log("submit", f"页面停留 {int(time.time() - form_at)}s（补等 {waited:.0f}s）")

                # 开链到提交的间隙里出口也可能断气（#155 实际死点）
                if not _exit_alive(state["exit_hostport"]):
                    return fail(f"提交前出口 {state['exit_hostport']} 失活，停止")
                log("submit", f"点击订阅（第 {card_round} 张卡 {mask}）…")
                try:
                    resp = _capture_confirm(page, _click_submit)
                    extra = 0
                    # 2026-12-03 #273/#270/#278：新实例前几次点订阅都会被吞——按钮忙几秒就
                    # 回到空闲，连 confirmation_token 都不发；隔 8 分钟以上再点就一次过。
                    # 没发起请求 = 没有扣款风险，隔一阵再点，直到真发起为止（见下方兜底）。
                    while (resp is None and _idle_submit(page)
                           and extra < SWALLOWED_CLICK_RETRIES
                           and time.time() - form_at < SWALLOWED_CLICK_MAX_AGE):
                        extra += 1
                        log("submit", "点击后没有发起支付请求，按钮已回到空闲态，"
                                      f"{SWALLOWED_CLICK_RETRY_GAP_SEC}s 后再点"
                                      f"（{extra}/{SWALLOWED_CLICK_RETRIES}）")
                        _sleep(page, SWALLOWED_CLICK_RETRY_GAP_SEC)
                        resp = _capture_confirm(page, _click_submit)
                    if resp is None and _idle_submit(page) and not _page_says_outcome(page):
                        # 点了几次都没发起支付请求，页面也没任何结果文案：确定没提交。
                        return fail(f"点击 {1 + extra} 次都没发起支付请求（未提交、未扣款）")
                    submitted = True
                except SubmitUncertain:
                    submitted = True              # 可能已经点上了：按"已提交、结果未知"走
                    raise
                _shot(page, d, f"14_submitted_r{card_round}")
                outcome = _settle(page, shim, cfg, client, card_id)
                if outcome != "success":
                    tap.dump("net")           # 被拒/未知：把确认接口的返回体留进日志

                if outcome == "success":
                    success = outcome_known = True
                    break
                if outcome == "declined":
                    outcome_known = True          # 明确被拒 = 没扣款
                    alts = (_funded_cards(client, mask, exclude_tails=set(
                                state.get("exclude_tails") or _card_knobs()[1]))
                            if card_round == 1 else [])
                    if not alts:
                        return fail("拒付，且没有其他有余额的卡可换"
                                    if card_round == 1 else "两张卡均被拒付")
                    card_id = str(alts[0].get("cardId") or "")
                    mask = str(alts[0].get("cardNoMask") or "")
                    shim.card_mask = mask
                    submitted = False              # 重新填卡，再提交
                    log("submit", f"换卡重试：{mask}")
                    continue
                if outcome == "captcha":
                    outcome_known = True          # 验证码挡着，钱没扣
                    return fail("人机验证无法自动完成")
                if outcome == "offer_rejected":
                    outcome_known = True          # 确认页没过，钱没扣
                    _snapshot(page, d, "16_offer_rejected")
                    # 提链时码已被 OpenAI 接受（页面显示 Offer applied + 折后价），到
                    # 确认才被拒，问题在账号不在码：#236 换新码照样被拒，而同一张码
                    # 在别的账号上提链正常、还走到了支付审核。所以码退回池子，账号
                    # 留给人工判断（别作废码——首版就这么写，白作废了两张）。
                    from core.auto_subscribe_scheduler import record_offer_rejection
                    record_offer_rejection(account_id)      # 和 Cloak 路径记在同一处
                    ok = release_promo_code(
                        promo, f"ant-sub #{account_id}: 确认支付时报 offer can't be applied"
                               f"（疑似账号不符合优惠条件）")
                    log("drive", f"优惠码在支付确认时被拒：退码={ok}，未扣款；疑似账号级问题")
                    return 5
                log("submit", "超时未落定，结果未知：不退码不记账，人工核对卡扣款")
                _snapshot(page, d, "15_unknown")
                return 3                         # 实例保留不动（见 finally）

            _shot(page, d, "15_success")
            success = _bookkeep(dict(state, card_mask=mask, card_id=card_id), shim)
            return 0 if success else 4               # 页面报成功但套餐没生效
        except Exception as exc:  # noqa: BLE001 - 兜底：任何崩溃都要留下原因
            import traceback
            traceback.print_exc()
            log("drive", f"异常退出 {type(exc).__name__}: {str(exc)[:120]}")
            if page is not None:
                _snapshot(page, d, "91_exception")
            if not submitted:
                release(f"异常 {type(exc).__name__}")     # 现场上面已留，不再重复截图
                return 1
            # 只有"已提交、结果未知"才算未知；没提交的失败码已退，按普通失败报
            return 3 if (submitted and not outcome_known) else 1
        finally:
            try:
                if browser:
                    browser.close()
            except Exception:  # noqa: BLE001
                pass
            pw.stop()
            plan = cleanup_plan(submitted=submitted, outcome_known=outcome_known,
                                success=success)
            try:
                if plan == "delete":
                    if attach:
                        # attach 的实例不是本轮建的：收尾沿用全局开关（保留策略下只停不删）
                        ant.cleanup_profile(opened)
                        log("cleanup", f"attach 实例已停止：profile={opened.profile_id}")
                    else:
                        # 本轮临时建的 auto- 实例是一次性的，和全局的"保留实例"开关无关
                        ant.delete_profile(opened.profile_id)
                        log("cleanup", "临时实例已删除")
                elif plan == "stop":
                    ant.stop_profile(opened.profile_id)
                    log("cleanup", f"失败现场保留（stop 未 delete）："
                                   f"profile={opened.profile_id}")
                else:
                    log("cleanup", f"结果未知，实例保留不动等页面自己处理完："
                                   f"profile={opened.profile_id}")
            except Exception as exc:  # noqa: BLE001
                log("cleanup", f"清理失败: {str(exc)[:80]}")
            print(json.dumps({"ok": success, "sid": shim.sid, "promo": promo,
                              "card": mask, "message": shim.message},
                             ensure_ascii=False), flush=True)


# ------------------------------------------------------------------
# 浏览器登录链（无密码账号 / 注入不成功时的兜底），#153/#155 实证
# ------------------------------------------------------------------

_PROBE_JS = """(() => {
  const vis = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const q = s => [...document.querySelectorAll(s)].some(vis);
  const btnText = [...document.querySelectorAll('button,a')]
    .filter(vis).map(e => (e.innerText || '').trim());
  return {
    email: q("input[name='email'],input[type='email']"),
    pwd: q("input[type='password']"),
    otp: q("input[autocomplete='one-time-code']"),
    pwlink: btnText.some(t => /^使用密码继续|continue with password$/i.test(t)),
    entry: btnText.some(t => /^(登录|继续登录|log in)$/i.test(t)),
    host: location.host, path: location.pathname,
  };
})()"""


def _login(page, email: str, password: str, totp_secret: str,
           email_source: str) -> bool:
    """登录链（#153/#155 实证）：URL 驱动状态机。

    #153：邮箱页 → 「使用密码继续」→ 密码 → TOTP → 落地（不耗 OTP 邮件）。
    #155：OpenAI 侧无密码入口 → email-verification 页 → akmoz 取码 → TOTP。
    两类账号都收敛到 fetch('/api/auth/session') 双重验证。
    """
    import pyotp

    otp_waiter = None
    if email_source:
        try:
            from core.ant_node_bridge import default_otp_waiter
            otp_waiter = default_otp_waiter(email, email_source, max_wait=90)
        except Exception:  # noqa: BLE001 - 取码器不可用时密码路径仍可用
            log("login", "OTP 等待器构建失败，仅密码路径可用")

    def _submit():
        from playwright.sync_api import TimeoutError as PWTimeout
        try:
            page.locator("button[type='submit']").first.click(
                timeout=5000, force=True)
        except PWTimeout:
            page.keyboard.press("Enter")

    def _type_first(selectors: list, text: str, delay: int = 45) -> bool:
        for css in selectors:
            try:
                loc = page.locator(css).first
                if not loc.is_visible(timeout=800):
                    continue
                loc.fill("")
                loc.type(text, delay=delay)
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    _goto(page, "https://auth.openai.com/log-in")
    _sleep(page, 4)
    _wait_challenge(page, "login")
    deadline = time.time() + LOGIN_TIMEOUT
    email_sent_at = 0.0
    pwd_sent_at = 0.0
    email_rounds = 0
    land_checks = 0
    pick_sent = False
    tried_pwlink = tried_email_otp = pwd_sent = totp_sent = False
    while time.time() < deadline:
        try:
            u = str(page.url or "")
            st = page.evaluate(_PROBE_JS)
        except Exception:  # noqa: BLE001 - 导航瞬间/崩溃可能失败
            _sleep(page, 2)
            continue

        if st.get("host") == "chatgpt.com" and st.get("path") in ("", "/"):
            probe = _session_state(page)
            if probe == "ok":
                log("login", "session 验证通过")
                return True
            # 2026-12-02 #275：TOTP 过后落地 chatgpt.com，第一下没探到 session 就回头
            # 重登，结果 auth 记着这个号直接弹"选择账号"页，空转到超时；事后在同一
            # 实例上单步复探，session 明明是好的。落地后多探几轮再放弃，anon 和超时分开记。
            land_checks += 1
            if land_checks <= 3:
                log("login", f"落地 chatgpt.com 但 session 还没就绪（{probe}），再探 {land_checks}/3")
                _sleep(page, 4)
                continue
            land_checks = 0
            log("login", f"chatgpt.com 但 session 始终不成立（{probe}），回登录页重试")
            _goto(page, "https://auth.openai.com/log-in")
            _sleep(page, 3)
            email_sent_at = 0.0
            pick_sent = False
            tried_pwlink = tried_email_otp = pwd_sent = totp_sent = False
            continue

        if "/choose-an-account" in u:
            # 2026-12-02 #275：回头重登时 auth 记着这个号，直接弹 Welcome back /
            # 选择账号页。点本账号一下就接着走回调落地，不用再过密码/OTP/TOTP。
            if pick_sent:
                _sleep(page, 2)
                continue
            pick_sent = True
            try:
                page.get_by_text(email, exact=False).first.click(
                    timeout=5000, force=True)
                log("login", "auth 弹出选择账号页，已点本账号")
            except Exception as exc:  # noqa: BLE001
                log("login", f"选择账号页没点上（{type(exc).__name__}），等页面稳定")
            _sleep(page, 6)
            continue

        if not email_sent_at:
            if st.get("email"):
                if _type_first(["input[name='email']", "input[type='email']"],
                               email):
                    time.sleep(0.6)
                    _submit()
                    email_sent_at = time.time()
                    log("login", "邮箱已提交")
                    _sleep(page, 5)
                    continue
            if st.get("entry"):
                try:
                    page.get_by_text("登录", exact=True).first.click(
                        timeout=5000, force=True)
                except Exception:  # noqa: BLE001
                    page.locator("a:has-text('登录')").first.click(
                        timeout=5000, force=True)
                _sleep(page, 5)
                continue
            _sleep(page, 2)
            continue

        # 提交邮箱后被 auth 打回入口页（坑10：auth 有自己的持久会话，失效时就地重来）。
        # 2026-12-02 #269：页面停在「你的会话已结束」，下面的分派一个都不命中，空转到
        # 5 分钟超时。回到邮箱步骤重来，最多 3 轮。
        if (email_sent_at and time.time() - email_sent_at > 8
                and str(st.get("path") or "") == "/log-in"
                and not st.get("email") and not st.get("pwd") and st.get("entry")):
            email_rounds += 1
            if email_rounds > 3:
                log("login", f"提交邮箱后 {email_rounds - 1} 次被打回入口页，登录失败")
                return False
            log("login", "提交邮箱后被 auth 打回入口页，重来一轮")
            email_sent_at = 0.0
            tried_pwlink = tried_email_otp = pwd_sent = totp_sent = False
            continue

        # ---- 邮箱提交后的第二阶段：按 URL 分派 ----
        if "/email-verification" in u:
            if not tried_pwlink and st.get("pwlink"):
                tried_pwlink = True
                try:
                    page.get_by_text("使用密码继续", exact=False).first.click(
                        timeout=5000, force=True)
                except Exception as exc:  # noqa: BLE001
                    # 2026-12-02 #271：页面还在跳转时点不到，以前这一下超时会让整次
                    # 登录按异常收场。没点上就等页面稳定，循环里再看下一步。
                    log("login", f"点「使用密码继续」没点上（{type(exc).__name__}），等页面稳定")
                log("login", "走密码链接")
                _sleep(page, 4)
                continue
            tried_pwlink = True
            if tried_email_otp:
                _sleep(page, 2)
                continue
            tried_email_otp = True
            if not otp_waiter:
                log("login", "停在验证码页且无取码器，登录失败")
                return False
            log("login", "等 OTP 邮件…")
            code = otp_waiter(email_sent_at)
            if not code:
                log("login", "OTP 邮件超时未取到")
                return False
            if _type_first(["input[autocomplete='one-time-code']",
                            "input[name='code']",
                            "input[inputmode='numeric']"], code, delay=60):
                time.sleep(0.5)
                _submit()
                log("login", "邮箱 OTP 已提交")
                _sleep(page, 8)
            continue
        if "/log-in/password" in u or st.get("pwd"):
            if not pwd_sent:
                pwd_sent = True                 # 先置位：密码只提交一次
                pwd_sent_at = time.time()
                if password and _type_first(["input[type='password']"], password):
                    time.sleep(0.6)
                    _submit()
                    log("login", "密码已提交")
                _sleep(page, 8)
            elif time.time() - pwd_sent_at > 20:
                # 2026-12-02 #269：密码页没过去时旧逻辑每轮都重新提交，8 秒一次连交
                # 6 次，再下去就是"尝试次数过多"。过不去就把页面文字留下来收手。
                log("login", f"密码提交后仍停在密码页，放弃（页面：{_snippet(page)}）")
                return False
            else:
                _sleep(page, 3)
            continue
        if "/mfa-challenge" in u or (st.get("otp") and pwd_sent):
            if totp_sent or not totp_secret:
                _sleep(page, 2)
                continue
            code = pyotp.TOTP(totp_secret).now()
            if _type_first(["input[autocomplete='one-time-code']",
                            "input[name='code']"], code, delay=60):
                time.sleep(0.5)
                _submit()
                totp_sent = True
                log("login", "TOTP 已提交")
                _sleep(page, 8)
            continue
        _sleep(page, 2)
    log("login", f"超时未完成登录（url={str(page.url)[:70]}）")
    return False


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("prep", "drive", "release"):
        print(__doc__)
        sys.exit(2)
    cmd = sys.argv[1]
    aid = int(sys.argv[2])
    sys.exit({"prep": cmd_prep, "drive": cmd_drive,
              "release": cmd_release}[cmd](aid))
