"""
InsightReActStrategy - Enhanced Insight Generation ReAct Strategy

Hybrid implementation combining:
    - tableagent's unified execution (safe_exec_code)
    - DM Insight's question recommendation + multi-round Q&A loop
    - Structured output parsing with XML-like tags

Key design:
    1. Question recommendation: generate initial questions via LLM (<question> tags)
    2. Multi-round Q&A loop: generate_code -> safe_exec_code -> interpret_solution
    3. Structured output: <question>/<code>/<interpretation>/<answer> tags
    4. ReAct loop: THINK -> ACTION -> OBSERVE -> ANSWER
    5. analysis_trace accumulated at each step
"""

import re
import json
import time
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
from functools import partial

from langchain_core.messages import HumanMessage, SystemMessage

from tableagent.logger import get_logger
from tableagent.strategies.base import ExecutionStrategy

log = get_logger(__name__)


# =============================================================================
# Helper Functions (from DM Insight agent_utils.py)
# =============================================================================


def _extract_python_code_blocks(text: str) -> str:
    """Extract python code block from LLM output. Merges multiple blocks."""
    code_blocks = re.findall(r"```(?:python)?(.*?)```", text, re.DOTALL)
    if code_blocks:
        return "\n".join(block.strip() for block in code_blocks)
    return text.strip()


def _extract_xml_tags(text: str, keys: List[str]) -> Dict[str, List[str]]:
    """Extract content within XML-like tags for a list of keys.

    From DM Insight agent_utils.py: extract_html_tags()
    """
    content_dict = {}
    keys = set(keys)
    for key in keys:
        pattern = f"<{key}>(.*?)</{key}>"
        matches = re.findall(pattern, text, re.DOTALL)
        if matches:
            content_dict[key] = [match.strip() for match in matches]
    return content_dict


def _parse_human_readable_insight(output: str) -> tuple:
    """Parse LLM interpretation output into structured insight.

    From DM Insight agent_utils.py: _parse_human_readable_insight()
    Returns: (parsed_dict, valid, error_message)
    """
    try:
        answer = _extract_xml_tags(output, ["answer"])
        if "answer" not in answer:
            return (
                {},
                False,
                "Error: you did not generate answers within the <answer></answer> tags",
            )
        answer_text = answer["answer"][0]
    except Exception as e:
        return ({}, False, f"Error extracting <answer>: {str(e)}")

    try:
        justification = _extract_xml_tags(output, ["justification"])
        if "justification" not in justification:
            return (
                {},
                False,
                "Error: you did not generate <justification></justification> tags",
            )
        justification_text = justification["justification"][0]
    except Exception as e:
        return ({}, False, f"Error extracting <justification>: {str(e)}")

    try:
        insight = _extract_xml_tags(output, ["insight"])
        if "insight" not in insight:
            return (
                {},
                False,
                "Error: you did not generate <insight></insight> tags",
            )
        insight_text = insight["insight"][0]
    except Exception as e:
        return ({}, False, f"Error extracting <insight>: {str(e)}")

    return (
        {"answer": answer_text, "justification": justification_text, "insight": insight_text},
        True,
        "",
    )


# =============================================================================
# Prompt Templates (from DM Insight prompts/__init__.py)
# =============================================================================

# Initial question recommendation prompt
GET_QUESTIONS_SYSTEM_MESSAGE = """You are the manager of a data science team whose goal is to help stakeholders within your company extract actionable insights from their data.
You have access to a team of highly skilled data scientists that can answer complex questions about the data.
You call the shots and they do the work.
Your ultimate deliverable is a report that summarizes the findings and makes hypothesis for any trend or anomaly that was found."""

GET_QUESTIONS_TEMPLATE = """
Given the following context:
<context>{context}</context>

Given the following goal:
<goal>{goal}</goal>

Given the following schema:
<schema>{schema}</schema>

Instructions:
* Write a list of questions to be solved by the data scientists in your team to explore my data and reach my goal.
* Explore diverse aspects of the data, and ask questions that are relevant to my goal.
* You must ask the right questions to surface anything interesting (trends, anomalies, etc.)
* Make sure these can realistically be answered based on the data schema.
* The insights that your team will extract will be used to generate a report.
* Each question should only have one part, that is a single '?' at the end which only require a single answer.
* Do not number the questions.
* You can produce at most {max_questions} questions. Stop generation after that.
* Each question must be enclosed within <question></question> tags.

Example response:
<question>What is the average age of the customers?</question>
<question>What is the distribution of the customers based on their age?</question>
"""

