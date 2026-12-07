# -*- coding: utf-8 -*-
"""AntBrowser(HK) 单步 CDP 探针 —— 每次调用只做一个动作。

手动驱动专用：不串联流程、不重试、不自动决策。每步由操作者看输出/
截图确认后再走下一步，避免整跑脚本反复试错把号风控。

用法（容器内）:
  python core/ant_cdp_tool.py pages
  python core/ant_cdp_tool.py new [url]
  python core/ant_cdp_tool.py goto <pageIdx> <url>
  python core/ant_cdp_tool.py shot <pageIdx> <name>
  python core/ant_cdp_tool.py text <pageIdx> [maxChars]     # 页面可见文本
  python core/ant_cdp_tool.py click <pageIdx> <css|text:文案>
  python core/ant_cdp_tool.py type <pageIdx> <css> <text>
  python core/ant_cdp_tool.py press <pageIdx> <key>
  python core/ant_cdp_tool.py eval <pageIdx> <js表达式>
  python core/ant_cdp_tool.py frames <pageIdx>
  python core/ant_cdp_tool.py wait <pageIdx> <ms>
"""
import sys
from pathlib import Path

sys.path.insert(0, "/app")
from playwright.sync_api import sync_playwright  # noqa: E402

import os

SHOT_DIR = Path(os.environ.get("ANT_SHOT_DIR") or "/app/logs/ant-manual")
SHOT_DIR.mkdir(parents=True, exist_ok=True)


def out(msg: str = "") -> None:
    print(msg, flush=True)


def main() -> int:
    args = sys.argv[1:]
    cmd, rest = args[0], args[1:]
    pw = sync_playwright().start()
    try:
        from core.ant_browser_client import AntBrowserClient, rewrite_cdp_url
        ant = AntBrowserClient()
        active = ant.request("GET", "/api/runtime/active") or {}
        cdp = rewrite_cdp_url(str(active.get("cdpUrl") or "").strip())
        if not cdp:
            out("NO_ACTIVE_INSTANCE")
            return 3
        browser = pw.chromium.connect_over_cdp(cdp, timeout=15000)
        ctx = browser.contexts[0] if browser.contexts else None
        if ctx is None:
            out("NO_CONTEXT")
            return 3

        def page_of(i: int):
            pages = [p for p in ctx.pages]
            return pages[i]

        if cmd == "pages":
            for i, p in enumerate(ctx.pages):
                out(f"[{i}] {p.url[:120]}")
            return 0
        if cmd == "new":
            p = ctx.new_page()
            if rest and rest[0]:
                p.goto(rest[0], wait_until="domcontentloaded", timeout=45000)
            out(f"NEW_PAGE_IDX {len(ctx.pages) - 1} url={p.url[:120]}")
            return 0

        p = page_of(int(rest[0]))
        a = rest[1:]

        def do_click(sel: str):
            if sel.startswith("text:"):
                loc = p.get_by_text(sel[5:], exact=False).first
            else:
                loc = p.locator(sel).first
            loc.click(timeout=8000, force=True)
            out(f"CLICKED {sel}")

        def do_type(sel: str, text: str):
            loc = p.locator(sel).first
            loc.fill("")
            loc.type(text, delay=45)
            out(f"TYPED {sel} len={len(text)}")

        if cmd == "seq":
            # 一次连接内串多条动作，避免连接间隙被 LaunchServer 清 active。
            # 语法: 动作;动作  每条: op:arg1|arg2
            # 敏感值: pwdfill 读 $PW，totpfill 读 $TOTP
            import os
            for step in [s for s in (a[0] if a else "").split(";") if s.strip()]:
                op, _, sargs = step.partition(":")
                sa = [x for x in sargs.split("|")] if sargs else []
                try:
                    if op == "goto":
                        p.goto(sa[0], wait_until="domcontentloaded", timeout=45000)
                        out(f"URL {p.url[:140]}")
                    elif op == "click":
                        do_click(sa[0])
                    elif op == "type":
                        do_type(sa[0], sa[1])
                    elif op == "pwdfill":
                        do_type(sa[0], os.environ.get("PW", ""))
                    elif op == "totpfill":
                        do_type(sa[0], os.environ.get("TOTP", ""))
                    elif op == "press":
                        p.keyboard.press(sa[0])
                        out(f"PRESSED {sa[0]}")
                    elif op == "wait":
                        p.wait_for_timeout(int(sa[0]))
                        out(f"WAITED {sa[0]}ms url={p.url[:110]}")
                    elif op == "eval":
                        out(str(p.evaluate(sargs))[:500])
                    elif op == "shot":
                        path = str(SHOT_DIR / f"{sa[0]}.png")
                        p.screenshot(path=path)
                        out(f"SHOT {path}")
                    elif op == "text":
                        n = int(sa[0]) if sa and sa[0].isdigit() else 800
                        out((p.inner_text("body") or "")[:n])
                    else:
                        out(f"UNKNOWN_OP {op}")
                except Exception as exc:  # noqa: BLE001 - 单步失败停在原地
                    out(f"STEP_FAIL {step[:60]} -> {type(exc).__name__}: {str(exc)[:120]}")
                    break
            return 0
        if cmd == "goto":
            p.goto(a[0], wait_until="domcontentloaded", timeout=45000)
            out(f"URL {p.url[:140]}")
        elif cmd == "shot":
            path = str(SHOT_DIR / f"{a[0]}.png")
            p.screenshot(path=path)
            out(f"SHOT {path}")
        elif cmd == "text":
            n = int(a[0]) if a and a[0].isdigit() else 1500
            out((p.inner_text("body") or "")[:n])
        elif cmd == "click":
            sel = a[0]
            if sel.startswith("text:"):
                loc = p.get_by_text(sel[5:], exact=False).first
            else:
                loc = p.locator(sel).first
            loc.click(timeout=8000, force=True)
            out(f"CLICKED {sel} url={p.url[:120]}")
        elif cmd == "type":
            loc = p.locator(a[0]).first
            loc.fill("")
            loc.type(a[1], delay=45)
            out(f"TYPED {a[0]} len={len(a[1])}")
        elif cmd == "press":
            p.keyboard.press(a[0])
            out(f"PRESSED {a[0]}")
        elif cmd == "eval":
            out(str(p.evaluate(a[0]))[:800])
        elif cmd == "frames":
            for f in p.frames:
                out(f"{f.url[:120]}")
        elif cmd == "wait":
            p.wait_for_timeout(int(a[0]))
            out(f"WAITED {a[0]}ms url={p.url[:120]}")
        else:
            out(f"UNKNOWN_CMD {cmd}")
            return 2
        return 0
    finally:
        pw.stop()


if __name__ == "__main__":
    sys.exit(main())
