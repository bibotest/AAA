#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键部署脚本：安装趋势模型验证实验室（sync_etf_and_minutes.py + trend_model_lab.py）
- 仅新增 2 个独立研究/同步脚本，不修改任何现有盘中/盘后生产策略文件
- 自动执行 SHA256 校验与 Python 语法编译检查
- 自动提交并推送到 Git dev 分支（可加 --no-git 跳过 Git 操作）

用法（在 D:\PyProject\AAA 目录执行）：
    python install_trend_lab.py
"""
import argparse
import base64
import gzip
import hashlib
import py_compile
import subprocess
import sys
from pathlib import Path

FILES = {'sync_etf_and_minutes.py': {'sha256': 'fbc00650260b96dbc28038930056df54d84c4cd2f728ecdfacc3865943371fbc', 'size': 10247, 'b64': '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'}, 'trend_model_lab.py': {'sha256': '3c9a24b8d23665fd0b00a35a06408d6c8597f5d15f88fb49771d65080d2999d5', 'size': 13899, 'b64': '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'}}


def run_cmd(cmd, cwd):
    print(f"$ {' '.join(cmd)}")
    res = subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True)
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip())
    return res.returncode


def main():
    parser = argparse.ArgumentParser(description="安装 ETF/分钟线同步脚本与四模型验证实验室")
    parser.add_argument("--target", default=".", help="目标项目目录（默认当前目录）")
    parser.add_argument("--no-git", action="store_true", help="跳过 git commit/push")
    args = parser.parse_args()

    target = Path(args.target).resolve()
    target.mkdir(parents=True, exist_ok=True)
    print(f"[1/3] 部署目标目录: {target}")

    for fname, meta in FILES.items():
        raw = gzip.decompress(base64.b64decode(meta["b64"]))
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != meta["sha256"]:
            raise RuntimeError(f"SHA256 校验失败: {fname} ({actual_sha} != {meta['sha256']})")
        dest = target / fname
        dest.write_bytes(raw)
        py_compile.compile(str(dest), doraise=True)
        print(f"  OK  {fname} ({len(raw)} bytes, sha256={actual_sha[:12]}...)")

    print("[2/3] 文件校验与语法编译全部通过。")

    if args.no_git:
        print("[3/3] 已指定 --no-git，跳过 Git 提交。")
        return

    if not (target / ".git").exists():
        print("[3/3] 未检测到 .git 目录，跳过 Git 提交。")
        return

    print("[3/3] 正在提交并推送至 dev 分支...")
    rc = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], target)
    if rc == 0:
        run_cmd(["git", "checkout", "-B", "dev"], target)
        run_cmd(["git", "add"] + list(FILES.keys()), target)
        status = subprocess.run(
            ["git", "diff", "--cached", "--quiet"], cwd=str(target)
        ).returncode
        if status == 0:
            print("  工作区无新增变更，跳过 commit。")
        else:
            commit_rc = run_cmd(
                ["git", "commit", "-m", "feat(trend-lab): add ETF/minute sync and 4-model benchmark lab"],
                target,
            )
            if commit_rc == 0:
                run_cmd(["git", "push", "-u", "origin", "dev"], target)
    print("\n部署完成！接下来请按顺序执行：")
    print("  1. python sync_etf_and_minutes.py")
    print("  2. python trend_model_lab.py")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"部署失败: {exc}", file=sys.stderr)
        sys.exit(1)