# Code generation prompt (enhanced, from DM Insight GENERATE_CODE_SINGLE_TEMPLATE)
GENERATE_CODE_PROMPT = """**Goal:** {goal}
**Question:** "{question}"
**Dataset Schema:**
{schema}

**CRITICAL — DATA FILE PATH (must use this exact path):**
`{file_path}`

**Available table names in this database (if .db/.sqlite file):**
{db_tables_info}

**MANDATORY DATA LOADING INSTRUCTION:**
You MUST load the data using `DataSourceReader` from `tableflows/analysis/utils/dataloader.py`. Do NOT use `pd.read_csv`, `pd.read_json`, `sqlite3.connect`, or `pd.read_sql` directly.

Required setup and data loading:
```python
import sys, os
sys.path.insert(0, '/Users/anec/Desktop/DataManus内容存档/Dataflow-Table')
from tableflows.analysis.utils.dataloader import DataSourceReader

# Load data — returns DataFrame (CSV/JSON/DB single-table) or dict (DB multi-table):
data = DataSourceReader.read_data('{file_path}')
#   - If .db/.sqlite: result is dict like {{'table_a': DataFrame, 'table_b': DataFrame}}
#     FIRST call data.keys() to list all available table names, then data['actual_table_name']
#     Only use table names that appear in the "Available table names" list above.
#   - If .json: result is DataFrame, nested fields already flattened
#   - If .csv: result is DataFrame, encoding auto-detected
```

**CRITICAL RULES FOR WRITING PYTHON CODE:**

1. **File Path (ABSOLUTE, mandatory):** You MUST load the data using the exact file path shown above: `'{file_path}'`. Do NOT guess, derive, or construct any other file path. If you need to reference a different file, use the exact absolute path from the available datasets.

2. **For .db/.sqlite files:** The `data` variable is a dict. You MUST first call `data.keys()` to discover available table names, then access them via `data['table_name']`. Use ONLY table names from the "Available table names" list above. Do NOT hardcode table names that are not in that list.

3. **Date/Time Columns:** After loading, if you see date columns, convert them using `df['col'] = pd.to_datetime(df['col'], errors='coerce')` and use the `.dt` accessor for operations.

4. **Empty DataFrame Checks:** Always check `if df.empty:` and `if len(df) == 0:` after loading. If the data is empty, print a warning and skip aggregations.

5. **Column Name Validation (CRITICAL):** BEFORE using any column name, you MUST:
   - First print `print(df.columns.tolist())` to see ALL available column names
   - Use ONLY column names that appear in the printed list
   - If the question asks about a specific column (e.g., "city_name"), check if it exists in the columns
   - If a column doesn't exist, print a warning and use an existing column that makes sense
   - Common mistakes to avoid:
     - Using "city_name" when the column might be "city" or "city_id"
     - Using "company_name" when the column might be "name" or "company"
     - Always print columns first!

6. **Chinese Font Configuration (required for any plotting code):**
```python
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
simhei_path = '{font_path}'
fm.fontManager.addfont(simhei_path)
simhei_prop = fm.FontProperties(fname=simhei_path)
plt.rcParams['font.sans-serif'] = ['SimHei', 'Arial Unicode MS', 'DejaVu Sans']
plt.rcParams['axes.unicode_minus'] = False
```

6. **Output Files:** Save all output files in the current working directory:
   - Plot as `.jpg` file
   - Statistics to `stat.json`
   - X-axis data to `x_axis.json` (max 50 points)
   - Y-axis data to `y_axis.json` (max 50 points)
   - All JSON: `with open("filename.json", "w", encoding="utf-8") as f: json.dump(..., f, ensure_ascii=False, indent=2, default=str)`
     **IMPORTANT:** Use `default=str` in `json.dump()` to handle numpy/pandas types (int64, float64, datetime64, etc.). Convert pandas Series to lists first with `.tolist()`, and use `int(x)` or `float(x)` for scalar values to ensure JSON compatibility.
   - JSON content must be under 4500 characters.

7. **Code Structure:** Output a single ```python ... ``` block. No text outside the code block.

Now write the Python code to answer the question:

```python
"""

