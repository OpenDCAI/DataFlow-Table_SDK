"""
Core utilities for TableAgent framework

This module provides common utilities including:
- Configuration loading from YAML (legacy global + new instance-based)
- JSON parsing from LLM output
- ReAct output parsing
- Observation message building
"""

import json
import re
import yaml
from dataclasses import dataclass
from json import JSONDecodeError, JSONDecoder
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from tableagent.logger import get_logger

log = get_logger(__name__)


# Legacy global config (for backward compatibility)
_config_cache: Optional[Dict[str, Any]] = None
_config_path: Optional[Path] = None


def set_config_path(config_path: str) -> None:
    """Set the path to config.yaml (legacy global config)"""
    global _config_path, _config_cache
    _config_path = Path(config_path)
    _config_cache = None  # Clear cache when path changes


def load_config(reload: bool = False) -> Dict[str, Any]:
    """Load configuration from YAML file (legacy global config)."""
    global _config_cache

    if _config_cache is not None and not reload:
        return _config_cache

    if _config_path is None:
        raise ValueError("Config path not set. Call set_config_path() first.")

    if not _config_path.exists():
        raise FileNotFoundError(f"Config file not found: {_config_path}")

    with open(_config_path, "r", encoding="utf-8") as f:
        _config_cache = yaml.safe_load(f) or {}

    return _config_cache


def get_config(key: str) -> Any:
    """Get configuration value by dot-notation key (legacy global config)."""
    config = load_config()
    keys = key.split(".")
    value = config

    for k in keys:
        if isinstance(value, dict) and k in value:
            value = value[k]
        else:
            raise KeyError(f"Config key not found: {key}")

    return value


def get_project_root() -> Path:
    """Get the project root directory"""
    return Path(__file__).resolve().parent.parent


# =============================================================================
# JSON Parsing Utilities
# =============================================================================

def robust_parse_json(
    text: str,
    *,
    merge_dicts: bool = False,
    strip_double_braces: bool = False
) -> Union[Dict[str, Any], List[Any]]:
    """
    Extract valid JSON from LLM output, logs, jsonl, or Markdown fragments.

    Parameters
    ----------
    text : str
        Input raw text
    merge_dicts : bool, default False
        If multiple dicts are extracted, merge them with dict.update
    strip_double_braces : bool, default False
        Replace '{{' / '}}' with '{' / '}' (for template languages)

    Returns
    -------
    Dict / List / List[Dict | List]
    """
    s = text.strip()

    s = _remove_markdown_fence(s)
    s = _remove_outer_triple_quotes(s)
    s = _remove_leading_json_word(s)

    if strip_double_braces:
        s = s.replace("{{", "{").replace("}}", "}")

    s = _strip_json_comments(s)
    s = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', s)

    s = _escape_unescaped_backslashes(s)

    log.debug(f'Cleaned content: {s}')

    try:
        result = json.loads(s)
        log.info(f"Parsed successfully, type: {type(result)}")
        return result
    except JSONDecodeError as e:
        log.warning(f"Full parse failed: {e}")

    objs = _parse_json_lines(s)
    if objs is not None:
        return _maybe_merge(objs, merge_dicts)

    objs = _extract_json_objects(s)
    log.warning(f"Extracted {len(objs)} objects")
    if not objs:
        raise ValueError("Unable to locate any valid JSON fragment.")

    return _maybe_merge(objs, merge_dicts)


def _escape_unescaped_backslashes(s: str) -> str:
    """Escape unescaped backslashes in JSON string"""
    s = s.replace('\\\\', '\x00DOUBLE_BACKSLASH\x00')
    s = s.replace('\\n', '\x00NEWLINE\x00')
    s = s.replace('\\r', '\x00RETURN\x00')
    s = s.replace('\\t', '\x00TAB\x00')
    s = s.replace('\\"', '\x00QUOTE\x00')
    s = s.replace('\\/', '\x00SLASH\x00')
    s = s.replace('\\b', '\x00BACKSPACE\x00')
    s = s.replace('\\f', '\x00FORMFEED\x00')

    s = s.replace('\\', '\\\\')

    s = s.replace('\x00DOUBLE_BACKSLASH\x00', '\\\\')
    s = s.replace('\x00NEWLINE\x00', '\\n')
    s = s.replace('\x00RETURN\x00', '\\r')
    s = s.replace('\x00TAB\x00', '\\t')
    s = s.replace('\x00QUOTE\x00', '\\"')
    s = s.replace('\x00SLASH\x00', '\\/')
    s = s.replace('\x00BACKSPACE\x00', '\\b')
    s = s.replace('\x00FORMFEED\x00', '\\f')
    
    return s


_fence_pat = re.compile(r'```[\w-]*\s*([\s\S]*?)```', re.I)
_outer_fence_pat = re.compile(r'^\s*```[\w-]*\s*([\s\S]*?)```\s*$', re.I)


def _remove_markdown_fence(src: str) -> str:
    """Extract text from outer ``` … ``` wrapper"""
    match = _outer_fence_pat.match(src)
    if match:
        return match.group(1).strip()
    return src


