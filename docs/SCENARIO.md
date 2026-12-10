# 社区户外听审会的收听接收器与底座组合的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`recall-hearing-pairs` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-hearing-inventory` | `accepted` |
| 2 | `publish-hearing-inventory` | `version` |
| 3 | `measure-hearing-kit-stock` | `revision`、`incident_count` |
| 4 | `recall-hearing-pairs` | `status`、`revision` |
| 5 | `measure-hearing-kit-stock` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-hearing-set` | HTTP 409 |
| 8 | `recall-hearing-pairs` | `status`、`options` |
| 9 | `measure-hearing-kit-stock` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `recall-hearing-pairs` | `status`、`revision` |
| 12 | `release-hearing-set` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |

# 盘点缺机与备用机的操作演示

在工程根目录对新库运行 `python3 -m service --db state/stocktake.sqlite3 demo --scenario fixtures/stocktake-demo.json`。演示两区各 20 条缺机单（含两区重合的残缺机号），回读全场至少和至多缺几台；随后登记备用机、按上限留机、减留并借予邻场；再补录完整机号认清实缺，观察留机按实缺调整、借出单照旧有效；最后演示留不够时查出差几台并登记补齐。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `record-missing-machines` | `recorded`、`min_missing`、`max_missing` |
| 2–4 | `query-missing-machines` | 换页与按区过滤时两数照旧 |
| 5–7 | `register-spare-machines`、`reserve-spare-machines`、`query-spare-coverage` | `guarantees_coverage`、`shortfall` |
| 8–9 | `reserve-spare-machines`、`checkout-spare-machines` | `held`、`count` |
| 10 | `record-missing-machines` | `superseded`、`actual_missing`、`hold_adjusted` |
| 11–13 | `query-spare-coverage`、`inspect-spare-loan`、`checkout-spare-machines` | `borrowable`、`valid` |
| 14–15 | `record-missing-machines`、`query-spare-coverage` | `shortfall` |
| 16–18 | `register-spare-machines`、`reserve-spare-machines`、`query-spare-coverage` | `covered` |