# Crossover code generation prompt (for multi-file/dataset scenarios)
GENERATE_CODE_CROSSOVER_PROMPT = """**Goal:** {goal}
**Question:** "{question}"
**Dataset Schema:**
{schema}

**DATA FILE PATHS (multiple datasets - you must load ALL of them):**
{file_paths_repr}

**Available table names in SQLite databases (if applicable):**
{db_tables_info}

**MANDATORY DATA LOADING INSTRUCTION:**
You MUST load the data using `DataSourceReader` from `tableflows/analysis/utils/dataloader.py`. Do NOT use `pd.read_csv`, `pd.read_json`, `sqlite3.connect`, or `pd.read_sql` directly.

Required setup and data loading for MULTIPLE files:
```python
import sys, os, json
sys.path.insert(0, '/Users/anec/Desktop/DataManus内容存档/Dataflow-Table')
from tableflows.analysis.utils.dataloader import DataSourceReader

# Parse the file paths from the provided JSON array:
file_paths = {file_paths_repr}

# Load each file individually:
datasets = []
for path in file_paths:
    print(f"Loading: {{path}}")
    data = DataSourceReader.read_data(path)
    datasets.append({{"path": path, "data": data}})

# Now you can access each dataset:
# - For .db/.sqlite: result is dict like {{'table_a': DataFrame, 'table_b': DataFrame}}
#   FIRST call data.keys() to list all available table names, then data['actual_table_name']
# - For .csv/.json: result is DataFrame
# - For images: result is dict with 'content' key containing description
```

**CRITICAL RULES FOR WRITING PYTHON CODE:**

1. **Load ALL files:** You MUST load ALL files from the `file_paths` list above. Do NOT skip any file.

2. **File Paths (ABSOLUTE, mandatory):** Use the exact file paths shown in the `file_paths` section above. Do NOT guess, derive, or construct any other file path.

3. **For .db/.sqlite files:** Each data is a dict. You MUST first call `data.keys()` to discover available table names, then access them via `data['table_name']`. Use ONLY table names from the "Available table names" list above.

4. **Date/Time Columns:** After loading, if you see date columns, convert them using `df['col'] = pd.to_datetime(df['col'], errors='coerce')` and use the `.dt` accessor for operations.

5. **Empty DataFrame Checks:** Always check `if df.empty:` and `if len(df) == 0:` after loading. If the data is empty, print a warning and skip aggregations.

5. **Column Name Validation (CRITICAL):** BEFORE using any column name, you MUST:
   - First print `print(df.columns.tolist())` to see ALL available column names
   - Use ONLY column names that appear in the printed list
   - If the question asks about a specific column (e.g., "city_name"), check if it exists in the columns
   - If a column doesn't exist, print a warning and use an existing column that makes sense
   - Common mistakes to avoid:
     - Using "city_name" when the column might be "city" or "city_id"
     - Using "company_name" when the column might be "name" or "company"
     - Always print columns first!

6. **Chinese Font Configuration (required for any plotting code):**
```python
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
simhei_path = '{font_path}'
fm.fontManager.addfont(simhei_path)
simhei_prop = fm.FontProperties(fname=simhei_path)
plt.rcParams['font.sans-serif'] = ['SimHei', 'Arial Unicode MS', 'DejaVu Sans']
plt.rcParams['axes.unicode_minus'] = False
```

7. **Output Files:** Save all output files in the current working directory:
   - Plot as `.jpg` file
   - Statistics to `stat.json`
   - X-axis data to `x_axis.json` (max 50 points)
   - Y-axis data to `y_axis.json` (max 50 points)
   - All JSON: `with open("filename.json", "w", encoding="utf-8") as f: json.dump(..., f, ensure_ascii=False, indent=2, default=str)`
     **IMPORTANT:** Use `default=str` in `json.dump()` to handle numpy/pandas types (int64, float64, datetime64, etc.). Convert pandas Series to lists first with `.tolist()`, and use `int(x)` or `float(x)` for scalar values to ensure JSON compatibility.
   - JSON content must be under 4500 characters.

8. **Code Structure:** Output a single ```python ... ``` block. No text outside the code block.

Now write the Python code to answer the question:

```python
"""

# Result interpretation prompt (from DM Insight INTERPRET_SOLUTION)
INTERPRET_SOLUTION_PROMPT = """### Instruction:
You are trying to answer a question based on information provided by a data scientist.

Given the context:
You need to answer a question based on information provided by a data scientist.

Given the following dataset schema:
<schema>{schema}</schema>

Given the goal:
<goal>{goal}</goal>

Given the question:
<question>{question}</question>

Given the analysis:
<analysis>
    <message>{message}</message>
</analysis>

Instructions:
* Based on the analysis and other information provided above, write an answer to the question enclosed with <question></question> tags.
* **Important: all content (answer, insight, justification) must be written in Chinese.**
* The answer should be a single sentence, but it should not be too high level and should include the key details from justification.
* Write your answer in HTML-like tags, enclosing the answer between <answer></answer> tags, followed by a justification between <justification></justification> tags, followed by an insight between <insight></insight> tags.
* The insight should be something interesting and grounded based on the question, goal, and the dataset schema.
* The insight should be as quantitative as possible and informative and non-trivial and concise.
* The insight should be a meaningful conclusion that can be acquired from the analysis in layman's terms.

Example response:
<answer>这是一个示例答案</answer>
<insight>这是一个示例洞察</insight>
<justification>这是一个示例理由</justification>

### Response:
"""

# Follow-up question prompt (from DM Insight FOLLOW_UP_TEMPLATE)
FOLLOW_UP_SYSTEM_MESSAGE = GET_QUESTIONS_SYSTEM_MESSAGE

