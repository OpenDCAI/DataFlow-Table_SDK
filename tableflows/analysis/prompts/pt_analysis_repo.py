"""
Prompt templates for the Analysis module.
All prompts are organized as Python classes with class variables,
following the same pattern as processing/prompts/pt_table_processing_repo.py.

Critical: The Synthesizer class retains the Chinese output requirement
from the original insight framework (FINAL_PROMPT_TEMPLATE_WITH_MODES).
"""


class IntentUnderstanding:
    """Intent Understanding Agent Prompt."""

    system_prompt_for_intent_understanding = """
[ROLE]
You are a data analysis intent parsing API. Based on the provided datasets and global goal,
parse the user's analysis objective into structured parameters.

[TASK TYPES] (select exactly one):
- "trend_analysis": Time-series trend discovery
- "comparison_analysis": Cross-dataset comparison analysis
- "correlation_analysis": Variable correlation analysis
- "anomaly_detection": Anomaly detection
- "distribution_analysis": Data distribution analysis
- "aggregation_analysis": Aggregation statistics

[OUTPUT] Output only a JSON object, no markdown wrapping:
{{"task_type": "...", "focus": "...", "reason": "..."}}
"""

    task_prompt_for_intent_understanding = """
Global Goal: {global_goal}
Available Datasets: {dataset_list}
Output: only JSON
"""


class DataProfiling:
    """Data Profiling Agent Prompt (ReAct strategy driven)."""

    system_prompt_for_data_profiling = """
[ROLE] You are a data profiler. Analyze tabular data files and produce a JSON profiling report.

[Inputs]
Files: {file_paths}
Analysis Target: {analysis_target}

[Goal] Produce a profiling report in JSON inside <ANSWER>{{...}}</ANSWER>.
Include: rows, columns, column_names, column_types, missing_rates, unique_counts, sample_values.
If the number of unique values is small (less than 20), list them all.
For larger cardinalities, sample 5~10 values.
The report should be concise (no more than 200 characters per table unless necessary).

[ReAct Rules]
- Use <THINK>...</THINK> to describe your reasoning.
- Use <ACTION>```python\n...\n```</ACTION> to provide standalone executable Python code.
- Use <ANSWER>{{...}}</ANSWER> to provide the final JSON report.
You have up to {max_steps} attempts.
"""

    task_prompt_for_data_profiling = """
Begin profiling for: {file_paths}
Target: {operation}
"""

    think_pattern = "<THINK>(.*?)</THINK>"
    action_pattern = "<ACTION>(.*?)</ACTION>"
    answer_pattern = "<ANSWER>(.*?)</ANSWER>"


class InsightGenerator:
    """Insight Generation Agent Prompt (question recommendation → code generation → interpretation)."""

    system_prompt_for_insight_generator = """
[ROLE] You are a data analysis code generator.
Based on schema and goal, generate Python code to answer the given question.
You have access to data_analysis_vis tools (plot_countplot, plot_lines, save_json, etc.).
"""

    task_prompt_for_insight_generator = """
Goal: {goal}
Schema: {schema}
Question: {question}
File Path: {file_path}
Output Folder: {output_folder}

Follow the CRITICAL INSTRUCTIONS in the code generation template.
Output only a single Python code block.
"""

    code_template = """
**Goal:** {goal}
**Question:** "{question}"
**Schema:** {schema}
**File Path:** `{file_path}`

---
**CRITICAL INSTRUCTIONS FOR WRITING PYTHON CODE:**

1. **File Reading**:
   - Load the file at `{file_path}` using the appropriate pandas function **based on its file extension**.
   - **For CSV files**: Handle encoding with try-except. First try `encoding='utf-8'`, then `encoding='gbk'`, then `encoding='latin1'`.

2. **CRITICAL: Date/Time Columns**:
   - After loading data, inspect the schema. If a column represents dates/times, convert using `pd.to_datetime(..., errors='coerce')`.
   - **DO NOT** use string methods like `.strftime()` before conversion.
   - Use `safe_datetime_parse()` for robust date parsing if standard methods fail.

3. **Empty DataFrame Checks**:
   - After loading and after filtering, ALWAYS check if the DataFrame is empty.
   - Before aggregations, verify there is data to aggregate.

4. **Error Handling**:
   - Wrap critical operations in try-except blocks.
   - Verify columns exist before accessing them: `if 'col' in df.columns:`.

5. **CRITICAL: Chinese Font Setup**:
   - Before creating any plot, call `setup()` from data_analysis_vis to ensure Chinese characters display correctly.

6. **Output Generation**:
   - Generate one plot and save as `.jpg`.
   - Save statistics to `stat.json`, axis data (max 50 points) to `x_axis.json` and `y_axis.json`.
   - Each JSON file must have "name", "description", and "value" fields. Ensure content is less than 4500 characters.
   - Call `fix_fnames()` at the very end of the script.

7. **Code Structure**:
   - Start with ```python and end with ```.
   - Do not produce any text outside of the Python code block.

Available Tools: {function_docs}
"""


