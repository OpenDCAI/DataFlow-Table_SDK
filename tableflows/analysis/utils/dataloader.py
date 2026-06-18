"""
DataLoader - Comprehensive multi-format data source reader for the Analysis module.

Supports reading from:
- CSV, Parquet (tabular data)
- SQLite, JSON, JSONL (database / structured data)
- Excel (spreadsheet data)
- TXT (text; short → raw string, long → LLM summarized as background knowledge)
- Images: PNG/JPG/JPEG/BMP (intelligent VLM-based reading:
    table images → extracted DataFrame
    chart images → LLM natural-language description
    other images → basic metadata)

All LLM calls for text summarization and image understanding
use the tableagent LLM interface, not direct openai.OpenAI().

Type aliases:
- DataFrame results: pd.DataFrame
- Multi-table results: Dict[str, pd.DataFrame]
- Background knowledge: BackgroundTextData (dict with "type", "content", "source", etc.)
"""

import base64
import json
import logging
import os
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union

from tableagent.utils import robust_parse_json

import pandas as pd

from tableflows.analysis.utils.schema import get_schema

log = logging.getLogger(__name__)

# Type alias for background text data (non-tabular knowledge)
BackgroundTextData = Dict[str, Any]
"""
Dict with fields:
  - type: "background_text" | "chart_image" | "other_image"
  - content: str (text content or image description)
  - source: str (file path)
  - source_type: str (e.g., "text_file", "chart_image")
  - is_summarized: bool
  - original_length: int (for summarized text)
  - summary_length: int (for summarized text)
"""


# =============================================================================
# Helper Utilities
# =============================================================================


def _try_parse_json_string(val: Any) -> Any:
    """
    Attempt to parse a string value that looks like JSON.
    If not JSON or parsing fails, returns the original value.
    """
    if isinstance(val, str):
        trimmed = val.strip()
        if trimmed.startswith(("{")):
            try:
                return json.loads(trimmed)
            except (json.JSONDecodeError, TypeError):
                return val
    return val


def _deep_flatten_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """
    Recursively flatten DataFrame columns that contain nested JSON/dict structures.

    Process:
    1. Detect string columns that contain JSON → parse them
    2. Detect dict/object columns → expand with pd.json_normalize
    3. Repeat until no more expandable columns
    """
    if df.empty:
        return df

    while True:
        changed = False
        cols_to_process = df.columns.tolist()

        for col in cols_to_process:
            non_na = df[col].dropna()
            if non_na.empty:
                continue

            sample_val = non_na.iloc[0]

            # Case A: string column containing JSON
            if isinstance(sample_val, str) and sample_val.strip().startswith(("{", "[")):
                parsed = df[col].apply(_try_parse_json_string)
                if not parsed.equals(df[col]):
                    df[col] = parsed
                    changed = True

            # Case B: dict/object column → expand
            if isinstance(sample_val, dict):
                expanded = pd.json_normalize(df[col].tolist())
                expanded.index = df.index
                expanded = expanded.add_prefix(f"{col}_")
                df = pd.concat([df.drop(columns=[col]), expanded], axis=1)
                changed = True
                break  # restart column scan

        if not changed:
            break

    return df