FOLLOW_UP_QUESTIONS_TEMPLATE = """
Hi, I require the services of your team to help me reach my goal.

<context>{context}</context>

<goal>{goal}</goal>

<schema>{schema}</schema>

<question>{question}</question>

<answer>{answer}</answer>

Instructions:
* Produce a list of follow up questions to explore my data and reach my goal.
* Note that we have already answered <question> and have the answer at <answer>, do not include a question similar to the one above.
* Explore diverse aspects of the data, and ask questions that are relevant to my goal.
* You must ask the right questions to surface anything interesting (trends, anomalies, etc.)
* Make sure these can realistically be answered based on the data schema.
* The insights that your team will extract will be used to generate a report.
* Each question that you produce must be enclosed in <question></question> tags.
* Each question should only have one part, that is a single '?' at the end which only require a single answer.
* Do not number the questions.
* You can produce at most {max_questions} questions.
"""


# Retry prompt (from DM Insight RETRY_TEMPLATE)
RETRY_TEMPLATE = """You failed to execute the code.

Previous code execution error:
-------------
{error}
-------------

Previous generated code:
-------------
{prev_output}
-------------

**CRITICAL REMINDERS — Follow these rules strictly:**

1. **File Path (ABSOLUTE, mandatory):** You MUST load the data using the exact file path shown below. Do NOT guess, derive, or construct any other file path.
   Data file path: `'{file_path}'`
   Available table names: {db_tables_info}

2. **Data Loading:** Use `DataSourceReader` from `tableflows/analysis/utils/dataloader.py`:
   ```python
   import sys
   sys.path.insert(0, '/Users/anec/Desktop/DataManus内容存档/Dataflow-Table')
   from tableflows.analysis.utils.dataloader import DataSourceReader
   data = DataSourceReader.read_data('{file_path}')
   # For .db files: result is dict; FIRST call data.keys() to list table names, then data['actual_name']
   # Use ONLY table names from the "Available table names" list above.
   ```

3. **For .db/.sqlite:** The data is a dict. You MUST call `data.keys()` first to see available table names. Use `data['table_name']` only with names from that list. Do NOT hardcode table names not in the list.

4. **Empty DataFrame Checks:** Always check `if df.empty:` after loading. Print column names with `print(df.columns.tolist())` to verify.

5. **Chinese Font (required for any plotting):**
   ```python
   import matplotlib
   matplotlib.use('Agg')
   import matplotlib.pyplot as plt
   import matplotlib.font_manager as fm
   simhei_path = '{font_path}'
   fm.fontManager.addfont(simhei_path)
   simhei_prop = fm.FontProperties(fname=simhei_path)
   plt.rcParams['font.sans-serif'] = ['SimHei', 'Arial Unicode MS']
   plt.rcParams['axes.unicode_minus'] = False
   ```

6. **Output Files:** Save in current working directory: `stat.json`, `x_axis.json`, `y_axis.json`, `*.jpg`. All JSON under 4500 characters.
   **IMPORTANT:** Use `default=str` in `json.dump()` to handle numpy/pandas types (int64, float64, datetime64, etc.). Convert pandas Series to lists first with `.tolist()`, and use `int(x)` or `float(x)` for scalar values.

Please generate a corrected Python code block (```python ... ```). No text outside the code block:
"""

# Crossover retry prompt (for multi-file scenarios)
RETRY_TEMPLATE_CROSSOVER = """You failed to execute the code.

Previous code execution error:
-------------
{error}
-------------

Previous generated code:
-------------
{prev_output}
-------------

**CRITICAL REMINDERS — Follow these rules strictly:**

1. **Load ALL files:** You MUST load ALL files from the `file_paths` list. Do NOT skip any file.
   Data file paths: {file_paths}

2. **Data Loading:** Use `DataSourceReader` from `tableflows/analysis/utils/dataloader.py`:
   ```python
   import sys, json
   sys.path.insert(0, '/Users/anec/Desktop/DataManus内容存档/Dataflow-Table')
   from tableflows.analysis.utils.dataloader import DataSourceReader

   file_paths = {file_paths}
   datasets = []
   for path in file_paths:
       data = DataSourceReader.read_data(path)
       datasets.append({{"path": path, "data": data}})
   ```

3. **For .db/.sqlite:** Each data is a dict. You MUST call `data.keys()` first to see available table names. Use `data['table_name']` only with names from that list. Available table names: {db_tables_info}

4. **Empty DataFrame Checks:** Always check `if df.empty:` after loading. Print column names with `print(df.columns.tolist())` to verify.

5. **Chinese Font (required for any plotting):**
   ```python
   import matplotlib
   matplotlib.use('Agg')
   import matplotlib.pyplot as plt
   import matplotlib.font_manager as fm
   simhei_path = '{font_path}'
   fm.fontManager.addfont(simhei_path)
   simhei_prop = fm.FontProperties(fname=simhei_path)
   plt.rcParams['font.sans-serif'] = ['SimHei', 'Arial Unicode MS']
   plt.rcParams['axes.unicode_minus'] = False
   ```

6. **Output Files:** Save in current working directory: `stat.json`, `x_axis.json`, `y_axis.json`, `*.jpg`. All JSON under 4500 characters.
   **IMPORTANT:** Use `default=str` in `json.dump()` to handle numpy/pandas types (int64, float64, datetime64, etc.). Convert pandas Series to lists first with `.tolist()`, and use `int(x)` or `float(x)` for scalar values.

Please generate a corrected Python code block (```python ... ```). No text outside the code block:
"""


