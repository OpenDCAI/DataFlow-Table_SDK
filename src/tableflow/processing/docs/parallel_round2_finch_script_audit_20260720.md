# Finch baseline 工作簿脚本审计（2026-07-20）

## 审计范围

- 轨迹目录：`processing_sdk_cc/runs/parallel_round1_baseline_finch141_20260720/finch`
- 最终状态：141 个任务均已写出顶层 `benchmark_smoke_row.json` 和全量 summary。
- 已检查 423 份生成脚本，包含首次生成、repair 版本和 hygiene 版本。
- 运行时判断只使用公开任务文本、输入工作簿和生成脚本 AST。
- `gt.xlsx` 只用于运行结束后的差异确认，没有进入 prompt、validator、repair 或脚本生成路径。

## 高置信反模式

### 1. `data_only=True` workbook 被直接保存

在 45 份脚本、14 个任务中出现：`T004`、`T046`、`T051`、`T076`、`T079`、`T080`、`T105`、`T130`、`T135`、`T136`、`T137`、`T153`、`T156`、`T166`。

这类脚本把公式缓存视图当作可编辑 workbook，随后调用同一对象的 `save()`。保存后，原有公式会被缓存值替换。`T080` 的输出同时出现 2,347 处值差异和 2,043 处样式差异，是该模式造成大范围 workbook 损坏的直接样例。

该问题已由已有的 `data_only_workbook_saved` AST guard 覆盖。正确路径是使用 `data_only=False` 的对象进行编辑；如需读取缓存值，另开一个只读对象，且绝不保存它。

### 2. 清空既有 worksheet 后按值重写

在 17 份脚本、5 个任务中出现：`T037`、`T061`、`T098`、`T133`、`T169`。共同结构如下：

```python
wb = load_workbook(input_path)
ws = wb[existing_sheet]
ws.delete_rows(1, ws.max_row)
# 或 delete_cols(1, ws.max_column)
ws.append(...)
wb.save(output_path)
```

该写法会把局部编辑扩大为整张 sheet 的重建。公式、样式、合并区域、数据验证、表对象、图表和行列元数据都可能丢失。

离线后验差异如下。数字顺序为值、样式、结构差异；`raw` 是原始 workbook 对 gold 的差异，`output` 是生成结果对 gold 的差异。

| 任务 | 公开目标摘要 | raw | output | 后果 |
| --- | --- | ---: | ---: | --- |
| T061 | 创建 Ctrl+T 表并按红色高亮筛选 | 2002 / 2463 / 1 | 1769 / 2754 / 1 | 值有改善，额外破坏 291 处样式；筛选被实现成删行重写 |
| T098 | 补排名公式并写入 Sheet2 | 15180 / 141708 / 1 | 25301 / 151830 / 0 | 结构改善，新增 10,121 处值差异和 10,122 处样式差异 |
| T133 | 更新 overview 的指定区域并插入一行 | 1247 / 33852 / 1 | 1352 / 33852 / 1 | 整表重写后值差异增加 105 |
| T169 | 在相邻表之间插入空行 | 801 / 26024 / 0 | 1321 / 30610 / 0 | 值差异增加 520，样式差异增加 4,586 |
| T037 | 完成 Exposure Table | 无输出 | 无输出 | 两轮脚本都包含整表清空；执行未产出 workbook |

本轮新增 `existing_worksheet_full_clear_before_rewrite` guard。它只在以下条件同时成立时阻断：

1. workbook 来源于 `load_workbook(...)`；
2. worksheet 来源于该 workbook 的既有 sheet 下标访问；
3. 从第 1 行或列删除到同一 worksheet 的 `max_row` 或 `max_column`；
4. 删除后又向同一 worksheet 写单元格或追加行。

pre-execution guard 同时接收公开任务文本、tabular IR 和 workbook task contract。公开上下文明确声明 `global_workbook` 时允许全 workbook 重建；声明 `global_sheets` 时，只有 scope 中绑定的目标 sheet 与脚本 AST 提取出的 sheet 名一致才允许整页重建。笼统的 whole-sheet 措辞、目标页不匹配和普通局部任务继续阻断。`data_only=True` workbook 被保存仍然独立阻断，不受 mutation scope 豁免。

定向删除、只清除且不重建、新创建的结果 sheet 均不会触发。repair 提示要求模型绑定目标区域，只插入或删除明确要求的行列，并保留目标外结构。

最终历史脚本重放命中 13 份脚本、4 个任务：`T037`、`T061`、`T098`、`T169`。`T133` 的 helper 同时包含“取得既有 sheet”和“sheet 不存在时新建”两个分支，删除操作位于分支之后。当前 guard 调用点没有输入 workbook 的 sheet 存在性证据，AST 无法证明删除一定作用于旧页，因此不阻断该脚本。public workbook profile 后续可以为这类分支补充条件证据。

## 已记录、暂不加 guard 的模式

### 删除并重建同名 sheet

29 份脚本、10 个任务出现 `wb.remove(existing_sheet)` 后 `wb.create_sheet(...)`；另有 `T080` 使用 `del wb[...]` 后重建。后验结果确认 `T131`、`T154`、`T068` 等任务发生明显的值、样式或结构回退。

这组 AST 同时覆盖合法的幂等分支，例如任务明确要求新建 `Report`、`Transfer` 或图表 sheet，脚本只在同名结果页已存在时替换。当前 scope gate 已获得公开任务上下文，但还没有输入 workbook 中“同名目标页原本是否存在”的确定证据，直接阻断仍会产生误报。本轮只把该模式写入审计，后续应由 public workbook profile 补充 sheet 存在性，再做条件化约束。

### pandas 重建 workbook

多条脚本使用 `read_excel()` 提取值后通过 `ExcelWriter` 或 DataFrame 写回。单凭调用名称无法判断是否先复制源 workbook、是否只创建新结果页，也无法区分 CSV 产出。该模式继续交给 workbook preservation evidence 和 target-region profile 检查，不增加静态黑名单。

## 验证

- 新增测试：`tests/test_finch_general_script_guard.py`
- 覆盖整行清空、整列清空、定向删行、新建 sheet、只清空不重写、task/IR/contract scope、sheet 绑定和 data-only 隔离。
- 与已有 formula-preservation guard 联合运行：`15 passed`。
- 对 baseline 423 份历史脚本重放：新 guard 命中 13 份脚本、4 个任务；已有 data-only guard 命中 45 份脚本、14 个任务。
- `git diff --check` 通过。

## 结论

本轮代码增加一个由公开脚本 AST 识别、由公开 mutation scope 授权的通用阻断规则。任务 ID、领域列名、gold 值、Expected/template sheet 和 evaluator 结果均未进入运行时逻辑。删除并重建 sheet、pandas workbook 重建等风险先保留为审计项，等待 public profile 提供足够证据后再做条件化处理。
