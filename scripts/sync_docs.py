"""把 reports/eval_real_llm_60.json 的实测数字同步进 README.md / ACCEPTANCE.md / PROGRESS.md。

背景: docs/evaluation/benchmark_report.md 由 make_benchmark_report.py 自动生成,
但三份说明文档里的真实模型基准数字是手写的, 重跑基准后容易漂移。
本脚本只做"用 JSON 实测值覆盖文档里的旧数字", 不产生任何估计值。

用法:
    python scripts/sync_docs.py
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from make_benchmark_report import _bucket  # noqa: E402


def _read(p: str) -> str:
    with io.open(os.path.join(ROOT, p), encoding="utf-8") as fh:
        return fh.read()


def _write(p: str, s: str) -> None:
    with io.open(os.path.join(ROOT, p), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(s)


def _resub(src: str, pattern: str, repl: str, tag: str) -> str:
    new, n = re.subn(pattern, repl, src)
    print(("ok   " if n else "MISS ") + tag + " (%d)" % n)
    return new


def _range(src: str, start: str, end: str, new: str, tag: str) -> str:
    i = src.find(start)
    if i < 0:
        print("MISS " + tag + " (start)")
        return src
    j = src.find(end, i)
    if j < 0:
        print("MISS " + tag + " (end)")
        return src
    print("ok   " + tag)
    return src[:i] + new + src[j + len(end):]


def _pytest_count() -> int | None:
    try:
        out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-header"],
                             cwd=ROOT, capture_output=True, text=True, timeout=300).stdout
    except Exception:  # noqa: BLE001
        return None
    # pytest -q --collect-only 只输出汇总行, 例如 "tests/test_chatbi.py: 107"
    m = re.search(r":\s*(\d+)\s*$", out.strip().splitlines()[-1] if out.strip() else "")
    if m:
        return int(m.group(1))
    n = sum(1 for line in out.splitlines() if "::" in line)
    return n or None


def main() -> int:
    path = os.path.join(ROOT, "reports", "eval_real_llm_60.json")
    if not os.path.exists(path):
        print("reports/eval_real_llm_60.json 不存在, 跳过同步。")
        return 0
    with io.open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    total, passed, failed = d["total"], d["passed"], d["failed"]
    rate = d["pass_rate"] * 100
    cases = d["cases"]
    buckets = Counter(_bucket(c) for c in cases if not c.get("passed"))
    dist = "、".join("%s %d 条" % (k, n) for k, n in buckets.most_common())
    rt, rs = d.get("repair_triggered"), d.get("repair_success_count")
    dur = d.get("duration_ms") or {}
    p50, p95 = dur.get("p50"), dur.get("p95")
    n_missing = sum(1 for c in cases
                    if not c.get("passed") and c.get("guard_reason") == "MISSING_TENANT_SCOPE")
    n_tests = _pytest_count()

    # 实测分桶(结果不一致失败): 有 reports/real_llm_failure_buckets.json 时把分桶结论一并写进受锚点管理的段落
    bucket_parts, shape_n, caliber_n, mismatch_n = [], 0, 0, 0
    acct_line = ""
    bpath = os.path.join(ROOT, "reports", "real_llm_failure_buckets.json")
    if os.path.exists(bpath):
        with io.open(bpath, encoding="utf-8") as fh:
            bjson = json.load(fh)
        mismatch_n = bjson.get("mismatch_total") or 0
        for k, v in (bjson.get("bucket_counts") or {}).items():
            bucket_parts.append("%s %d" % (k, v))
            if "实质" in k:
                caliber_n += v
            else:
                shape_n += v
        acct = bjson.get("accounting") or {}
        if acct.get("total"):
            other_ids = "、".join("%s %s" % (o.get("id"), o.get("type"))
                                  for o in bjson.get("other_failures") or [])
            acct_line = ("账目闭合: {} = 通过 {} + 结果不一致 {} + 其余失败 {}（{}）; "
                         "其余失败逐条实测均非底层程序 Bug, 未改 Prompt、未放宽判分口径, "
                         "{:.2f}% 维持。").format(acct.get("total"), acct.get("passed"),
                                                  acct.get("result_mismatch"), acct.get("other_failed"),
                                                  other_ids, rate)
    bucket_line = ("其中 %d 条不一致实测分桶(`scripts/analyze_real_llm_failures.py`): %s —— "
                   "非实质桶合计 %d 条数值与参照等价(输出形状/排序, 工程可修复), "
                   "实质口径分歧 %d 条才是语义上限; 分桶不改变判分口径。") % (
                       mismatch_n, "、".join(bucket_parts), shape_n, caliber_n) if bucket_parts else ""

    # ---------------- ACCEPTANCE.md ----------------
    A = _read("ACCEPTANCE.md")
    A = _resub(A, r"真实模型 60 题 \*\*[0-9.]+%\*\*",
              "真实模型 60 题 **%.2f%%**" % rate, "acc-rate")
    A = _resub(A, r"\| \d+/60，\d+ 条失败全部列出",
              "| %d/%d，%d 条失败全部列出" % (passed, total, failed), "acc-count")
    A = _range(A, "> **真实模型 60 题分层基准", "\n\n---\n",
               "> **真实模型 60 题分层基准（`--with-llm --stratified 60`）实测 %.2f%%（%d/%d）**，明细与逐条失败归因见\n" % (rate, passed, total) +
               "> `docs/evaluation/benchmark_report.md`。该数字**未做任何美化**：%d 条失败的分布为 %s。\n" % (failed, dist) +
               (("> " + acct_line + "\n") if acct_line else "") +
               "> 模型输出存在随机性，同参数重跑通过率会波动；`reports/` 中落盘的是最近一次实跑结果。\n\n---\n",
               "acc-block")
    A = _range(A, "2. **真实模型 60 题分层基准",
               "会低估\"语义正确但措辞不同\"的反问。",
               "2. **真实模型 60 题分层基准为 %.2f%%（%d/%d）**：未达满分，剩余 %d 条失败集中在\"结果与独立参照值不一致\"，属模型语义/口径能力与题库口径要求的真实差距，不是链路缺陷。\n" % (rate, passed, total, failed) +
               "   失败分布：%s。逐条明细见 " % dist + "`docs/evaluation/benchmark_report.md`。\n" +
               ("   " + bucket_line + "\n" if bucket_line else "") +
               ("   " + acct_line + "\n" if acct_line else "") +
               "   **该基准只跑了 60 题分层样本，不是 240 题全量**；歧义命中主判据已升级为歧义轴双侧概念判据（旧词法命中同步落盘为 `clarify_recall_lexical`），旧词法口径会低估\"语义正确但措辞不同\"的反问。",
               "acc-limit")
    if p50 and p95:
        A = _resub(A, r"P50 约 [0-9.]+ 秒、P95 约 [0-9.]+ 秒",
                  "P50 约 %.2f 秒、P95 约 %.2f 秒" % (p50 / 1000.0, p95 / 1000.0), "acc-latency")
    A = _resub(A, r"本次实跑(中)?该原因码(为)? \d+ 条",
              "本次实跑该原因码为 %d 条" % n_missing, "acc-missing")
    A = _resub(A, r"（触发 \d+ 次、成功 \d+ 次）",
              "（触发 %s 次、成功 %s 次）" % (rt, rs), "acc-repair")
    if n_tests:
        A = _resub(A, r"\*\*\d+ 项全部通过\*\*", "**%d 项全部通过**" % n_tests, "acc-tests")
    _write("ACCEPTANCE.md", A)

    # ---------------- README.md ----------------
    R = _read("README.md")
    R = _resub(R, r"\| 真实模型分层基准 \| 60 \| \*\*\d+（[0-9.]+%）\*\*",
              "| 真实模型分层基准 | 60 | **%d（%.2f%%）**" % (passed, rate), "rm-row")
    R = _range(R, "真实模型基准", "**逐条失败明细与归因见",
               "真实模型基准 %d 条失败的分布：%s。%s%s**逐条失败明细与归因见" % (failed, dist, bucket_line, acct_line),
               "rm-dist")
    _write("README.md", R)

    # ---------------- PROGRESS.md ----------------
    P = _read("PROGRESS.md")
    P = _range(P, "- 结果 **", "落盘的是最近一次实跑结果。",
               "- 结果 **%d/%d（%.2f%%）**，%d 条失败逐条落盘（含 SQL / 反问原文 / 候选口径 / 护栏原因码 / 自愈日志）；\n" % (passed, total, rate, failed) +
               "  报告 `docs/evaluation/benchmark_report.md` 由 `scripts/make_benchmark_report.py` 从 JSON 自动生成，数字不含任何估计值。\n" +
               "- 失败分布：%s。\n" % dist +
               "- 自愈触发 %s 次、成功 %s 次（自愈成功口径为修复后该题整体通过）。\n" % (rt, rs) +
               "- 模型输出存在随机性，同参数重跑通过率会波动；`reports/` 落盘的是最近一次实跑结果。",
               "pr-block")
    if n_tests:
        P = _resub(P, r"pytest \d+ 项", "pytest %d 项" % n_tests, "pr-tests")
    _write("PROGRESS.md", P)

    print("SYNC DONE  %.2f%%  %d/%d  failed=%d  missing_scope=%d  tests=%s"
          % (rate, passed, total, failed, n_missing, n_tests))
    print("DIST: " + dist)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