# =============================================================================
# InsightReActStrategy
# =============================================================================


class InsightReActStrategy(ExecutionStrategy):
    """
    Enhanced ReAct strategy for insight generation.

    Implements the DM Insight-style multi-round Q&A loop:
        1. recommend_questions()  -> generate initial questions (<question> tags)
        2. for each question:
            a. generate_code()    -> LLM generates Python code
            b. safe_exec_code()   -> execute code via unified executor
            c. interpret_solution() -> LLM interprets results (<answer>/<insight>/<justification> tags)
        3. return answer + react_trace + execution_time
    """

    def __init__(self, agent, config: Optional[Dict[str, Any]] = None):
        super().__init__(agent, config)
        # 兼容字典和对象两种 config 类型
        if config:
            if isinstance(config, dict):
                self.max_questions = config.get("max_questions", 3)
                self.max_code_retries = config.get("max_code_retries", 2)
                self.max_interpret_retries = config.get("max_interpret_retries", 2)
                self.branch_depth = config.get("branch_depth", 1)
            else:
                self.max_questions = getattr(config, "max_questions", 3)
                self.max_code_retries = getattr(config, "max_code_retries", 2)
                self.max_interpret_retries = getattr(config, "max_interpret_retries", 2)
                self.branch_depth = getattr(config, "branch_depth", 1)
        else:
            self.max_questions = 3
            self.max_code_retries = 2
            self.max_interpret_retries = 2
            self.branch_depth = 1

    async def execute(self, state: "AnalysisState", **kwargs) -> Dict[str, Any]:
        """
        Execute enhanced ReAct loop:
        1. If no question provided, generate initial questions via LLM
        2. For each question:
           a. Generate code via LLM (with retry on parsing error)
           b. Execute via safe_exec_code
           c. Interpret results via LLM (with retry on parsing error)
           d. Optionally generate follow-up questions (if branch_depth > 1)
        3. Accumulate react_trace and error_logs
        4. Return structured results
        """
        from tableagent.code_executor import safe_exec_code

        trace = []
        total_execution_time = 0.0
        total_error_logs: List[str] = []
        all_insights: List[Dict] = []

        # Ensure required attributes exist on state
        for attr in ("analysis_trace", "generated_codes", "error_logs"):
            if not hasattr(state, attr) or getattr(state, attr) is None:
                setattr(state, attr, [])
        if not hasattr(state, "execution_time") or state.execution_time is None:
            state.execution_time = 0.0

        schema = kwargs.get("schema", "")
        goal = kwargs.get("goal", "")
        initial_question = kwargs.get("question", "")
        file_path = kwargs.get("file_path", "")
        output_folder = kwargs.get("output_folder", "./outputs/insight")
        context = kwargs.get("context", "This dataset contains valuable information for analysis.")
        db_tables = kwargs.get("db_tables", [])
        font_path = kwargs.get("font_path", "")

        # Create LLM at runtime
        llm = self.agent.create_llm(state, bind_post_tools=False)

        # --- Step 1: Determine questions to explore ---
        if initial_question:
            questions = [initial_question]
            log.info(f"[InsightReAct] Using provided question: {initial_question}")
        else:
            # Generate initial questions via LLM
            questions = await self._recommend_questions(
                llm, schema, goal, context,
                max_questions=self.max_questions,
            )
            if not questions:
                log.warning("[InsightReAct] No questions generated, using default.")
                questions = ["请分析这个数据集中最显著的特征和趋势。"]
            log.info(f"[InsightReAct] Generated {len(questions)} initial questions")

        # --- Step 2: Multi-round Q&A loop ---
        for q_idx, question in enumerate(questions):
            log.info(f"[InsightReAct] Q{q_idx + 1}/{len(questions)}: {question[:80]}...")

            # Record question entry
            state.analysis_trace.append({
                "node": self.agent.role_name,
                "agent": self.agent.role_name,
                "action": f"q{q_idx + 1}_start",
                "output": {"question": question},
                "timestamp": time.time(),
            })

            question_trace = {
                "question": question,
                "steps": [],
            }

            # 2a. Generate Python code
            code_result = await self._generate_code_with_retry(
                llm=llm,
                schema=schema,
                goal=goal,
                question=question,
                file_path=file_path,
                max_retries=self.max_code_retries,
                output_folder=output_folder,
                question_index=q_idx + 1,
                db_tables=db_tables,
                font_path=font_path,
            )

            if code_result.get("error"):
                total_error_logs.append(f"[Q{q_idx + 1}] Code generation failed: {code_result['error']}")
                question_trace["steps"].append({"type": "code_error", "error": code_result["error"]})
                trace.append(question_trace)
                continue

            code = code_result["code"]
            code_output = code_result["output"]  # stdout from execution
            question_trace["steps"].append({
                "type": "code_generated",
                "code": code[:200] + "..." if len(code) > 200 else code,
                "output": code_output[:500] if code_output else "",
            })

            # 2b. Interpret results via LLM
            interpret_result = await self._interpret_with_retry(
                llm=llm,
                schema=schema,
                goal=goal,
                question=question,
                message=code_output or "(no output)",
                max_retries=self.max_interpret_retries,
            )

            if interpret_result.get("error"):
                total_error_logs.append(f"[Q{q_idx + 1}] Interpretation failed: {interpret_result['error']}")
                question_trace["steps"].append({"type": "interpret_error", "error": interpret_result["error"]})
            else:
                question_trace["steps"].append({
                    "type": "interpreted",
                    "answer": interpret_result.get("answer", ""),
                    "insight": interpret_result.get("insight", ""),
                    "justification": interpret_result.get("justification", ""),
                })
                all_insights.append({
                    "question": question,
                    "answer": interpret_result.get("answer", ""),
                    "insight": interpret_result.get("insight", ""),
                    "justification": interpret_result.get("justification", ""),
                    "code": code,
                    "code_output": code_output,
                })

            # 2c. Follow-up questions (if branch_depth > 1)
            if self.branch_depth > 1 and interpret_result.get("answer"):
                for depth in range(1, self.branch_depth):
                    follow_ups = await self._recommend_follow_ups(
                        llm=llm,
                        schema=schema,
                        goal=goal,
                        question=question,
                        answer=interpret_result["answer"],
                        context=context,
                        max_questions=min(3, self.max_questions),
                    )
                    for fq_idx, fq in enumerate(follow_ups):
                        log.info(f"[InsightReAct]   Follow-up[{depth}].{fq_idx + 1}: {fq[:80]}...")
                        # Generate code for follow-up question
                        fq_code_result = await self._generate_code_with_retry(
                            llm=llm,
                            schema=schema,
                            goal=goal,
                            question=fq,
                            file_path=file_path,
                            max_retries=self.max_code_retries,
                            output_folder=output_folder,
                            question_index=fq_idx + 1,
                            db_tables=db_tables,
                            font_path=font_path,
                        )
                        fq_output = fq_code_result.get("output", "")
                        fq_interpret = await self._interpret_with_retry(
                            llm=llm,
                            schema=schema,
                            goal=goal,
                            question=fq,
                            message=fq_output or "(no output)",
                            max_retries=self.max_interpret_retries,
                        )
                        if fq_interpret.get("answer"):
                            all_insights.append({
                                "question": fq,
                                "answer": fq_interpret.get("answer", ""),
                                "insight": fq_interpret.get("insight", ""),
                                "justification": fq_interpret.get("justification", ""),
                                "depth": depth,
                                "parent_question": question,
                            })
                            question_trace["steps"].append({
                                "type": "follow_up",
                                "depth": depth,
                                "follow_up": fq,
                                "insight": fq_interpret.get("insight", ""),
                            })

            trace.append(question_trace)

            # Record question completion
            state.analysis_trace.append({
                "node": self.agent.role_name,
                "agent": self.agent.role_name,
                "action": f"q{q_idx + 1}_complete",
                "output": {
                    "question": question,
                    "has_insight": bool(interpret_result.get("answer")),
                },
                "timestamp": time.time(),
            })

        # --- Step 3: Compile final answer ---
        state.execution_time += total_execution_time
        state.error_logs.extend(total_error_logs)

        # Build final answer from all insights
        if all_insights:
            answer_parts = []
            for ins in all_insights:
                if ins.get("insight"):
                    answer_parts.append(f"Q: {ins['question']}\nA: {ins['answer']}\nInsight: {ins['insight']}")
            final_answer = "\n\n".join(answer_parts)
        else:
            final_answer = ""

        return {
            "answer": final_answer,
            "react_trace": trace,
            "execution_time": total_execution_time,
            "error_logs": total_error_logs,
            "insights": all_insights,
            "questions": questions,
        }

    async def _recommend_questions(
        self,
        llm,
        schema: str,
        goal: str,
        context: str,
        max_questions: int = 3,
    ) -> List[str]:
        """Generate initial analytical questions via LLM.

        Uses DM Insight's GET_QUESTIONS_TEMPLATE with <question> tag extraction.
        """
        system_msg = SystemMessage(content=GET_QUESTIONS_SYSTEM_MESSAGE)
        user_msg = HumanMessage(
            content=GET_QUESTIONS_TEMPLATE.format(
                context=context,
                goal=goal,
                schema=schema,
                max_questions=max_questions,
            )
        )

        try:
            response = await llm.ainvoke([system_msg, user_msg])
            raw_text = response.content if hasattr(response, "content") else str(response)

            # Extract <question> tags
            extracted = _extract_xml_tags(raw_text, ["question"])
            questions = extracted.get("question", [])
            if questions:
                log.info(f"[InsightReAct] Extracted {len(questions)} questions from LLM response")
                return questions
            else:
                log.warning(f"[InsightReAct] No <question> tags found in response: {raw_text[:300]}")
                return []
        except Exception as e:
            log.error(f"[InsightReAct] Failed to recommend questions: {e}")
            return []

    async def _recommend_follow_ups(
        self,
        llm,
        schema: str,
        goal: str,
        question: str,
        answer: str,
        context: str,
        max_questions: int = 3,
    ) -> List[str]:
        """Generate follow-up questions based on previous answer.

        Uses DM Insight's FOLLOW_UP_QUESTIONS_TEMPLATE.
        """
        system_msg = SystemMessage(content=FOLLOW_UP_SYSTEM_MESSAGE)
        user_msg = HumanMessage(
            content=FOLLOW_UP_QUESTIONS_TEMPLATE.format(
                context=context,
                goal=goal,
                schema=schema,
                question=question,
                answer=answer,
                max_questions=max_questions,
            )
        )

        try:
            response = await llm.ainvoke([system_msg, user_msg])
            raw_text = response.content if hasattr(response, "content") else str(response)

            extracted = _extract_xml_tags(raw_text, ["question"])
            follow_ups = extracted.get("question", [])
            log.info(f"[InsightReAct] Extracted {len(follow_ups)} follow-up questions")
            return follow_ups
        except Exception as e:
            log.error(f"[InsightReAct] Failed to recommend follow-ups: {e}")
            return []

    async def _generate_code_with_retry(
        self,
        llm,
        schema: str,
        goal: str,
        question: str,
        file_path: str,
        max_retries: int = 2,
        output_folder: str = "./outputs/insight",
        question_index: int = 1,
        db_tables: Optional[List[str]] = None,
        font_path: str = "",
    ) -> Dict[str, Any]:
        """Generate Python code with retry on execution error.

        Uses DM Insight's code generation pattern with retry logic.
        Returns: {"code": str, "output": str, "error": str or None}
        """
        from tableagent.code_executor import safe_exec_code

        # For crossover node, file_path may be a JSON list of multiple absolute paths.
        # Resolve only when it is a single-file path (not a JSON array string).
        # Detect crossover (multi-file) scenario by checking if file_path is a JSON array.
        is_crossover = False
        if file_path:
            try:
                paths = json.loads(file_path)
                if isinstance(paths, list) and len(paths) > 1:
                    # Multi-file scenario (crossover): keep as JSON for prompt, resolve paths
                    is_crossover = True
                    abs_file_path = json.dumps([
                        str(Path(p).resolve()) if not Path(p).is_absolute() else p
                        for p in paths
                    ])
                    abs_file_paths = [
                        str(Path(p).resolve()) if not Path(p).is_absolute() else p
                        for p in paths
                    ]
                else:
                    abs_file_path = str(Path(file_path).resolve()) if isinstance(file_path, str) else str(Path(file_path[0]).resolve())
                    abs_file_paths = [abs_file_path]
            except (json.JSONDecodeError, ValueError, TypeError):
                abs_file_path = str(Path(file_path).resolve()) if not Path(file_path).is_absolute() else file_path
                abs_file_paths = [abs_file_path]
        else:
            abs_file_path = ""
            abs_file_paths = []

        db_tables_display = ", ".join(db_tables) if db_tables else "(not a SQLite file or tables unavailable)"

        # Choose prompt based on whether this is a crossover (multi-file) scenario
        if is_crossover:
            prompt = GENERATE_CODE_CROSSOVER_PROMPT.format(
                goal=goal,
                question=question,
                schema=schema,
                file_paths_repr=repr(abs_file_paths),
                file_paths=abs_file_paths,
                db_tables_info=db_tables_display,
                font_path=font_path,
            )
        else:
            prompt = GENERATE_CODE_PROMPT.format(
                goal=goal,
                question=question,
                schema=schema,
                file_path=abs_file_path,
                db_tables_info=db_tables_display,
                font_path=font_path,
            )

        # LLM generates code
        try:
            response = await llm.ainvoke([
                SystemMessage(content="You are a data scientist. Generate Python code to answer the question."),
                HumanMessage(content=prompt),
            ])
            raw_text = response.content if hasattr(response, "content") else str(response)
        except Exception as e:
            return {"code": "", "output": "", "error": f"LLM call failed: {e}"}

        # Extract code block
        code = _extract_python_code_blocks(raw_text)
        if not code:
            return {"code": raw_text, "output": "", "error": "No code block found in LLM response"}

        # Write and execute code
        script_path = Path(output_folder) / f"q{question_index}"
        script_path.mkdir(parents=True, exist_ok=True)
        script_file = script_path / "generated_insight.py"
        script_file.write_text(code, encoding="utf-8")

        for attempt in range(max_retries + 1):
            try:
                old_cwd = os.getcwd()
                try:
                    os.chdir(script_path)
                    stdout, exec_time = safe_exec_code(
                        script_file,
                        timeout=600,
                        file_path=abs_file_path,
                    )
                finally:
                    os.chdir(old_cwd)
                return {"code": code, "output": stdout, "error": None}
            except Exception as e:
                error_msg = str(e)
                if attempt < max_retries:
                    log.warning(f"[InsightReAct] Code execution failed (attempt {attempt + 1}/{max_retries + 1}): {error_msg}")
                    # Retry: ask LLM to fix the code
                    if is_crossover:
                        retry_prompt = RETRY_TEMPLATE_CROSSOVER.format(
                            prev_output=code,
                            error=error_msg,
                            file_paths=abs_file_paths,
                            db_tables_info=db_tables_display,
                            font_path=font_path,
                        )
                    else:
                        retry_prompt = RETRY_TEMPLATE.format(
                            prev_output=code,
                            error=error_msg,
                            file_path=abs_file_path,
                            db_tables_info=db_tables_display,
                            font_path=font_path,
                        )
                    try:
                        retry_response = await llm.ainvoke([
                            HumanMessage(content=retry_prompt),
                        ])
                        raw_text = retry_response.content if hasattr(retry_response, "content") else str(retry_response)
                        code = _extract_python_code_blocks(raw_text)
                        if code:
                            script_file.write_text(code, encoding="utf-8")
                    except Exception as retry_err:
                        log.error(f"[InsightReAct] Retry LLM call failed: {retry_err}")
                else:
                    return {"code": code, "output": "", "error": f"Code execution failed after {max_retries + 1} attempts: {error_msg}"}

        return {"code": code, "output": "", "error": "Max retries exceeded"}

    async def _interpret_with_retry(
        self,
        llm,
        schema: str,
        goal: str,
        question: str,
        message: str,
        max_retries: int = 2,
    ) -> Dict[str, Any]:
        """Interpret code execution results via LLM with retry.

        Uses DM Insight's INTERPRET_SOLUTION prompt with structured parsing.
        Returns: {"answer": str, "insight": str, "justification": str, "error": str or None}
        """
        prompt = INTERPRET_SOLUTION_PROMPT.format(
            schema=schema,
            goal=goal,
            question=question,
            message=message[:3000],  # Limit message length
        )

        for attempt in range(max_retries + 1):
            try:
                response = await llm.ainvoke([
                    HumanMessage(content=prompt),
                ])
                raw_text = response.content if hasattr(response, "content") else str(response)

                parsed, valid, err_msg = _parse_human_readable_insight(raw_text)
                if valid:
                    return {
                        "answer": parsed.get("answer", ""),
                        "insight": parsed.get("insight", ""),
                        "justification": parsed.get("justification", ""),
                        "error": None,
                    }
                else:
                    if attempt < max_retries:
                        log.warning(f"[InsightReAct] Interpretation parse failed (attempt {attempt + 1}): {err_msg}")
                        prompt = RETRY_TEMPLATE.format(
                            initial_prompt=INTERPRET_SOLUTION_PROMPT.format(
                                schema=schema, goal=goal, question=question, message=message[:3000]
                            ),
                            prev_output=raw_text,
                            error=err_msg,
                        )
                    else:
                        return {
                            "answer": "",
                            "insight": "",
                            "justification": "",
                            "error": f"Failed to parse interpretation after {max_retries + 1} attempts: {err_msg}",
                        }
            except Exception as e:
                if attempt < max_retries:
                    log.warning(f"[InsightReAct] Interpretation LLM call failed (attempt {attempt + 1}): {e}")
                else:
                    return {"answer": "", "insight": "", "justification": "", "error": f"LLM call failed: {e}"}

        return {"answer": "", "insight": "", "justification": "", "error": "Max retries exceeded"}


# =============================================================================
# Register strategy to StrategyFactory
# =============================================================================

from tableagent.strategies import StrategyFactory

StrategyFactory.register("insight_react", InsightReActStrategy)
