# Extraction 补丁逐项验收与截图

## 结果

2026-10-29 13:44（香港时间）完整离线运行 181 项检查，全部通过；其中阶段交接和 section 对应专项场景 19 项。补充覆盖了两种修复接口，并将“缺少结果”用例改为真正调用 serializer 触发 ValueError，而非用统一磁盘异常代替。没有付费模型调用，也未修改任何正式评测成绩。

截图是本地浏览器对验收页的真实截屏，验收页由本次 JUnit、各用例记录的输出及真实 XLSX 回读自动生成；不是业务 Web UI 截图、人工填写的通过表或在线模型实测。图片输出结构是 stub，只验证上下文透传和格式保真导出，不验证 OCR。下游 Processing 验证的是实际适配器向其 Entry 传递 XLSX 路径，不宣称调用过其真实模型或已完成 Processing 求解。

## 逐项范围

| 项目 | 验证方式 |
| --- | --- |
| 业务说明及输出契约透传 | 真实 SDK 与 SQL，模拟模型响应；检查生成 prompt 和 enforce/observe 的真实结果 |
| 模型显式配置及默认兼容 | 检查实际 Entry 配置、缺省调用参数形状，不改变启发式默认值 |
| 图片/修复上下文 | 图片 agent 使用 stub，确认不走 SQL；legacy/evidence 修复均检查输入原问题和业务说明 |
| 文件发布失败 | 注入写入失败及实际缺少表格结果，检查失败状态、原取数状态、旧路径清除 |
| 图片 XLSX/CSV | 真实写入并 openpyxl 回读，确认 A1:B1 合并及单元格值；CSV 半写失败不暴露残片 |
| 下游回退 | 无配套 CSV 时，真实适配器向 Processing Entry 传入主 XLSX；Visualization 的路径选择也核对 |
| MCP 摘要 | 执行真实工具处理函数、模拟 SDK 注册器，检查返回状态和契约报告；未调用 Router 模型 |

## 证据位置

目录：`runs/extraction_acceptance_20261029_1342_r2`。

- `junit.xml`：181 项测试的原始结果、11 个参数化接口场景的实际输出属性。
- `evidence.json`：全部测试状态、7 个功能组到具体用例的映射、输出回执、工作簿哈希和回读内容。
- `fixtures/`：本次测试使用的合成输入及真实导出文件，不含 benchmark 数据。
- `01-overview.png`：7 组功能和完整回归结果。
- `02-contracts.png`：契约模式、保留重复行及错误处理。
- `03-artifacts.png`：实际工作簿内容、CSV 故障回退及 MCP 返回。

生成器：`experiments/build_extraction_acceptance_view.py`。页内 PASS 来自真实 JUnit 状态，不独立硬编码；生成时再次读取两个工作簿并核对与测试回执相同才输出页面。截图已逐张检查，无截断。

首次运行保留于相邻目录 `extraction_acceptance_20261029_1342/junit.xml`，因测试临时目录父目录未创建，113 项通过、68 项 setup error。修复验收命令的目录准备后完整重跑所有 181 项；没有只挑失败用例，也没有删除首次错误证据。

## 不能由这些截图证明的事项

不证明真实模型准确率提高、图片识别准确率、生产环境自动共享 20 次调用预算、完整 Typed Artifact Bus/V1-V3 集成或 GitHub 已推送。它们验证的是本次接口与发布补丁，不是新一轮正式 benchmark。
