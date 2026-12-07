---
name: sub2api-import
description: 把生产环境的订阅号按编号导入 sub2api（生成 AGxx-Team1 账号）。当用户提到导入 sub2api、导入 sub2、把编号 X 到 Y 的订阅导入、补跑 Codex、AGxx-Team1 账号时使用，即使没有明确说"导入"这两个字。
---

# 导入订阅号到 sub2api

生产上分两步：**没跑过 Codex 授权的号先批量补跑，再逐个调导入接口**。已封装成脚本，
在本仓库根目录运行（也可用绝对路径）：

```bash
python .agents/skills/sub2api-import/scripts/import_sub2.py 137-142 --dry-run  # 先看计划，无副作用
python .agents/skills/sub2api-import/scripts/import_sub2.py 137-142            # 真正执行
```

编号支持 `137-142`、`137,139`、`137-140,142` 混写。脚本通过 SSH（默认别名
`Isvoro-li-HKCN2-Std`，可 `--ssh 别名` 覆盖）把编排脚本投到服务器上执行，全程：

1. 从 `/opt/turb-gpt-free-register/turb.sqlite3` 按 `payload.subscription_no` 解析编号
   → 账号 id / 邮箱 / codex_status，编号有缺失直接报错退出（防止用户口误）
2. `codex_status != success` 的号：`POST /api/codex/retry-bulk`（workers=1 串行，cloak
   驱动），轮询到全部终态——单号 3 分钟（无手机验证）～10 分钟（HeroSMS 手机验证），
   详细日志在服务器 `注册日志/codex-retry-<email>.log`
3. 逐个 `POST /api/accounts/<id>/import-sub2`：命名 AG<编号>-Team1（周限额加 Z）、
   按注册出口同名匹配 sub2api 代理、分组 [6]、关训练数据共享、gpt-6-luna 测试连接；
   导入成功后自动调 sub2api 的 `models/sync-upstream`，把上游实时模型目录**合并**进
   白名单（与界面按钮同语义：只增不减；上游目录只有 Codex 当前暴露的十来个，
   直接替换会砍掉 gpt-5.x/image 系列。脚本内置的 MODEL_NAMES 只是新建账号的兜底初始值，
   sub2api 自己不会维护这张表）
4. 登录 sub2api 列账号做最终核验，输出汇总表；任何一步失败退出码非 0

## 判读输出

- 每个导入号一行：`#137 AG137-Team1 acc_id=72 updated=False proxy=LazyCat-KDDI-2 privacy=True/training_off test=True model=gpt-6-luna whitelist=32 err=-`
- `test=True` 且 `privacy=True/training_off` 才算完整成功；`updated=True` 只是同名覆盖更新，不是错误
- `whitelist=` 是同步后的模型数；出现 `同步失败/同步异常` 只代表白名单停留在脚本内置表（WARN 不算失败），账号仍可用
- 核验行的 `模型数=` 应与 `whitelist=` 一致，不一致说明同步没落库
- `FAIL` 行或最终核验缺号 → 先看该号的 codex-retry 日志定位哪一步失败
- 代理不可达只降级（不挂代理导入）不阻断，行里 `proxy=` 会是空的

## 注意

- 本地 turb.sqlite3 是空壳，编号解析必须发生在生产库（脚本已处理），别在本地查
- `.env` 的 `WEBUI_AUTH_CODE` 值可能带引号，脚本用 shlex 剥引；手动 curl 时
  `cut -d= -f2` 会带上引号导致 401
- cloak 资料目录共享，不要把 `--workers` 调大并发补跑
- SSH 握手偶发被断（已知坑），重跑即可
- 脚本只做两类写操作（retry-bulk、import-sub2），不碰库、不回显密钥

## 手动兜底（脚本不可用时）

在服务器上：

```bash
cd /opt/turb-gpt-free-register
CODE=$(python3 -c "import shlex;print([shlex.split(l)[0].split('=',1)[1] for l in open('.env') if l.startswith('WEBUI_AUTH_CODE=')][0])")
# 1) 批量补跑 Codex（workers 保持 1）
curl -s -X POST http://localhost:5002/api/codex/retry-bulk -H "X-Auth-Code: $CODE" \
  -H "Content-Type: application/json" -d '{"account_ids": [207, 78], "workers": 1}'
# 2) 逐个导入（会卡到测试连接结束，-m 给 300）
curl -s -m 300 -X POST http://localhost:5002/api/accounts/207/import-sub2 \
  -H "X-Auth-Code: $CODE" -H "Content-Type: application/json" -d '{}'
```

编号 → 账号 id 的映射用：

```bash
python3 - <<'EOF'
import sqlite3, json
conn = sqlite3.connect('file:/opt/turb-gpt-free-register/turb.sqlite3?mode=ro', uri=True)
for i, email, payload in conn.execute('select id, email, payload from accounts'):
    p = json.loads(payload or '{}')
    if p.get('subscription_no') in (137, 138):
        print(p['subscription_no'], i, email, p.get('codex_status'))
EOF
```