def _remove_outer_triple_quotes(src: str) -> str:
    """Remove outer triple quotes if present"""
    if (src.startswith("'''") and src.endswith("'''")) or (
        src.startswith('"""') and src.endswith('"""')
    ):
        return src[3:-3].strip()
    return src


def _remove_leading_json_word(src: str) -> str:
    """Remove leading 'json' or 'JSON' marker"""
    return src[4:].lstrip() if src.lower().startswith("json") else src


def _strip_json_comments(src: str) -> str:
    """Remove comments and trailing commas from JSON-like text"""
    src = re.sub(r'/\*[\s\S]*?\*/', '', src)
    src = re.sub(r'(?<![:\"\'])//.*', '', src)
    src = re.sub(r',\s*([}\]])', r'\1', src)
    return src.strip()


def _parse_json_lines(src: str) -> Union[List[Any], None]:
    """Parse JSON Lines format"""
    lines = [ln.strip() for ln in src.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return None

    objs: List[Any] = []
    for ln in lines:
        try:
            objs.append(json.loads(ln))
        except JSONDecodeError:
            return None
    return objs


def _extract_json_objects(src: str) -> List[Any]:
    """Extract multiple JSON objects from text stream"""
    dec = JSONDecoder()
    idx, n = 0, len(src)
    objs: List[Any] = []

    while idx < n:
        m = re.search(r'[{\[]', src[idx:])
        if not m:
            break
        idx += m.start()
        try:
            obj, end = dec.raw_decode(src, idx)
            tail = src[end:].lstrip()
            if tail and tail[0] not in ',]}>\n\r':
                idx += 1
                continue
            objs.append(obj)
            idx = end
        except JSONDecodeError:
            idx += 1
    return objs


def _maybe_merge(objs: List[Any], merge_dicts: bool) -> Union[Any, List[Any]]:
    """Merge multiple dicts if requested"""
    if len(objs) == 1:
        return objs[0]
    if merge_dicts and all(isinstance(o, dict) for o in objs):
        merged: Dict[str, Any] = {}
        for o in objs:
            merged.update(o)
        return merged
    return objs


# =============================================================================
# ReAct Parsing Utilities
# =============================================================================

@dataclass
class ReactOutput:
    """Parsed ReAct output structure"""
    thinks: List[str]
    action_code: Optional[str]
    answer_obj: Optional[Any]
    errors: List[str]


def parse_react_output(raw: str) -> ReactOutput:
    """
    Parse ReAct style output into structured parts.

    Args:
        raw: Raw LLM output string

    Returns:
        ReactOutput with thinks, action_code, answer_obj, and errors
    """
    thinks = re.findall(get_config("react.think_tag_pattern"), raw, re.DOTALL | re.IGNORECASE)
    thinks = [t.strip() for t in thinks if t.strip()]

    answer_obj = None
    answer_match = re.search(get_config("react.answer_tag_pattern"), raw, re.DOTALL)
    if answer_match:
        ans_raw = answer_match.group(1)
        try:
            answer_obj = json.loads(ans_raw)
        except Exception:
            log.info("Answer is a string, not JSON")
            answer_obj = ans_raw.strip()

    action_code = None
    errors = []
    action_match = re.search(get_config("react.action_tag_pattern"), raw, re.DOTALL | re.IGNORECASE)
    if action_match and answer_obj is None:
        act_raw = action_match.group(1)
        try:
            action_code = extract_python_code_block(act_raw)
        except Exception as e:
            errors.append(f"action_json_parse_failed: {e}")

    return ReactOutput(
        thinks=thinks,
        action_code=action_code,
        answer_obj=answer_obj,
        errors=errors
    )


def build_observation_payload(status: str, **kwargs) -> Dict[str, Any]:
    """Build observation payload dictionary"""
    payload = {"status": status}
    payload.update(kwargs)
    return payload


def observation_to_message(obs: Dict[str, Any]) -> str:
    """Convert observation dict to message string"""
    return get_config("react.obs_tag_wrapper").format(
        obs=json.dumps(obs, ensure_ascii=False, separators=(",", ":"))
    )


def truncate_for_log(text: str, limit: int = None) -> str:
    """Truncate text for logging"""
    if limit is None:
        limit = get_config("react.code_log_truncate")
    if len(text) <= limit:
        return text
    return text[:limit] + "...<truncated>"


def extract_python_code_block(content: str) -> str:
    """
    Extract Python code block from content

    Args:
        content: Raw content with potential code block

    Returns:
        Extracted Python code or fallback
    """
    match = re.search(r"```python\s*(.*?)\s*```", content, re.DOTALL)
    if match:
        return match.group(1).strip()
    return content.strip()


__all__ = [
    'set_config_path',
    'load_config',
    'get_config',
    'get_project_root',
    'robust_parse_json',
    'ReactOutput',
    'parse_react_output',
    'build_observation_payload',
    'observation_to_message',
    'truncate_for_log',
    'extract_python_code_block',
]
