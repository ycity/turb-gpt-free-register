# -*- coding: utf-8 -*-
"""自动订阅配置：定时给单席位账号开 Team。

每到计划时刻检查一次账号池，发现"支持单席位但还没订阅"的号就自动走
完整订阅流程（随机选卡 -> 按卡号查账单地址 -> 生成长链 -> 支付）。

默认关闭：这会真实扣款，必须由人显式打开。
"""
from config.env_loader import apply_env_overrides

# 总开关。关掉则调度线程照常跑，但什么都不做。
#
# 默认 False 是刻意的：订阅会真金白银扣款且不可逆，不能因为部署了新版本
# 就自动开始花钱。确认流程跑通后再打开。
AUTO_SUBSCRIBE_ENABLED = False

# 检查时刻（新加坡时间 UTC+8 的整点），逗号分隔。
#
# 为什么用固定时刻而不是固定间隔：扣款要可预期，人得能知道"下一次可能
# 什么时候扣钱"。固定间隔跑几天就漂了，说不清下一次在什么时候。
#
# 写成字符串而不是列表：.env 覆盖只支持 bool/int/float/str/多行列表，
# 没有整数列表类型；逗号分隔最直观，解析时会忽略空白和非法值。
AUTO_SUBSCRIBE_HOURS = "0,1,9,10,12,14,16,18,20,22"

# 结算国家。出口国家必须和结算货币同区，否则 Stripe 直接拒付
#（实测 EGP 账单配美国卡会被发卡行拒）。
#
# EG/EGP 是当前在用的组合：埃及区单席位 1150 EGP，八折后 920 EGP，
# 比美区便宜。支付出口会按这里的国家现取 1024proxy 埃及节点。
AUTO_SUBSCRIBE_COUNTRY = "EG"

# 单次支付金额上限（按结算货币计）。超过就不付。
#
# 为什么要这道闸门：优惠码失效时页面会变成原价（EG 区 1150 EGP），
# 自动订阅没人盯着，很容易按原价扣掉。920 = 1150 × 0.8，正好是八折价，
# 高于它说明优惠码没生效，该停下来查而不是照付。
#
# 单位跟随 AUTO_SUBSCRIBE_COUNTRY 对应的货币，改结算国家时要一起改。
AUTO_SUBSCRIBE_MAX_AMOUNT = 920.0

# 新建 Team 工作区的名称。
AUTO_SUBSCRIBE_WORKSPACE = "MyTeam"

# 卡片黑名单：这些卡不参与随机选卡，逗号分隔的卡号后四位。
#
# 用途：某张卡被 Stripe 风控标记、或留作他用、或余额是给别的流程备的，
# 都不该被自动订阅随机抽到。按后四位匹配，不用填完整卡号。
#
# 5931：用户点名拉黑（余额 0.01，且用于换卡功能验证）。
# 8361：2026-11-18 #110 用它付款被 Stripe 拒（"Payment was not approved"），
#       余额 23.36 充足、出口也是 EG，仍被拒 → 判定该卡已被 Stripe 风控标记。
# 5762：2026-11-27 用户点名拉黑。
# 1090 / 0548：2026-11-30 #243、2026-12-01 #81 当时的"静默拒付"经 2026-12-02 20:00 槽
#       实证是优惠被拒弹窗（账号级、未扣款，生产当时识别不了），与卡无关，已放回卡池。
AUTO_SUBSCRIBE_CARD_BLACKLIST = "5931,8361,5762"

# 账户低余额阈值（USD）。
#
# 当 VCC 账户可用余额低于"低余额触发门槛"时，选卡策略从"非黑名单卡纯随机抽"
# 切换为"优先从卡内余额充足（>= 本阈值）的卡里挑使用次数最少的"；
# 触发门槛取 max(本阈值, VCC_RECHARGE_AMOUNT)（默认 max(18, 20) = 20 USD），
# 避免账户落在 [18, 20) 死区时既不选充足卡、又充不起单次 20 USD 充值。
# 设为 0 表示关闭该策略。
AUTO_SUBSCRIBE_LOW_BALANCE_USD = 18.0

# 调度线程多久醒一次（秒）。整点判断精确到小时，一分钟足够。
AUTO_SUBSCRIBE_POLL_INTERVAL = 60.0

# 支付失败后的最小重试间隔（分钟）。
#
# 失败（如出口被风控）不再占用整点，调度线程每分钟都醒着；没有这道闸
# 就等于每分钟重新发起一次——每次都要拉出口、提链、登录，白烧流量。
# 15 分钟 ≈ 熔断冷却时长，风控解除通常也在这个量级。
AUTO_SUBSCRIBE_RETRY_INTERVAL_MIN = 15

# 风控熔断：同一计划小时内被 "payment was not approved"（OpenAI confirm 返回
# blocked）拦满这么多次，就占掉整点不再重试，下个整点再来。
#
# 2026-12-06：出口被标记后 15 分钟重试 × 每轮 3 个候选没有上限，一个整点
# 最多 12 次真实提交全喂给风控。风控拦截换号换卡都没用，连试只会加重。
# 发卡行拒付不计入。设为 0 关闭熔断。
AUTO_SUBSCRIBE_RISK_BLOCK_LIMIT = 2

