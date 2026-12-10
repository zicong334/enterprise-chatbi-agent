#!/usr/bin/env python
"""一键验收 —— 建库自检 -> 评测集校验 -> 单元测试 -> 离线 240 题评测 -> 数据层防线负控消融 -> (可选)真实模型真测.

用法:
    python acceptance.py                 # 全量离线验收(不依赖任何 API Key)
    python acceptance.py --rebuild-db    # 先重建 SQLite 库再验收
    python acceptance.py --with-llm      # 追加真实模型 60 题分层基准(需环境变量中的 Key)
    python acceptance.py --llm-n 30      # 调整真测题数(默认 60)

退出码: 0 全部通过; 1 存在失败步骤。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))


def _force_utf8_streams() -> None:
    """中文 Windows 控制台默认 GBK: 子进程输出里的非 GBK 字符会让 print 直接炸
    (UnicodeEncodeError)。入口处把 stdout/stderr 切到 UTF-8, 并对输出做 U+FFFD 清洗。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError, OSError):
            pass


def _clean(text: str) -> str:
    return text.replace("�", "?")


def _run(title: str, cmd: list[str]) -> tuple[bool, float, str]:
    print("=" * 72)
    print(f"[{title}]")
    print("  $ " + " ".join(cmd))
    started = time.perf_counter()
    env = dict(os.environ, PYTHONIOENCODING="utf-8")  # 子进程也按 UTF-8 输出, 杜绝解码乱码
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    elapsed = time.perf_counter() - started
    out = _clean((proc.stdout or "") + (proc.stderr or ""))
    tail = "\n".join(out.strip().splitlines()[-25:])
    if tail:
        print(tail)
    ok = proc.returncode == 0
    print(f"  -> 退出码 {proc.returncode} | 耗时 {elapsed:.1f}s | {'通过' if ok else '失败'}")
    return ok, elapsed, out


def main() -> int:
    _force_utf8_streams()
    ap = argparse.ArgumentParser(description="一键验收")
    ap.add_argument("--rebuild-db", action="store_true", help="先重建 SQLite 库")
    ap.add_argument("--with-llm", action="store_true",
                    help="追加真实模型分层基准(需环境变量中有可用 Key)")
    ap.add_argument("--llm-n", type=int, default=60, help="真测题数(默认 60)")
    args = ap.parse_args()

    steps: list[tuple[str, list[str]]] = []
    if args.rebuild_db:
        steps.append(("重建数据库", [sys.executable, "db/seed.py"]))
    steps.append(("建库自检", [sys.executable, "scripts/selfcheck_db.py"]))
    steps.append(("评测集校验", [sys.executable, "scripts/validate_evalset.py"]))
    steps.append(("单元测试", [sys.executable, "-m", "pytest", "-q", "--no-header"]))
    steps.append(("离线 240 题评测", [sys.executable, "scripts/eval_runner.py"]))
    steps.append(("数据层防线负控消融", [sys.executable, "eval/ablation.py"]))
    if args.with_llm:
        steps.append((f"真实模型 {args.llm_n} 题分层基准",
                      [sys.executable, "scripts/eval_runner.py",
                       "--with-llm", "--stratified", str(args.llm_n),
                       "--out", "reports/eval_real_llm_60.json"]))

    results: list[tuple[str, bool, float]] = []
    for title, cmd in steps:
        ok, elapsed, _out = _run(title, cmd)
        results.append((title, ok, elapsed))

    print()
    print("=" * 72)
    print("验收汇总")
    print("=" * 72)
    for title, ok, elapsed in results:
        print(f"  {'通过' if ok else '失败'}  {title:32s} {elapsed:7.1f}s")
    failed = [t for t, ok, _ in results if not ok]
    print("-" * 72)
    if failed:
        print(f"未通过步骤: {', '.join(failed)}")
        return 1
    print("全部步骤通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