def _encode_image(image_path: str) -> str:
    """Encode image file as base64 string for VLM API."""
    with open(image_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


# =============================================================================
# DataSourceReader
# =============================================================================


class DataSourceReader:
    """
    Multi-source data reader supporting 9 file formats.

    Return types:
    - Single table: pd.DataFrame
    - Multi-table DB (SQLite without table_name/query): Dict[str, pd.DataFrame]
    - Background knowledge (image, long text): BackgroundTextData dict
    """

    # ── Public entry point ────────────────────────────────────────────────

    @staticmethod
    def read_data(file_path: str, **kwargs) -> Union[pd.DataFrame, Dict[str, pd.DataFrame], BackgroundTextData]:
        """
        Automatically select reader based on file extension.

        Args:
            file_path: Path to the data file.
            **kwargs: Format-specific parameters (passed through to the reader).

        Returns:
            - Tabular files → pd.DataFrame
            - Multi-table SQLite → Dict[str, pd.DataFrame]
            - Image / long text → BackgroundTextData dict
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        ext = os.path.splitext(file_path)[1].lower()

        if ext == ".csv":
            return DataSourceReader.read_csv(file_path, **kwargs)
        elif ext in (".sqlite", ".db"):
            return DataSourceReader.read_sqlite(file_path, **kwargs)
        elif ext == ".txt":
            return DataSourceReader.read_txt(file_path, **kwargs)
        elif ext in (".xlsx", ".xls"):
            return DataSourceReader.read_excel(file_path, **kwargs)
        elif ext == ".json":
            return DataSourceReader.read_json(file_path, **kwargs)
        elif ext in (".jsonl", ".ndjson"):
            return DataSourceReader.read_jsonl(file_path, **kwargs)
        elif ext == ".parquet":
            return DataSourceReader.read_parquet(file_path, **kwargs)
        elif ext in (".png", ".jpg", ".jpeg", ".bmp"):
            return DataSourceReader.read_image(file_path, **kwargs)
        else:
            raise ValueError(f"Unsupported file format: {ext}")

    # ── CSV ────────────────────────────────────────────────────────────────

    @staticmethod
    def read_csv(file_path: str, **kwargs) -> pd.DataFrame:
        """
        Read CSV with robust encoding detection (utf-8 → gbk → latin1).

        Additional kwargs supported (beyond pandas):
            as_background: bool — if True, treat as background text
            max_chars_for_direct_use: int — threshold for LLM summarization
        """
        as_background = kwargs.pop("as_background", False)
        max_chars = kwargs.pop("max_chars_for_direct_use", 2000)

        # Filter pandas-only kwargs
        pandas_kwargs = {k: v for k, v in kwargs.items() if k not in ["as_background", "max_chars_for_direct_use", "model"]}

        encodings = ["utf-8", "gbk", "latin1"]
        for enc in encodings:
            try:
                df = pd.read_csv(file_path, encoding=enc, **pandas_kwargs)
                log.info(f"CSV read successfully with encoding: {enc}")
                return df
            except UnicodeDecodeError:
                continue

        raise ValueError(f"Could not read CSV {file_path} with any known encoding")

    # ── SQLite ────────────────────────────────────────────────────────────

    @staticmethod
    def read_sqlite(
        file_path: str,
        *,
        table_name: Optional[str] = None,
        query: Optional[str] = None,
        **kwargs
    ) -> Union[pd.DataFrame, Dict[str, pd.DataFrame]]:
        """
        Read SQLite database.

        Args:
            file_path: Path to the .db / .sqlite file.
            table_name: Read a specific table only. Returns pd.DataFrame.
            query: Execute a custom SQL query. Returns pd.DataFrame.
            **kwargs: Additional args passed to pd.read_sql_query.

        Returns:
            - With table_name or query → pd.DataFrame
            - Without either → Dict[str, pd.DataFrame] (all tables)
        """
        import sqlite3

        with sqlite3.connect(file_path) as conn:
            if query:
                log.info(f"Executing custom query on {file_path}")
                return pd.read_sql_query(query, conn, **kwargs)
            elif table_name:
                log.info(f"Reading table '{table_name}' from {file_path}")
                return pd.read_sql_query(f"SELECT * FROM {table_name}", conn, **kwargs)
            else:
                # Read all tables
                tables = pd.read_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'",
                    conn
                )["name"].tolist()

                if not tables:
                    raise ValueError(f"No tables found in {file_path}")

                log.info(f"Reading all {len(tables)} tables from {file_path}")
                result = {}
                for t in tables:
                    result[t] = pd.read_sql_query(f"SELECT * FROM {t}", conn, **kwargs)
                    log.info(f"  Table '{t}': {len(result[t])} rows, {len(result[t].columns)} cols")

                return result

    # ── TXT (with background knowledge support) ─────────────────────────────

    @staticmethod
    def read_txt(
        file_path: str,
        *,
        as_background: bool = False,
        max_chars_for_direct_use: int = 2000,
        model: str = "gpt-4o",
        **kwargs
    ) -> Union[pd.DataFrame, BackgroundTextData]:
        """
        Read text file. Auto-detects whether it's tabular or non-tabular:

        1. Try parsing as tabular (CSV/TSV/semicolon/pipe-separated).
        2. Try fixed-width format (pd.read_fwf).
        3. If all fail → treat as background knowledge:
           short text → raw content
           long text  → LLM-generated summary

        Args:
            as_background: Force treatment as background knowledge (skip table parsing).
            max_chars_for_direct_use: Text shorter than this → raw; longer → summarized.
            model: LLM model for text summarization.
            **kwargs: Passed to pd.read_csv for table parsing attempts.
        """
        if as_background:
            raw = DataSourceReader._read_raw_text(file_path)
            return DataSourceReader._process_as_background_text(raw, file_path, max_chars_for_direct_use, model)

        # Try parsing as table with multiple separators
        encodings = ["utf-8", "gbk", "latin1"]
        for enc in encodings:
            try:
                # Try tab-separated first (common for exported text tables)
                for sep in ["\t", ",", ";", "|"]:
                    try:
                        df = pd.read_csv(file_path, sep=sep, encoding=enc, nrows=5, **kwargs)
                        if len(df.columns) > 1:
                            # Validate with full read
                            df_full = pd.read_csv(file_path, sep=sep, encoding=enc, **kwargs)
                            log.info(f"TXT parsed as table (sep={repr(sep)}, enc={enc}): {df_full.shape}")
                            return df_full
                    except Exception:
                        continue
            except UnicodeDecodeError:
                continue

        # Try fixed-width format
        try:
            raw = DataSourceReader._read_raw_text(file_path)
            df = pd.read_fwf(StringIO(raw))
            if len(df.columns) > 1:
                log.info(f"TXT parsed as fixed-width format: {df.shape}")
                return df
        except Exception:
            pass

        # Cannot parse as table → background knowledge
        raw = DataSourceReader._read_raw_text(file_path)
        log.info(f"TXT cannot be parsed as table, treating as background knowledge ({len(raw)} chars)")
        return DataSourceReader._process_as_background_text(raw, file_path, max_chars_for_direct_use, model)

    @staticmethod
    def _read_raw_text(file_path: str) -> str:
        """Read raw text with encoding detection."""
        encodings = ["utf-8", "gbk", "latin1", "utf-16"]
        for enc in encodings:
            try:
                with open(file_path, "r", encoding=enc) as f:
                    return f.read()
            except UnicodeDecodeError:
                continue
        raise ValueError(f"Could not read text file {file_path} with any known encoding")

    @staticmethod
    def _summarize_text(content: str, model: str = "gpt-4o", max_summary_length: int = 1000) -> str:
        """
        Summarize long text using LLM via tableagent LLM interface.

        Falls back to head+tail truncation if LLM call fails.
        """
        prompt = f"""请对以下文本内容进行信息提取和摘要。

要求：
1. 保留关键数据信息、时间节点、数量指标
2. 识别重要业务背景和行业知识
3. 摘要控制在 {max_summary_length} 字符以内
4. 使用清晰的分点结构

原始文本：
{content[:8000]}

请生成摘要："""

        try:
            from tableagent.llm.text import TextLLMCaller
            from langchain_core.messages import HumanMessage

            caller = TextLLMCaller(model_name=model, temperature=0.1)
            response = caller.call([HumanMessage(content=prompt)])
            text = response.content if hasattr(response, "content") else str(response)
            return text.strip()
        except Exception as e:
            log.warning(f"Text summarization LLM call failed ({e}), using head+tail truncation")
            half = max_summary_length // 2
            return content[:half] + "\n...[中间内容已省略]...\n" + content[-half:]

    @staticmethod
    def _process_as_background_text(
        content: str,
        source_path: str,
        max_chars_for_direct_use: int = 2000,
        model: str = "gpt-4o",
    ) -> BackgroundTextData:
        """
        Convert raw text to BackgroundTextData format.

        Short text → direct content. Long text → LLM summary.
        """
        content = content.strip()

        if len(content) <= max_chars_for_direct_use:
            log.info(f"Short text ({len(content)} chars), using directly")
            return {
                "type": "background_text",
                "content": content,
                "source": source_path,
                "source_type": "text_file",
                "is_summarized": False,
                "original_length": len(content),
            }
        else:
            log.info(f"Long text ({len(content)} chars), generating LLM summary")
            summary = DataSourceReader._summarize_text(content, model)
            return {
                "type": "background_text",
                "content": summary,
                "source": source_path,
                "source_type": "text_file",
                "is_summarized": True,
                "original_length": len(content),
                "summary_length": len(summary),
            }

    # ── Excel ────────────────────────────────────────────────────────────

    @staticmethod
    def read_excel(file_path: str, **kwargs) -> pd.DataFrame:
        """
        Read Excel workbook.

        By default reads the first sheet. Pass sheet_name=None to get all sheets
        as a dict (pandas behavior), or specify a sheet name/index.
        """
        default_kwargs = {"sheet_name": 0, "header": 0}
        default_kwargs.update(kwargs)
        return pd.read_excel(file_path, **default_kwargs)

    # ── JSON ────────────────────────────────────────────────────────────

    @staticmethod
    def read_json(file_path: str, **kwargs) -> Union[pd.DataFrame, Dict[str, pd.DataFrame]]:
        """
        Read JSON with multi-table detection and deep JSON flattening.

        If the top-level JSON object has multiple list-valued keys,
        each becomes a separate table.
        Nested dict/list columns are recursively flattened.
        """
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        # Multi-table detection: object with multiple list-valued keys
        if isinstance(data, dict):
            list_keys = [k for k, v in data.items() if isinstance(v, list)]
            if len(list_keys) > 1:
                result = {}
                for k in list_keys:
                    temp_df = pd.DataFrame(data[k])
                    result[k] = _deep_flatten_dataframe(temp_df)
                    log.info(f"JSON table '{k}': {len(result[k])} rows")
                return result

            # Normalize non-list top-level to list
            if not isinstance(data, list):
                data = [data]

        df = pd.DataFrame(data)
        return _deep_flatten_dataframe(df)

    # ── JSONL ────────────────────────────────────────────────────────────

    @staticmethod
    def read_jsonl(file_path: str, **kwargs) -> pd.DataFrame:
        """
        Read JSON Lines (newline-delimited JSON) with deep JSON flattening.
        """
        records = []
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    records.append(json.loads(line))

        if not records:
            raise ValueError(f"JSONL file is empty: {file_path}")

        df = pd.DataFrame(records)
        return _deep_flatten_dataframe(df)

    # ── Parquet ─────────────────────────────────────────────────────────

    @staticmethod
    def read_parquet(file_path: str, **kwargs) -> pd.DataFrame:
        """Read Apache Parquet file."""
        return pd.read_parquet(file_path, **kwargs)

    # ── Image (VLM-based intelligent reading) ──────────────────────────────

    @staticmethod
    def read_image(
        file_path: str,
        *,
        model: str = "gpt-4o",
        force_type: Optional[Literal["table", "chart", "other"]] = None,
    ) -> Union[pd.DataFrame, BackgroundTextData]:
        """
        Intelligently read image data using VLM.

        Phase 1: Classify image type (table / chart / other)
        Phase 2a: Table image → extract structured DataFrame via VLM
        Phase 2b: Chart image → generate natural-language description
        Phase 2c: Other image → basic metadata

        Args:
            file_path: Path to the image file.
            model: VLM model for image understanding.
            force_type: Skip classification, force a specific type.
        """
        if force_type:
            image_type = force_type
            log.info(f"Forced image type: {image_type}")
        else:
            log.info(f"Classifying image: {file_path}")
            image_type = DataSourceReader._classify_image(file_path, model)
            log.info(f"Image classified as: {image_type}")

        if image_type == "table":
            return DataSourceReader._extract_table_from_image(file_path, model)
        elif image_type == "chart":
            description = DataSourceReader._generate_chart_description(file_path, model)
            return {
                "type": "background_text",
                "content": description,
                "source": file_path,
                "source_type": "chart_image",
                "is_summarized": False,
            }
        else:
            return {
                "type": "background_text",
                "content": f"[非结构化图片] 文件: {os.path.basename(file_path)}",
                "source": file_path,
                "source_type": "other_image",
                "is_summarized": False,
            }

    @staticmethod
    def _classify_image(file_path: str, model: str = "gpt-4o") -> Literal["table", "chart", "other"]:
        """
        Classify image as table / chart / other using VLM.

        Uses tableagent LLM interface for VLM calls.
        """
        classify_prompt = """请仔细观察这张图片，判断它属于以下哪种类型：

1. "table" — 图片包含结构化的数据表格（有行、列、表头）
2. "chart" — 图片是数据可视化图表（折线图、柱状图、饼图、散点图等）
3. "other" — 既不是表格也不是图表（普通照片、文档截图、示意图等）

请只返回一个单词：table、chart 或 other，不要包含其他任何内容。"""

        try:
            img_b64 = _encode_image(file_path)
            response = DataSourceReader._call_vlm(
                model=model,
                prompt=classify_prompt,
                image_b64=img_b64,
                max_tokens=50,
                temperature=0,
            )
            result = response.strip().lower()
            if "table" in result:
                return "table"
            elif "chart" in result:
                return "chart"
            else:
                return "other"
        except Exception as e:
            log.warning(f"Image classification failed ({e}), defaulting to 'other'")
            return "other"

    @staticmethod
    def _generate_chart_description(file_path: str, model: str = "gpt-4o") -> str:
        """
        Generate natural-language description of a chart image using VLM.
        """
        description_prompt = """请详细描述这张数据可视化图表，包括：

1. 图表类型（折线图、柱状图、饼图、散点图等）
2. X轴和Y轴分别代表什么
3. 主要数据趋势或模式
4. 关键数据点或峰值
5. 图表标题和图例
6. 任何值得注意的异常值

请用清晰、结构化的方式描述，便于后续数据分析使用。"""

        try:
            img_b64 = _encode_image(file_path)
            return DataSourceReader._call_vlm(
                model=model,
                prompt=description_prompt,
                image_b64=img_b64,
                max_tokens=1000,
                temperature=0.1,
            )
        except Exception as e:
            log.error(f"Chart description generation failed: {e}")
            return f"[图表描述生成失败] 文件: {os.path.basename(file_path)}"

    @staticmethod
    def _extract_table_from_image(file_path: str, model: str = "gpt-4o") -> pd.DataFrame:
        """
        Extract structured tabular data from an image using VLM.
        Returns pd.DataFrame or empty DataFrame if extraction fails.
        """
        extract_prompt = """你是一个数据提取助手。请查看这张图片，它包含一个或多个表格。

请提取表格数据并返回标准 JSON 格式。

要求：
1. 返回纯 JSON 数组（List of Objects），每个对象代表表格的一行
2. 对象的键（Key）是表头，值（Value）是单元格内容
3. 不要包含 Markdown 代码块标记（```json），只返回纯 JSON 文本
4. 如果图片中没有表格数据，返回空数组 []
5. 智能处理合并单元格"""

        log.info(f"Extracting table from image: {file_path}")
        try:
            img_b64 = _encode_image(file_path)
            raw_response = DataSourceReader._call_vlm(
                model=model,
                prompt=extract_prompt,
                image_b64=img_b64,
                max_tokens=4096,
                temperature=0,
            )

            # Strip markdown code fences
            content = raw_response.strip()
            for fence in ("```json", "```"):
                if content.startswith(fence):
                    content = content[len(fence):]
                if content.endswith(fence):
                    content = content[: -len(fence)]
            content = content.strip()

            data = robust_parse_json(content)
            if not data:
                log.warning("VLM did not detect table data in image")
                return pd.DataFrame()

            df = pd.DataFrame(data)
            log.info(f"Extracted table from image: {df.shape}")
            return df

        except json.JSONDecodeError as e:
            log.error(f"Failed to parse VLM JSON response: {e}")
            return pd.DataFrame()
        except Exception as e:
            log.error(f"Table extraction from image failed: {e}")
            return pd.DataFrame()

    @staticmethod
    async def _call_vlm_async(
        model: str,
        prompt: str,
        image_b64: str,
        api_key: str,
        api_url: str,
        max_tokens: int = 1000,
        temperature: float = 0.1,
    ) -> str:
        """
        Async inner implementation of _call_vlm.
        Uses tableagent's TextLLMCaller (supports multimodal) if available,
        otherwise falls back to direct OpenAI SDK.
        """
        import openai

        # Use tableagent's LLM caller if available (supports multimodal)
        try:
            from tableagent.llm.text import TextLLMCaller
            from tableagent.core.base_agent import MainState
            from langchain_core.messages import HumanMessage

            # Build multimodal message with image
            content = [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
                },
            ]

            # Create a minimal state for TextLLMCaller
            state = MainState()
            request = type('Request', (), {
                'api_key': api_key,
                'chat_api_url': api_url,
                'model': model,
            })()
            state.request = request
            state.trajectory_collector = None

            caller = TextLLMCaller(
                model_name=model,
                temperature=temperature,
                max_tokens=max_tokens,
                state=state,
            )
            response = await caller.call([HumanMessage(content=content)])
            return response.content if hasattr(response, "content") else str(response)
        except Exception as llm_err:
            log.debug(f"TextLLMCaller failed ({llm_err}), falling back to OpenAI SDK")

        # Fallback: direct OpenAI SDK
        try:
            client = openai.OpenAI(api_key=api_key, base_url=api_url) if api_url else openai.OpenAI(api_key=api_key)
            response = client.chat.completions.create(
                model=model,
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                    ],
                }],
                max_tokens=max_tokens,
                temperature=temperature,
            )
            return response.choices[0].message.content.strip()
        except Exception as sdk_err:
            log.error(f"VLM call failed: {sdk_err}")
            raise ValueError(f"VLM call failed: {sdk_err}")

    @staticmethod
    def _call_vlm(
        model: str,
        prompt: str,
        image_b64: str,
        max_tokens: int = 1000,
        temperature: float = 0.1,
    ) -> str:
        """
        Call VLM (Vision Language Model) via config.yaml settings.

        Uses the API configuration from config.yaml for both tableagent
        LLM interface and direct OpenAI SDK fallback.
        """
        # Get API config from config.yaml
        try:
            from tableagent.config import Config
            from pathlib import Path
            config_path = Path(__file__).parent.parent / "config.yaml"
            if config_path.exists():
                _yaml_config = Config(str(config_path))
                openai_cfg = _yaml_config.get("api.openai") or {}
            else:
                openai_cfg = {}
        except Exception as cfg_err:
            log.warning(f"Failed to load config.yaml: {cfg_err}, trying env vars")
            openai_cfg = {}

        # Try environment variables first, then config.yaml
        api_key = os.getenv("QDF_API_KEY") or os.getenv("OPENAI_API_KEY") or openai_cfg.get("api_key", "")
        api_url = os.getenv("QDF_API_URL") or os.getenv("OPENAI_API_BASE") or openai_cfg.get("api_url", "")

        if not api_key:
            raise ValueError("No API key found. Set QDF_API_KEY / OPENAI_API_KEY or configure api.openai in config.yaml")

        import asyncio
        import concurrent.futures

        try:
            # Check if we're in an async context
            asyncio.get_running_loop()
            # We're in an async context, run in a thread pool to avoid blocking
            with concurrent.futures.ThreadPoolExecutor() as executor:
                future = executor.submit(
                    asyncio.run,
                    DataSourceReader._call_vlm_async(
                        model=model,
                        prompt=prompt,
                        image_b64=image_b64,
                        api_key=api_key,
                        api_url=api_url,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                )
                return future.result()
        except RuntimeError:
            # No running loop, safe to use asyncio.run()
            return asyncio.run(
                DataSourceReader._call_vlm_async(
                    model=model,
                    prompt=prompt,
                    image_b64=image_b64,
                    api_key=api_key,
                    api_url=api_url,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
            )

    # ── File Info ───────────────────────────────────────────────────────

    @staticmethod
    def get_file_info(file_path: str) -> Dict[str, Any]:
        """
        Get comprehensive file metadata.

        For CSV/Excel: includes column names, dtypes, sample rows.
        For SQLite: includes table names, row counts, column info.
        For others: basic file stats.
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        ext = os.path.splitext(file_path)[1].lower()
        size = os.path.getsize(file_path)

        info = {
            "file_path": file_path,
            "file_name": os.path.basename(file_path),
            "file_extension": ext,
            "file_size_bytes": size,
            "file_size_mb": round(size / (1024 * 1024), 2),
            "exists": True,
        }

        if ext in (".sqlite", ".db"):
            info.update(DataSourceReader._get_sqlite_info(file_path))
        elif ext == ".csv":
            info.update(DataSourceReader._get_csv_info(file_path))
        elif ext in (".xlsx", ".xls"):
            info.update(DataSourceReader._get_excel_info(file_path))

        return info

    @staticmethod
    def _get_sqlite_info(file_path: str) -> Dict[str, Any]:
        """Get SQLite database metadata."""
        import sqlite3

        try:
            with sqlite3.connect(file_path) as conn:
                tables = pd.read_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'", conn
                )["name"].tolist()

                table_info = {}
                for t in tables:
                    col_info = pd.read_sql(f"PRAGMA table_info({t})", conn)
                    row_count = pd.read_sql(f"SELECT COUNT(*) as cnt FROM {t}", conn).iloc[0, 0]
                    table_info[t] = {
                        "row_count": int(row_count),
                        "columns": col_info["name"].tolist(),
                    }

                return {
                    "database_tables": tables,
                    "table_info": table_info,
                    "total_tables": len(tables),
                }
        except Exception as e:
            log.warning(f"Failed to get SQLite info: {e}")
            return {"error": str(e)}

    @staticmethod
    def _get_csv_info(file_path: str) -> Dict[str, Any]:
        """Get CSV file metadata (sampling first 5 rows to avoid reading large files)."""
        try:
            df_sample = pd.read_csv(file_path, nrows=5)
            df_header = pd.read_csv(file_path, nrows=0)
            return {
                "columns": df_header.columns.tolist(),
                "dtypes": df_header.dtypes.astype(str).to_dict(),
                "sample_data": df_sample.to_dict("records"),
                "sample_shape": df_sample.shape,
            }
        except Exception as e:
            log.warning(f"Failed to get CSV info: {e}")
            return {"error": str(e)}

    @staticmethod
    def _get_excel_info(file_path: str) -> Dict[str, Any]:
        """Get Excel workbook metadata."""
        try:
            xl = pd.ExcelFile(file_path)
            sheet_names = xl.sheet_names
            info = {"sheet_names": sheet_names, "n_sheets": len(sheet_names)}
            if sheet_names:
                df_sample = pd.read_excel(file_path, sheet_name=sheet_names[0], nrows=5)
                df_header = pd.read_excel(file_path, sheet_name=sheet_names[0], nrows=0)
                info.update({
                    "columns": df_header.columns.tolist(),
                    "dtypes": df_header.dtypes.astype(str).to_dict(),
                    "sample_data": df_sample.to_dict("records"),
                    "sample_shape": df_sample.shape,
                })
            return info
        except Exception as e:
            log.warning(f"Failed to get Excel info: {e}")
            return {"error": str(e)}

    # ── Validation & Format Registry ────────────────────────────────────────

    @staticmethod
    def validate_data_source(file_path: str, **kwargs) -> Dict[str, Any]:
        """
        Validate a data source and return basic profiling info.

        Returns: dict with keys:
            path, exists, size_bytes, extension, n_rows (if tabular),
            n_columns, columns, dtypes, error (if any).
        """
        path = Path(file_path)
        info = {
            "path": str(path.absolute()),
            "exists": path.exists(),
            "size_bytes": path.stat().st_size if path.exists() else 0,
            "extension": path.suffix.lower(),
        }

        if info["exists"] and info["extension"] in (
            ".csv", ".xlsx", ".xls", ".json", ".jsonl", ".parquet"
        ):
            try:
                result = DataSourceReader.read_data(file_path)
                if isinstance(result, pd.DataFrame):
                    info.update({
                        "n_rows": len(result),
                        "n_columns": len(result.columns),
                        "columns": result.columns.tolist(),
                        "dtypes": {c: str(dt) for c, dt in result.dtypes.items()},
                        "readable": True,
                    })
                elif isinstance(result, dict):
                    info.update({
                        "n_tables": len(result),
                        "table_names": list(result.keys()),
                        "readable": True,
                    })
            except Exception as e:
                info["error"] = str(e)
                info["readable"] = False

        return info

    @staticmethod
    def get_supported_formats() -> List[Dict[str, str]]:
        """Return all supported file formats with descriptions."""
        return [
            {"extension": ".csv", "description": "Comma-separated values", "reader": "read_csv"},
            {"extension": ".parquet", "description": "Apache Parquet columnar format", "reader": "read_parquet"},
            {"extension": ".sqlite", "description": "SQLite database", "reader": "read_sqlite"},
            {"extension": ".db", "description": "SQLite database (alternative ext)", "reader": "read_sqlite"},
            {"extension": ".json", "description": "JSON data (auto multi-table detection)", "reader": "read_json"},
            {"extension": ".jsonl", "description": "JSON Lines (newline-delimited JSON)", "reader": "read_jsonl"},
            {"extension": ".xlsx", "description": "Excel workbook (.xlsx)", "reader": "read_excel"},
            {"extension": ".xls", "description": "Excel workbook (legacy .xls)", "reader": "read_excel"},
            {"extension": ".txt", "description": "Plain text (auto table/background detection)", "reader": "read_txt"},
            {"extension": ".png", "description": "PNG image (VLM: table/chart/other)", "reader": "read_image"},
            {"extension": ".jpg", "description": "JPEG image (VLM: table/chart/other)", "reader": "read_image"},
            {"extension": ".jpeg", "description": "JPEG image (VLM: table/chart/other)", "reader": "read_image"},
            {"extension": ".bmp", "description": "BMP image (VLM: table/chart/other)", "reader": "read_image"},
        ]


# =============================================================================
# Data Profiling Utilities
# =============================================================================


def profile_single_csv(file_path: str) -> Dict[str, Any]:
    """
    Profile a single tabular file (CSV/JSON/JSONL/Parquet) and return statistics.
    Used by the data_profiling workflow node.

    Returns dict with:
        - Basic file info (path, name, rows, columns)
        - Column details (types, missing rates, cardinality)
        - Schema (get_schema output)
        - Small-cardinality value distributions
    """
    df = DataSourceReader.read_data(file_path)

    def safe_nunique(series):
        try:
            return int(series.nunique())
        except TypeError:
            return -1  # unhashable type

    profile: Dict[str, Any] = {
        "file_path": file_path,
        "file_name": Path(file_path).stem,
        "file_extension": Path(file_path).suffix,
        "n_rows": len(df),
        "n_columns": len(df.columns),
        "column_names": df.columns.tolist(),
        "column_types": {col: str(dtype) for col, dtype in df.dtypes.items()},
        "missing_rates": {col: float(df[col].isna().mean()) for col in df.columns},
        "nunique": {col: safe_nunique(df[col]) for col in df.columns},
        "schema": get_schema(df),
    }

    # Include value distributions for low-cardinality columns
    for col in df.columns:
        try:
            nu = df[col].nunique()
            if nu <= 20:
                profile[f"value_counts_{col}"] = (
                    df[col].value_counts().head(20).to_dict()
                )
        except TypeError:
            pass  # skip unhashable columns

    return profile


def profile_multiple_csvs(csv_json_files: List[str], output_json: str) -> Dict[str, Any]:
    """
    Profile multiple files and save results to JSON.
    Used by workflow nodes for batch profiling.

    Args:
        csv_json_files: List of file paths to profile.
        output_json: Path to write the profiling results JSON.

    Returns:
        Dict mapping file name → profiling result dict.
    """
    results = {}
    for fp in csv_json_files:
        name = Path(fp).stem
        try:
            results[name] = profile_single_csv(fp)
        except Exception as e:
            log.error(f"Failed to profile {fp}: {e}")
            results[name] = {"error": str(e), "file_path": fp}

    os.makedirs(os.path.dirname(output_json) or ".", exist_ok=True)
    with open(output_json, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2, default=str)

    log.info(f"Profiled {len(results)} files → {output_json}")
    return results
