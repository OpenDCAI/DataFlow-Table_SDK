# A-04 Runtime Hygiene 软补丁清理

- 日期：2026-07-20
- 工作区：`exp/a04-hygiene-soft-patch-cleanup`
- 范围：只处理 active runtime hygiene 中依赖具体列名、领域词或固定 workbook 布局的语义 mutation
- 边界：未修改 A-01 workbook acceptance、public profile、optimizer、finalizer、benchmark scorer

## 结论

本轮切断了三组会主动改写模型脚本的历史规则：

1. workbook interval 规则不再把 blank upper bound 改成正无穷，也不再假设 key/start 位于 B/C 列。
2. `group_count` 不再触发 groupby grain、payload、列顺序或去重改写。
3. `violation_severity` / `_severity_rank` 不再触发排序方向改写。

同一 hygiene 分片中残留的 price、building、geographic、school、hair 等领域函数、helper 和注册引用已经完整删除，避免后续误接回 active runtime。通用 AST 检测、公开契约检查和确定性的语法修复保持原状。

## 修改明细

### 1. Interval blank upper bound

- 从 `review_generated_script` 删除 `workbook_interval_lookup_skips_blank_upper_bound` detector。
- 从 `_apply_safe_patches` 删除对应 patch 分支。
- 删除 blank-to-infinity、固定 B/C 列和 next-start-minus-one helper。
- 结果：blank 保持公开输入中的原始语义。是否表示 open interval 只能由 task IR/public workbook evidence 明确表达，hygiene 不再猜测。

### 2. Literal `group_count` rewrites

- 从默认 hygiene memory registry 删除 `groupby_count_preserve_later_columns`。
- 从 runtime review 删除三个 count detector 的注册。
- 删除四个会重写 groupby、dedup、payload aggregation 和列序的 patcher。
- 历史 detector/helper 定义及其注册引用已删除，不会因字面列名重新生效。
- 通用 multi-metric groupby AST 解析保留，只移除了其中的 `group_count` 特例。

### 3. Severity sort rewrite

- 删除 `violation_severity` / `_severity_rank` 专用 detector。
- 删除对应 sort-direction patcher 和 `_apply_safe_patches` 分支。
- categorical rank 的方向应由通用 operation plan/ordering contract 校验，hygiene 不再认识领域字段。

### 4. 领域专用残留

以下规则的 detector、patcher、专用 helper 和注册引用已从 runtime hygiene 源码完整删除：

- `price_category` / `avg_price` append 派生列补写
- `Year.Built` / `neighborhood_priority` 顺序重写
- latitude / longitude 固定投影和 `_loc_seq` 改写
- school characteristic `_char_seq` 改写
- hair category whitelist 改写
- `total_cost` / `price_usd` / `operating_cost` 固定公式改写
- `aquired` / `acquired` 单词专用分支

原 `code_003_patch_workbook_interval_lookup_blank_upper_bound.py` 与 `code_004_pivot_hair_reference_whitelist_vars.py` 也已重命名为通用分片名称，文件路径不再保留历史任务语义。

这些规则没有替换成新的列名 matcher，也没有读取 Gold、Expected、template value、evaluator 结果或 task id。

## 保留的通用能力

- Python 语法和 import 修复，例如无效的 `openpyxl.styles.copy` import。
- pandas/openpyxl API 兼容性修复。
- 基于 AST 和公开 task contract 的 join、projection、split、pivot、dtype、formula-preservation 检查。
- 通用 detector 可以报告语义风险；本轮没有扩大自动 mutation 范围。

## 回归测试

新增 `tests/test_hygiene_soft_patch_cleanup.py`，覆盖：

- blank interval 不会被解释为 infinity。
- severity 字面字段不会改变 sort direction。
- historical domain/layout 字段不会触发 hygiene mutation。
- 通用 openpyxl import 修复仍会执行。
- runtime hygiene 源码及分片文件名不再包含被删除的专用符号和领域 token。

原有 `group_count` 测试调整为 no-mutation 断言，同时保留 feature-column 正例。

聚焦回归：

```text
26 passed
10 passed, 112 deselected
compileall passed
git diff --check passed
```

补充运行完整 `test_semantic_risk_input_payload_leak.py`：`121 passed, 1 failed`。失败用例为既有 `split_created_columns_not_appended_after_prior_columns` 断言；本 patch 未修改 `semantic_risk.py`，失败测试所在段也没有变更。A-04 聚焦用例及全部 hygiene 选择用例均通过。

## 合并注意点

- 本工作区没有执行 `git add`、`git commit` 或 `git merge`。
- 合并时应只取本报告列出的 hygiene、memory 和 test 文件。
- A-01 已在主分支落地，本 patch 不应覆盖或扩大其 workbook write set。
