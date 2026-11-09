# Extraction 冻结候选：最终验收记录

日期：2026-11-09（香港时间）。**先完成本地验收，再按用户批准提交审阅分支；模型调用 0 次，不自动合并主分支。**

## 交付物

- [架构、模块适配与复现指南](extraction_freeze_review.md)：建议先审阅这份文件，尤其第 3 节适配矩阵和第 5 节剩余公开化工作。
- [已验收 v4 包文件清单](../packages/tableflow-bench/extraction/evaluation_artifacts/freeze_review_20261109/freeze_inventory_v4.json)：646 个文件，原本地包 2,064,648 bytes；ZIP 不重复提交 Git。
- [安装、smoke 与完整回归的脱敏摘要](../packages/tableflow-bench/extraction/evaluation_artifacts/freeze_review_20261109/acceptance_summary.json)：只含检查名、返回码、测试数量和跳过原因；原安装日志保留本地。

v4 是本次验证的代码包。v1–v3 是本地中间产物，不上传。此次 Git 提交另含仓库导航、脱敏验收材料和结果报告；v4 哈希对应已测 ZIP，不冒充新增文档后的 Git tree 哈希。

SHA256：`2df1972b5fa9307d6bc8b6122b6d5b8c9af39ac53e4f3fd82f4ca7cf1379d7b5`

## 实际验证结果

| 检查 | 结果 |
|---|---|
| 当前开发环境回归 | 2360 passed、1 skipped、4 subtests passed；后续补丁工具/导出规则定向回归 31 passed |
| 最终 v4 包解压后回归 | **2347 passed、4 skipped、4 subtests passed，0 failed / error** |
| 非 editable 构建/安装 | SDK 和 benchmark 两个 wheel 均成功 |
| 导入路径断言 | 两包来自独立安装目录，不来自原工作区 editable 源码 |
| doctor 与三类 CLI 帮助 | 均通过；doctor 不做网络请求 |
| 解压后的真实本地 SQL smoke | 9 passed；模型 I/O 被 mock，不是模型准确率 |
| 开发环境依赖一致性 | uv pip check：84 packages compatible |
| 文件完整性与秘密特征扫描 | 646 文件集合、哈希、重复/危险路径校验通过；未命中所配置的 token/私钥特征 |
| 产品行为变更 | `src/tableflow/` 无本轮修改；没有更换求解参数、提示词或评分算法 |

独立目录安装复用已验证的第三方依赖，**未验证空机器在线安装所有依赖**。解压后四项跳过分别是：Windows 创建 symlink 权限、可选 DBT 独立环境、两个可选公开输入/项目。原始历史补丁回归仍需要 Git 及相应历史 revision；无历史对象的独立 checkout 会按测试契约跳过该部分。开发环境与发布包测试数量不同，不是删掉失败项：冻结包以其清单内的测试为准，未纳入无关的本地未跟踪论文/报告测试。

## 本轮修复了什么

1. 增加默认不联网的 `python -m tableflow_bench.extraction doctor/guide` 导航与环境检查，不增加新取数循环。
2. 增加白名单导出、动态导入依赖补全、补丁归档、SHA256 校验与独立 wheel 验收工具。
3. 修正续跑控制器的报错文案与测试契约不一致，未改变恢复准入条件。
4. 修正研究补丁工具受父 Git 工作区影响而静默跳过补丁的可移植性问题，保留修补前后哈希检查。
5. 移除重复 duckdb 依赖，补上旧 README 的历史协议提示，明确 Spider-Lite 与 Spider2-DBT 的边界。

## 冻结结论与剩余边界

**可批准作为本地代码审阅冻结候选；尚不能标为全部大规模评测一键复现就绪。**

产品、模块适配器、离线回归和安装入口已经可检查。研究调度依赖只保留闭包，没有复制整棵旧实验工作区；它们与公共入口分开标识。其他 SDK 模块源码因安装/导入完整性保留，但不据此宣称通过了其他模块的功能验收。

公开发行前仍需把历史正式调度器的本机路径、站点余额接口和外部服务恢复步骤改为可配置、可预检的接口，并在一个新环境实际验证 BIRD/Spider 数据与服务及小额在线端到端。此次没有为绕过这些缺口改动冻结实验，也没有发起付费调用。

密钥扫描不是完整安全审计；内容哈希不是数字签名。此次不包含用户正在编辑的论文 `.tex`，不包含原始请求/响应、凭据或评测数据。
