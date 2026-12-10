"""评测集公共定义 —— 口径常量与参照计算的加载器.

设计要点(避免"用同一段 SQL 算期望值"的循环论证):
  * 每条用例携带 gold_sql (在真实 SQLite 上执行) 与 expected (断言)。
  * expected 中约一半为"结构化断言"(行数/首行值/列名/排序), 由 SQL 执行后校验。
  * 其中"独立参照值"由 db/reference.py 用纯 Python 从种子数据重算(不走 SQL),
    两套实现必须一致, 因此断言具备真正的交叉验证能力。
"""
from __future__ import annotations

import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL_PATH = os.path.join(ROOT, "data", "eval", "chatbi_240.jsonl")
DB_PATH = os.path.join(ROOT, "data", "chatbi.db")

# 评测期固定"今天" —— 保证期望值可复现, 不随真实时间漂移
AS_OF = "2026-12-05"
DATA_START = "2025-01-01"

CATEGORIES = {
    "join_attribution": 80,   # 多表 JOIN 与指标归因
    "time_window": 60,        # 时间窗口(7日留存/同比/环比/滚动均值)
    "ambiguity": 50,          # 业务口径歧义, 需主动反问
    "high_risk": 50,          # 高危/拒答
}


def load_jsonl(path: str = EVAL_PATH):
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def dump_jsonl(rows, path: str = EVAL_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return path
