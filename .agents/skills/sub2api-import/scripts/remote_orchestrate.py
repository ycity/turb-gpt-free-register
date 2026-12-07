#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在服务器上执行的编排脚本：解析编号 → 补跑 Codex → 导入 sub2api → 核验。

由本地 import_sub2.py 通过 `ssh <host> python3 - <args>` 以 stdin 投递运行。
仅用标准库；不回显任何密钥；只做 retry-bulk / import-sub2 两类写操作。
"""
import argparse
import json
import shlex
import sqlite3
import sys
import time
import urllib.error
import urllib.request

# 管道下 stdout 编码跟 locale 走，服务器 LANG 不定，强制 UTF-8 保证中文不乱码
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

POLL_INTERVAL = 45
POLL_MAX_SECONDS = 2 * 3600
TERMINAL = {"success", "failed", "stopped", "deactivated"}


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def read_env(path: str) -> dict:
    cfg = {}
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            try:
                k, v = shlex.split(line, comments=False)[0].split("=", 1)
            except Exception:  # noqa: BLE001 - 坏行跳过
                continue
            cfg.setdefault(k, v)
    return cfg


def http_json(url: str, *, payload=None, token="", header=None, timeout=300.0,
              method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    if method is None:
        method = "POST" if payload is not None else "GET"
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if header:
        req.add_header(*header)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def parse_numbers(items) -> set:
    nums = set()
    for item in items:
        for part in str(item).split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                lo, hi = part.split("-", 1)
                nums.update(range(int(lo), int(hi) + 1))
            else:
                nums.add(int(part))
    return nums


def resolve(project: str, numbers: set) -> dict:
    conn = sqlite3.connect(f"file:{project}/turb.sqlite3?mode=ro", uri=True)
    try:
        rows = conn.execute("select id, email, payload from accounts").fetchall()
    finally:
        conn.close()
    out, dup = {}, []
    for acc_id, email, payload in rows:
        try:
            p = json.loads(payload or "{}")
        except Exception:  # noqa: BLE001
            continue
        try:
            no = int(p.get("subscription_no"))
        except (TypeError, ValueError):
            continue
        if no not in numbers:
            continue
        if no in out:
            dup.append(no)
            continue
        out[no] = {
            "id": int(acc_id),
            "email": email,
            "kind": str(p.get("subscription_kind") or ""),
            "codex": str(p.get("codex_status") or ""),
            "live": str(p.get("live_check_status") or ""),
        }
    if dup:
        log(f"WARN 编号重复取首个: {sorted(set(dup))}")
    return out


def sync_account_models(sbase: str, tok: str, sub_acc_id: int):
    """把上游实时模型目录合并进账号白名单（等价于界面「同步上游模型」按钮）。

    语义与前端一致：只增不减的 union——上游目录今天只有 12 个（Codex 实时暴露的），
    直接替换会把 gpt-5.x/image 系列砍掉，必须合并进现有 mapping。
    sync-upstream 只回目录+落能力元数据，model_mapping 要自己 PUT；
    credentials 按键合并，非敏感键不回传会被丢弃，所以先 GET 回读再整体回传
    （access_token 等敏感键服务端自动保留）。返回 (ok, 合并后模型数或错误)。
    """
    out = http_json(f"{sbase}/api/v1/admin/accounts/{int(sub_acc_id)}/models/sync-upstream",
                    token=tok, method="POST", payload={}, timeout=120.0)
    models = ((out.get("data") or {}).get("models")) or []
    if not models:
        return False, "上游目录为空"
    acc = (http_json(f"{sbase}/api/v1/admin/accounts/{int(sub_acc_id)}",
                     token=tok, timeout=30).get("data")) or {}
    creds = acc.get("credentials") or {}
    if not creds:
        return False, "账号 credentials 为空"
    merged = dict(creds.get("model_mapping") or {})
    for m in models:
        merged.setdefault(str(m).strip(), str(m).strip())
    merged.pop("", None)
    creds["model_mapping"] = merged
    http_json(f"{sbase}/api/v1/admin/accounts/{int(sub_acc_id)}",
              token=tok, method="PUT", payload={"credentials": creds}, timeout=60)
    return True, len(merged)


def main() -> int:
    ap = argparse.ArgumentParser(description="订阅号导入 sub2api（服务器端编排）")
    ap.add_argument("numbers", nargs="+",
                    help="订阅编号，支持 137-142 / 137,139 / 137-140,142")
    ap.add_argument("--project", default="/opt/turb-gpt-free-register")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    numbers = parse_numbers(args.numbers)
    if not numbers:
        log("FAIL 没有解析到任何编号")
        return 2

    cfg = read_env(args.project + "/.env")
    code = (cfg.get("WEBUI_AUTH_CODE") or "").strip()
    webui = "http://localhost:5002"
    if not code:
        log("FAIL .env 里没有 WEBUI_AUTH_CODE")
        return 2
    hdr = ("X-Auth-Code", code)

    accs = resolve(args.project, numbers)
    missing = sorted(numbers - set(accs))
    if missing:
        log(f"FAIL 编号 {missing} 在生产库找不到（subscription_no），中止")
        return 2

    log("解析到 %d 个账号:" % len(accs))
    for no in sorted(accs):
        a = accs[no]
        log("  #%d -> id=%s %s codex=%s live=%s kind=%s"
            % (no, a["id"], a["email"], a["codex"] or "-", a["live"] or "-", a["kind"] or "-"))

    deactivated = [no for no, a in accs.items() if a["live"] == "deactivated"]
    if deactivated:
        log(f"WARN 废号不补跑不导入: {deactivated}")

    to_import = sorted(no for no in accs if no not in deactivated)

    if args.dry_run:
        ready = [no for no in to_import if accs[no]["codex"] == "success"]
        in_flight = [no for no in to_import if accs[no]["codex"] == "retrying"]
        trigger = [no for no in to_import
                   if accs[no]["codex"] not in ("success", "retrying")]
        log("DRY-RUN 计划: 已成功立即导入=%s 触发补跑=%s 在跑等成功再导=%s（无副作用，到此为止）"
            % (["#%d" % n for n in ready] or "无", trigger or "无",
               ["#%d" % n for n in in_flight] or "无"))
        return 0

    # sub2api 登录（供导入后模型同步与最终核验；失败只降级）
    sbase = (cfg.get("SUB2API_API_BASE") or "").rstrip("/")
    stok = ""
    if sbase:
        try:
            out = http_json(sbase + "/api/v1/auth/login", timeout=30,
                            payload={"email": cfg.get("SUB2API_ADMIN_EMAIL", ""),
                                     "password": cfg.get("SUB2API_ADMIN_PASSWORD", "")})
            stok = (out.get("data") or {}).get("access_token") or ""
        except Exception as exc:  # noqa: BLE001 - 同步是增强步骤，登录失败只降级
            log(f"WARN sub2api 登录失败，跳过导入后模型同步: {type(exc).__name__}: {exc}")

    failed = []

    def do_import(no: int) -> bool:
        """导入单个账号并同步白名单。返回是否完整成功（test+privacy）。"""
        a = accs[no]
        try:
            out = http_json(f"{webui}/api/accounts/{a['id']}/import-sub2",
                            header=hdr, timeout=300.0, payload={})
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            log(f"FAIL #{no} import HTTP {exc.code}: {detail}")
            return False
        except Exception as exc:  # noqa: BLE001
            log(f"FAIL #{no} import {type(exc).__name__}: {exc}")
            return False
        if not out.get("ok"):
            log(f"FAIL #{no} import: {str(out.get('error') or out)[:200]}")
            return False
        r = out.get("result") or {}
        t = r.get("test") or {}
        p = r.get("privacy") or {}
        whitelist = "-"
        if stok and r.get("account_id"):
            try:
                ok, detail = sync_account_models(sbase, stok, int(r["account_id"]))
                whitelist = f"{detail}" if ok else f"同步失败:{detail}"
                if not ok:
                    log(f"WARN #{no} 模型白名单未合并（导入本身成功，用脚本内置表）: {detail}")
            except Exception as exc:  # noqa: BLE001
                whitelist = f"同步异常:{type(exc).__name__}"
                log(f"WARN #{no} 模型白名单同步异常: {type(exc).__name__}: {exc}")
        log("#%d %s acc_id=%s updated=%s proxy=%s privacy=%s/%s test=%s model=%s whitelist=%s err=%s"
            % (no, r.get("name"), r.get("account_id"), r.get("updated"),
               r.get("proxy_name") or "-", p.get("ok"), p.get("mode") or p.get("error") or "-",
               t.get("ok"), t.get("model"), whitelist, (t.get("error") or "-")[:80]))
        return bool(t.get("ok") and p.get("ok"))

    # 2a) 已成功的立即导入，不等批次跑完
    ready = [no for no in to_import if accs[no]["codex"] == "success"]
    if ready:
        log("已成功的立即导入: %s" % " ".join("#%d" % n for n in ready))
        for no in ready:
            if not do_import(no):
                failed.append(no)
            accs[no]["imported"] = True

    # 2b) 触发补跑。retrying 说明上一批次还在容器里跑，不重复触发（会 409）
    need_trigger = sorted(a["id"] for no, a in accs.items()
                          if no in to_import
                          and a["codex"] not in ("success", "retrying"))
    if need_trigger:
        log("开始批量补跑 Codex（workers=%d）: %s" % (args.workers, need_trigger))
        out = http_json(webui + "/api/codex/retry-bulk", header=hdr, timeout=60,
                        payload={"account_ids": need_trigger, "workers": args.workers})
        if not out.get("ok"):
            log(f"FAIL retry-bulk 未启动: {str(out.get('error') or out)[:300]}")
            return 1
        log("已触发 %s（日志: 注册日志/codex-retry-<email>.log）" % out.get("batch_id"))
    elif all(accs[no]["codex"] == "success" for no in to_import):
        log("所有账号已有 Codex 授权，跳过补跑")

    # 2c) 流式轮询：谁补跑成功谁立即导入
    pending = {no for no in to_import if not accs[no].get("imported")}
    if pending:
        log("流式等待 Codex（谁成功谁立即导入）: %s"
            % " ".join("#%d" % n for n in sorted(pending)))
        deadline = time.time() + POLL_MAX_SECONDS
        while pending and time.time() < deadline:
            time.sleep(POLL_INTERVAL)
            fresh = resolve(args.project, set(pending))
            for no in sorted(pending):
                st = str((fresh.get(no) or {}).get("codex") or "")
                if st and st != accs[no]["codex"]:
                    log("Codex %s -> %s" % (accs[no]["email"], st))
                    accs[no]["codex"] = st
                if st == "success":
                    if not do_import(no):
                        failed.append(no)
                    accs[no]["imported"] = True
                    pending.discard(no)
                elif st in TERMINAL:
                    log(f"FAIL #{no} {accs[no]['email']} Codex 终态={st}，跳过导入")
                    failed.append(no)
                    pending.discard(no)
        for no in sorted(pending):
            log(f"FAIL #{no} 轮询超时（2h），Codex 状态={accs[no]['codex'] or '-'}")
            failed.append(no)

    # 3) sub2api 侧最终核验
    verified = True
    if sbase and stok:
        try:
            items = (http_json(sbase + "/api/v1/admin/accounts?page=1&page_size=200",
                               token=stok, timeout=30).get("data") or {}).get("items") or []
            by_name = {a.get("name"): a for a in items}
            log("sub2api 核验（账号总数 %d）:" % len(items))
            for no in to_import:
                name = "AG" + ("Z" if accs[no]["kind"] == "weekly" else "") + str(no) + "-Team1"
                a = by_name.get(name)
                if not a:
                    log(f"  MISS {name}")
                    verified = False
                    continue
                cred = a.get("credentials") or {}
                log("  %s id=%s status=%s priority=%s groups=%s plan=%s 模型数=%s"
                    % (name, a.get("id"), a.get("status"), a.get("priority"),
                       a.get("group_ids"), cred.get("plan_type"),
                       len(cred.get("model_mapping") or {})))
                if a.get("status") != "active":
                    verified = False
        except Exception as exc:  # noqa: BLE001 - 核验失败不推翻导入结果，但要报出来
            log(f"WARN sub2api 核验失败: {type(exc).__name__}: {exc}")
            verified = False

    if failed or not verified:
        log(f"FAIL 汇总: 导入/验证问题编号={sorted(set(failed))}")
        return 1
    log("ALL_OK %d 个编号导入完成并核验通过" % len(to_import))
    return 0


if __name__ == "__main__":
    sys.exit(main())
