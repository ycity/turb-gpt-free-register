#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地驱动：把 remote_orchestrate.py 通过 ssh 投到生产服务器上执行。

用法（在本仓库任意位置都能跑，脚本按自身位置找远端文件）：
    python import_sub2.py 137-142 --dry-run
    python import_sub2.py 137-142
    python import_sub2.py --ssh 别名 137,139

除了 --ssh 之外的所有参数原样透传给远端编排脚本。
"""
import os
import subprocess
import sys

DEFAULT_SSH_HOST = "Isvoro-li-HKCN2-Std"


def main() -> int:
    args = sys.argv[1:]
    host = DEFAULT_SSH_HOST
    if "--ssh" in args:
        i = args.index("--ssh")
        if i + 1 >= len(args):
            print("--ssh 后面要跟 SSH 别名", file=sys.stderr)
            return 2
        host = args[i + 1]
        del args[i:i + 2]

    remote = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "remote_orchestrate.py")
    if not os.path.isfile(remote):
        print(f"找不到远端编排脚本: {remote}", file=sys.stderr)
        return 2

    # 远端命令只含数字/逗号/连字符/选项，无需引号转义
    cmd = ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
           host, "python3 - " + " ".join(args)]
    with open(remote, "rb") as f:
        rc = subprocess.call(cmd, stdin=f)
    if rc != 0:
        print(f"[驱动] 远端执行退出码 {rc}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
