# Extraction 阶段交接轻量补齐

## 范围

针对论文实现核对发现的接口缺口，补齐 stage 到 SDK 的透传、图片分支上下文和文件发布状态。不改变 SQL 生成策略、不启用 52 分启发式配置、不增加模型调用或自动重试、不修改评测冻结快照。本改动尚未提交或推送；不能将既有分数改称采用了本次新接口补丁的成绩。

## 已补齐

1. `run_extraction_stage` 接收并原样透传显式 `semantic_context`、`output_contract`、`output_contract_mode`。不从全局上下文猜测合同、不自动生成唯一性或非空要求。省略这些参数时，SDK 调用形状与原有默认一致。
2. 新增显式 `fast_model_name` 阶段参数，可与 `model_name` 一起指定以避免 fast/SDK 模型配置混淆。省略时不改变原模型解析规则，也不宣称图片视觉模型因此必然相同。
3. 图片分支和 legacy 修复路径也传递 `semantic_context`。不新增模型、工具动作或视觉调用。
4. `extraction_success` 表示模块接受结果与否；`publication.status` 表示 published、failed 或 not_attempted。文件写入失败时 stage `success=False`、`error_type=artifact_publication_failed`，保留完整模块结果，不再把无文件的交付报告为成功。
5. 图片结果只有 `structured_table` 也会进入 serializer，主文件为 XLSX；兼容字段 `extracted_csv` 只指向实际 CSV，不再用它指代 XLSX。新增 `extracted_artifact` 指向主文件。CSV 不可用时，Processing 和 Visualization 可回退到该主 XLSX。
6. 图片配套 CSV 先写临时文件再原子替换，写到一半失败不暴露为正式 CSV；主 XLSX 成功仍可独立交付。新阶段尝试清除旧的 extraction 快捷路径，失败不再留下上一题的路径作为当前输出。历史文件不删除。
7. MCP 的阶段摘要传播发布状态、主文件路径、模块成功状态和输出契约报告，Router 能看见相关失败，而不是只有底层日志。

此处 published 仅指成功生成文件，不等于 VERIFIED，不代替 V1-V3 或全局产物总线。

## 使用示例

以下是 stage inputs，不包含凭据；端点与凭据沿用已有配置。

```python
inputs = {
    "question": "Return every customer and their original display name",
    "datasource_specs": sources,
    "required_columns": ["customer_id", "display_name"],
    "semantic_context": "One row per customer; use the original display name.",
    "output_contract": {
        "not_null": ["customer_id"],
        "unique": [["customer_id"]],
    },
    "output_contract_mode": "enforce",
    "model_name": configured_model,
    "fast_model_name": configured_model,
}
```

只声明业务真实要求的约束。合法空结果、NULL 或重复不能为了通过检查被擅自删除。observe 模式保留违例结果并可发布，同时传播违例报告；enforce 模式拒绝违例或无法验证的结果，不自动再调用模型。图像未产出可检查的完整 query_result_data 时，显式契约可能 unverified，不能伪造通过。

## 保留的边界

- 共享 20 次实际模型调用预算仍属于评测 harness，不是本次新增的生产默认。
- 契约失败后的自动修复需要统一预算和停止语义，本次不添加，避免隐式增加时间与费用。
- 图像路径透传业务说明不证明真实图像识别准确率提高，也不保证任意图像/数据库混合查询受支持。
- 不宣称完成 Typed Artifact Bus、标准化全量溯源或 V1-V3 集成。
- 这些改动是运行可靠性与接口补齐，不是新的准确率或延迟实验结果。

## 验证

新增 `test_extraction_stage_handoff.py`，并更新原 `test_paper_section_audit.py` 的文件发布失败预期。两文件 18 项检查通过，覆盖真实 SDK/SQL 与 CSV 路径、显式合同/说明/模型透传、默认调用兼容、XLSX 合并单元格、配套 CSV 半写失败、主 XLSX 下游消费、旧路径清理，以及真实 MCP 包装器的状态传播。模型输出模拟且禁止网络调用。

加入现有输出契约、通用能力、快速修复、轻量执行、修复关联安全及原生执行预算/作用域检查后，共 180 项通过，JUnit 记录为 `docs/evidence/extraction_stage_handoff_tests_20261029.xml`。`git diff --check` 通过；原文件中的 LaTeX 经本地 pdflatex 编译通过。BIRD 的 140 个冻结源文件及 15 个 runtime 文件哈希均未变化。

旧的 `extraction_version_section_audit_20261029.md` 保留为补丁前审计快照；其中透传与文件发布问题由本文件所述改动更新。论文 section 已就地同步，统一预算及全局验证的限制仍保留。