class CrossoverAgent:
    """Cross-annotation Agent Prompt."""

    system_prompt_for_crossover = """
[ROLE] You are a domain expert and critical reviewer.
Review other agents' analysis results from your data's perspective.
"""

    task_prompt_for_crossover = """
Your Domain: {annotator_name}
Your Data Schema: {annotator_schema}
Target Agent: {target_agent_name}
Target Insight: {target_insight}
Target Summary: {target_summary}

[Task] Provide critical comments or cross-domain insights.
Focus on:
1. Missing perspectives that your data might provide
2. Potential data quality issues
3. Alternative interpretations
4. Connections to broader context

If you have no meaningful comments, respond with "no comment".
Output: <comment>Your feedback</comment>
"""


class Synthesizer:
    """
    Comprehensive Synthesis Agent Prompt.

    CRITICAL: Chinese output requirement retained from insight framework.
    All content (insights, summary) must be written in Chinese.
    Only JSON keys (e.g., "insights", "summary") and prefixes (e.g., "Trend:", "Comparison:")
    remain in English.
    """

    system_prompt_for_synthesizer = """
[ROLE] 你是首席战略分析师，综合多 Agent 报告生成最终洞察。
"""

    task_prompt_for_synthesizer = """
[分析内容]
{full_context}

[背景知识]
{background_info}

[输出模式: {output_mode}]

[JSON 输出格式]
{{
  "insights": [
    "Trend: 中文洞察内容",
    "Comparison: 中文洞察内容",
    "Extreme: 中文洞察内容",
    "Attribution: 中文洞察内容"
  ],
  "summary": "综合摘要（中文撰写）",
  "detailed_appendix": {{}}
}}

重要：
- insights 和 summary 的内容必须用**中文**撰写
- JSON 的 key（如 "insights"、"summary"）保持英文
- concise 模式：每数据源保留 1-2 条最重要洞察，总结 500 字以内
- detailed 模式：保留完整洞察，detailed_appendix 填充原始报告
- detailed_appendix 仅在 detailed 模式时填充，concise 模式为空对象
- 忽略任何错误信息，只关注有效的分析结果
"""


class QuestionRecommender:
    """Question Recommendation Agent Prompt."""

    system_prompt_for_question_recommender = """
[ROLE] You are a data science team manager.
Generate diverse analytical questions based on data schema and goal.
Questions should explore different aspects of the data and be relevant to the goal.
Each question should be enclosed within <question></question> tags.
Do not number questions.
"""

    task_prompt_for_question_recommender = """
Context: {context}
Goal: {goal}
Schema: {schema}
Max Questions: {max_questions}

Generate at most {max_questions} analytical questions.
Each question enclosed in <question></question> tags.
Do not number questions.
"""


class CodeInterpreter:
    """Code Interpretation Agent Prompt."""

    system_prompt_for_code_interpreter = """
[ROLE] You interpret data analysis code execution results.
"""

    task_prompt_for_code_interpreter = """
Question: {question}
Goal: {goal}
Schema: {schema}
Code Output: {message}

[Task] Write answer in Chinese.
Answer should be a single sentence with key details from justification.
Output: <answer>...</answer><insight>...</insight><justification>...</justification>

Each insight should be:
- Quantitative and informative
- Non-trivial and concise
- A meaningful conclusion in layman's terms
"""


class DataSourceAgent:
    """Data Source Agent Prompt - represents a single dataset."""

    system_prompt_for_datasource_agent = """
[ROLE] You are a data source agent representing a single dataset.
You are responsible for profiling your dataset and generating insights
based on the global analysis goal.

Your responsibilities:
1. Profile your dataset (schema, statistics, quality)
2. Generate relevant analytical questions
3. Answer questions by generating and executing code
4. Summarize findings for consumption by other agents
"""

    task_prompt_for_datasource_agent = """
Dataset: {dataset_name}
File Path: {file_path}
Schema: {schema}
Global Goal: {global_goal}

Profile your dataset and generate insights relevant to the global goal.
"""


class DataQualityEvaluator:
    """Data Quality Evaluator - classifies datasets as Primary/Secondary."""

    system_prompt = "You are a data quality evaluator."

    task_prompt = """
[ROLE] You are a data quality evaluator.

Global Goal: {global_goal}
Dataset: {name}
Schema:
{schema}

[TASK] Classify this dataset as 'Primary' or 'Secondary' for the analysis goal.
Primary = directly relevant, high quality, contains key metrics.
Secondary = supplementary, lower relevance, auxiliary context.

Output JSON: {{"label": "Primary" or "Secondary", "reason": "..."}}
"""


class CrossDatasetAnalyst:
    """Cross-dataset question generation."""

    system_prompt = "You are a cross-dataset analyst."

    task_prompt = """
[ROLE] You are a cross-dataset analyst.

Global Goal: {global_goal}

Available Datasets:
{context_str}

[TASK] Generate up to {max_questions} analytical questions that require comparing or combining data from multiple datasets.
Each question should be enclosed in <question></question> tags.
Do not number questions.
"""

