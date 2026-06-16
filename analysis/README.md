优化Claude Code SDK框架并进行测评

---
2. 实验/开发结果：insight_sdk_cc 框架设计与改造说明
（1）背景与改造目标
本次改造主要解决以下问题：
原框架的流程控制较重，依赖显式 LangGraph 节点和自定义 agent 类，扩展和调试成本较高。Claude Code SDK 提供了内置工具调用、子 agent 和 MCP server 机制，可以把“分析流程”更多交给一个主控 agent 执行，同时保留可控的工具白名单。
因此，框架可以概括为：保留原 Insight 的多阶段分析思想，替换底层 agent 执行机制，并补齐工具安全、异构数据、批测追踪和失败修复能力。
（2）新框架 insight_sdk_cc 的总体架构
新版目录结构如下：
insight_sdk_cc/
├── insight_entry.py          # 对外入口，保持类似旧版 InsightEntry 的接口
├── config.py                 # 运行配置、默认模型、路径、turn 数、安全配置
├── agents/
│   ├── orchestrator.py       # Claude SDK 主控 agent
│   └── subagents.py          # datasource / crossover 子 agent 定义
├── prompts/
│   └── system_prompts.py     # 主控 agent 和子 agent 的系统 prompt
├── tools/
│   ├── insight_tools.py      # MCP 工具白名单：表格、SQLite、文本、图片
│   └── vision.py             # OpenAI-compatible 视觉模型调用
├── utils/
│   └── data_reader.py        # 文件分类和读取工具
└── bench/
    ├── run_bench.py          # 批量运行 DataCrossBench
    ├── score_runner.py       # 调用 benchmark 评分脚本
    ├── cost_report.py        # 汇总 token / cost / duration
    ├── rerun_failed.py       # 自动重跑失败样本
    └── merge_results.py      # 合并结果
新版的核心运行链路是：
InsightEntry.analyze_folder
  -> list_flag_inputs / read_meta_info
  -> run_orchestrator
  -> ClaudeSDKClient
     -> 主控 orchestrator agent
     -> insight MCP tools
     -> datasource / crossover sub-agents via Task tool
  -> 解析最终 fenced JSON
  -> 写入 benchmark 兼容结果

（3）核心设计调整
3.1 内部执行机制替换
新版 InsightEntry 保留了旧版类似的使用方式：
entry = InsightEntry(model_name=..., base_savedir=...)
result = entry.analyze_folder(data_folder)
但返回结果从旧版的 tuple 风格，调整为结构化 dict：
{
  "synthesized_insights": [],
  "raw_insights": [],
  "summary": "",
  "detailed_appendix": {},
  "meta": {},
  "_meta": {}
}

3.2 从 LangGraph 显式状态机改为 Claude SDK 主控 agent
旧版通过 OrchestratorWorkflow 显式定义多个 LangGraph 节点。新版不再手写状态机，而是在 ORCHESTRATOR_SYSTEM 中把流程约束写成一个 6 阶段 pipeline：
1. PROFILE：枚举输入文件，读取表格 schema、SQLite table、文本、图片描述。
2. EXPLORATION：对每个数据源调用 datasource 子 agent，生成单源洞察。
3. ANNOTATE：标注各数据源对目标的 Primary / Secondary 角色。
4. BG-CROSS：结合文本和图片背景，与表格发现交叉验证。
5. NUM-CROSS：做 1-2 个跨数据源数值比较，并用工具验证。
6. VIEW-CROSS：合成最终 4-6 条洞察和摘要。
这相当于把原来的“代码级 workflow”改成了“prompt 约束下的 agent workflow”。流程仍然存在，但由 Claude SDK 的主控 agent 按工具调用和子 agent 调度执行。

3.3 引入 Claude SDK 的子 agent 机制
新版在 agents/subagents.py 中定义了两个子 agent：
- datasource：单数据源分析专家，负责检查一个 tabular / sqlite / extracted-table source，并输出 3-5 条带证据的洞察。
- crossover：跨数据源分析专家，负责做数值比较、比例关系或共享 key 的验证。
主控 agent 的 allowed_tools 中除了 MCP 工具，还加入了 Task，因此可以通过 Claude SDK 内置的 Task tool 调度子 agent。
该方式保留原框架“每个数据源独立探索，再做交叉合成”的思想。不再需要为每个数据源手动创建 Python DataSourceAgent 对象。子 agent 的职责通过 system prompt 限定，减少主控 agent 单线程处理所有细节的压力。

3.4 工具层改造为 in-process MCP server
新版最关键的工程改造是 tools/insight_tools.py。它把所有数据访问和计算能力封装成一个白名单 MCP server：
暴露的工具包括：
- 文件枚举：list_flag_inputs
- 表格概览：describe_table、list_columns
- 表格计算：pandas_query、groupby_agg、value_counts、topk、corr、time_series
- SQLite：list_sqlite_tables、read_sqlite_table
- 文本：read_text_file
- 图片：describe_image、extract_image_table、image_metadata
整体上，这让新版框架更接近“安全工具调用环境”，而不是让 LLM 直接生成和执行任意代码。

3.5 加入 JSON 修复机制
新版要求最终输出必须是 fenced JSON block，schema 固定为：
{
  "synthesized_insights": ["Trend: ...", "Comparison: ..."],
  "raw_insights": ["Trend: ..."],
  "summary": "1-2 sentence executive summary in Chinese.",
  "detailed_appendix": {
    "per_source": {},
    "image_findings": [],
    "cross_findings": []
  }
}
同时要求每条 insight 必须以固定类型开头。
agents/orchestrator.py 里做了两层解析：
1. 优先解析 fenced JSON。
2. 如果失败，再用宽松正则从全文中找包含 synthesized_insights 的 JSON。
如果第一次没有解析成功，会向同一个 SDK session 发送 REPAIR_PROMPT，要求模型不再调用工具，只重发合法 JSON。若仍失败，则进入 fallback：
{
  "synthesized_insights": [],
  "raw_insights": [],
  "summary": "截断后的原始文本",
  "detailed_appendix": {
    "unparsed_text": "..."
  }
}

（4）评分
bench/score_runner.py 会调用 Benchmark打包/eval_with_stratification.py，并把 detailed_results.json 送入评测流程。也就是说，生成洞察默认走 Claude，评分默认走 GPT-4o。

3. 与原框架的关键差异总结
维度
原 newDM/insight
新 newDM/insight_sdk_cc
编排方式
LangGraph 显式状态机
Claude SDK 主控 agent + prompt pipeline
agent 结构
Python DataSourceAgent + AgentBase
SDK AgentDefinition 子 agent
工具调用
AgentBase / LangChain 侧执行
in-process MCP server 白名单工具
数据读取
读成 DataFrame 或 background knowledge
显式分类 tabular / sqlite / text / image
图片处理
更偏 background knowledge
vision tool + 图片表格抽取
输出格式
tuple 或 detailed appendix
固定 JSON schema + _meta
失败处理
依赖调用链异常处理
JSON repair + fallback text
可观测性
日志为主
per-flag transcript + usage/cost/tool 统计
Benchmark
脚本较分散
run / score / cost / rerun / merge 成套化