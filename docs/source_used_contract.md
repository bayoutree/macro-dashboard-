# source_used 契约 v1（2026-12-03）

**目的**：任何一次采集/自算，都必须能回答「这个值是谁给的、走没走备源」。禁止静默兜底——回退必须在数据里留痕。

## 1. 字段

写入指标节点（即 `value_path` 的父节点）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `source_used` | 是 | 实际产出该值的源标识，如 `FRED DGS3MO`、`akshare:index_option_50etf_qvix`、`selfcalc:atm_iv` |
| `source_fallback` | 走备源/降级时必填 | `true` |
| `source_primary_failed` | `source_fallback=true` 时必填 | 主源失败原因，如 `source stale: k.csv 末行空值` |
| `source_stamped_at` | 建议 | `YYYY-MM-DD HH:MM:SS` |
| `source_used_origin` | 仅回填时 | `backfill-YYYY-MM-DD`，标记历史补写，采集脚本下次运行应覆盖 |

禁止值：空串、`unknown`、`auto`、`none`、`null`。

## 2. 登记真源

`data/source_registry.json`（由 `tools/healthcheck/gen_source_registry.py` 从方案 v1.1 三元组生成）。
每个 active 非 mirror 指标必须有 primary/backup/degrade。**改源先改 registry**，否则校验器判 FAIL。

## 3. 运行期写法

```python
from source_used import stamp
stamp(node, "FRED CPIAUCSL")                                     # 主源成功
stamp(node, "selfcalc:atm_iv", primary="optbbs k.csv",
      reason="source stale: k.csv 末行空值")                       # 备源/降级，自动打 fallback 标记
```

## 4. 校验

```bash
python3 tools/healthcheck/source_used_audit.py            # A 登记完整性 / B 字段存在性 / C 回退留痕
python3 tools/healthcheck/source_used_audit.py --backfill # 首日补写（只补缺失，不覆盖已有、不修非法值）
```

- 退出码 0 = 全通过；1 = 有 FAIL（缺字段/非法值/不在登记集合/静默兜底）。
- 校验器不自动修非法值：非法值必须由人判断真实源后手工修正，避免"校验器替数据撒谎"。

## 5. 边界

- 通配路径（分组条目、`*`）与标量根路径无法定位节点，校验器记 WARN 而非 FAIL；这类指标靠 L3 呈现断言兜底。
- 历史点（history 数组元素）不逐点要求 source_used，只在节点级留当前源；逐点溯源留给 12 个月回归报告。