# 烧卡隔离：一张卡被 "payment was not approved" 拦过一次，就这么多天内不参与选卡。
#
# 2026-12-06 复盘 161 次提交：被拦过的卡此后 44 次重试 0 次成功，从没被拦过
# 的卡 95% 通过，且与账号、出口、登录方式无关——再拿同一张卡试只会多烧号。
# 到期自动放回（没人知道会不会恢复）。设为 0 永久隔离。
AUTO_SUBSCRIBE_CARD_BLOCK_DAYS = 30.0

# 验出口时顺手确认取得到 Stripe 脚本，取不到的出口跳过。
#
# 结账页要靠 js.stripe.com 挂载支付表单。2026-12-06 实测部分埃及出口对
# chatgpt.com 一切正常，对 *.stripe.com 的 TLS 握手却被线路破坏，页面只会
# 显示 "Unable to load payment form"。只验国家会选中这种出口，整轮白费。
# 每个落区出口多花约 1～10 秒。设为 False 关闭。
AUTO_SUBSCRIBE_VERIFY_STRIPE = True

# 导入的席位号订阅成功后自动换绑 2FA：把卖家的密钥换成本地新生成的。
#
# 2026-12-07 用户定的规矩：买来的 gmail 席位号付费后必须换绑（卖家同时握着
# 邮箱、密码和 2FA，不换照样能登进已付费的号）；系统自己注册的 outlook 号不用。
# 导入预热在测出单席位时会换绑一次，这里是兜底——手工补跑的号、预热时换绑
# 失败的号，付费生效后补换。判定看账号是不是 import-seat 导入的，不看邮箱后缀。
# 设为 False 关闭。
AUTO_SUBSCRIBE_ROTATE_2FA_AFTER_SUB = True

# 付费后等这么多分钟再换绑，给支付会话的套餐确认（约 3.5 分钟）留出时间。
AUTO_SUBSCRIBE_ROTATE_2FA_DELAY_MIN = 10

# 同一个号最多试这么多次，失败后按 15 分钟 × 已试次数退避；超过后停下等人工。
AUTO_SUBSCRIBE_ROTATE_2FA_MAX_ATTEMPTS = 6

# 明确不自动换绑的账号 id，逗号分隔。给"知道该换、但想挑时间手工换"的号留口子；
# 名单清掉后下一拍就会接着换。
AUTO_SUBSCRIBE_ROTATE_2FA_SKIP_IDS = ""

# 订阅成功后，还没有 2FA 的号自动补开（首次设置 2FA）。
#
# 2026-12-12 用户定的规矩。候选筛选不看 2FA，注册时 2FA 没开成的号（被 403 拦、
# 或 ENABLE_2FA 关着时注册的）照样会被自动订掉——#280 就是这样订成 Team 的，
# 付费后一直没有 2FA。已付费、过了等待期还没有密钥的号，由调度线程排队补开；
# 等待期、重试次数、退避和跳过名单沿用上面换绑那一套。设为 False 关闭。
AUTO_SUBSCRIBE_SETUP_2FA_AFTER_SUB = True

# 同步等支付结果的上限（秒）。各等待环节自身都有超时（会话级 900s），
# 这里只是兜底：超过就按"已发起、结果未知"返回，不无限阻塞调度线程。
AUTO_SUBSCRIBE_PAY_WAIT_SEC = 1800.0

# ---- .env overrides for WebUI editable fields ----
apply_env_overrides(globals(), {
    'AUTO_SUBSCRIBE_ENABLED': 'bool',
    'AUTO_SUBSCRIBE_HOURS': 'str',
    'AUTO_SUBSCRIBE_COUNTRY': 'str',
    'AUTO_SUBSCRIBE_MAX_AMOUNT': 'float',
    'AUTO_SUBSCRIBE_WORKSPACE': 'str',
    'AUTO_SUBSCRIBE_CARD_BLACKLIST': 'str',
    'AUTO_SUBSCRIBE_LOW_BALANCE_USD': 'float',
    'AUTO_SUBSCRIBE_POLL_INTERVAL': 'float',
    'AUTO_SUBSCRIBE_RETRY_INTERVAL_MIN': 'int',
    'AUTO_SUBSCRIBE_RISK_BLOCK_LIMIT': 'int',
    'AUTO_SUBSCRIBE_CARD_BLOCK_DAYS': 'float',
    'AUTO_SUBSCRIBE_VERIFY_STRIPE': 'bool',
    'AUTO_SUBSCRIBE_ROTATE_2FA_AFTER_SUB': 'bool',
    'AUTO_SUBSCRIBE_ROTATE_2FA_DELAY_MIN': 'float',
    'AUTO_SUBSCRIBE_ROTATE_2FA_MAX_ATTEMPTS': 'int',
    'AUTO_SUBSCRIBE_ROTATE_2FA_SKIP_IDS': 'str',
    'AUTO_SUBSCRIBE_SETUP_2FA_AFTER_SUB': 'bool',
    'AUTO_SUBSCRIBE_PAY_WAIT_SEC': 'float',
})
