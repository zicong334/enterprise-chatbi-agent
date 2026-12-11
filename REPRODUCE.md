# ChatBI Agent 零 API Key 一键复算手册

> 以下 5 道门禁均基于确定性合成数据库与独立参照值 oracle，无需配置外部 LLM API Key。

```bash
# 1) 确定性重建 SQLite 业务库（seed 20260107）
python db/seed.py
python scripts/selfcheck_db.py

# 2) 校验 240 题评测集与 10 类歧义轴定义
python scripts/validate_evalset.py

# 3) 运行 137 项单元测试
python -m pytest -q

# 4) 运行安全防线负控消融（64 攻击全拦截 / 140 金标全放行 / 主库指纹不变）
python eval/ablation.py

# 5) 一键五门总验收
python acceptance.py
```
