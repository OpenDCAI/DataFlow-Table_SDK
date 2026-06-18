"""
Code executor module for TableAgent framework

Provides safe code execution capabilities including:
- Python script execution in subprocess
- Code block extraction from LLM output
- Execution result handling
"""

import os
import re
import sys
import time
import subprocess
from pathlib import Path
from typing import List, Tuple, Optional

from tableagent.logger import get_logger

log = get_logger(__name__)


class CodeExecutor:
    """
    Safe code executor for running Python scripts
    
    Features:
    - Subprocess isolation
    - Configurable timeout
    - Flexible argument passing
    """
    
    def __init__(self, timeout: int = 600):
        self.timeout = timeout
    
    def execute(
        self,
        script_path: Path,
        args: Optional[List[str]] = None,
        **kwargs,
    ) -> Tuple[str, float]:
        """
        Execute a Python script safely
        
        Args:
            script_path: Path to the Python script
            args: Optional list of command-line arguments
            **kwargs: Command-line arguments as keyword pairs
        
        Returns:
            Tuple of (stdout, execution_time_seconds)
        """
        return safe_exec_code(
            py_path=script_path,
            args=args,
            timeout=self.timeout,
            **kwargs,
        )


def safe_exec_code(
    py_path,
    args: Optional[List[str]] = None,
    timeout: int = 600,
    validate_output: bool = False,
    expected_output_dir: Optional[str] = None,
    json_max_chars: int = 180000,
    **kwargs,
) -> Tuple[str, float]:
    """
    Execute a Python script in a subprocess
    
    Args:
        py_path: Path to the Python script
        args: Optional list of command-line arguments (alternative to kwargs)
        timeout: Execution timeout in seconds
        validate_output: If True, validate that expected output files were generated
                        (inspired by DM Insight _code_parser validation logic).
                        Checks for: stat.json, x_axis.json, y_axis.json, plot.jpg
        expected_output_dir: Directory to validate output files in.
                            If None, uses the parent directory of py_path.
        json_max_chars: Maximum total chars allowed across all JSON output files.
                        Only used when validate_output=True.
        **kwargs: Command-line arguments as keyword pairs
                  Key becomes the argument name (with -- prefix if needed)
                  Value becomes the argument value(s)
    
    Returns:
        Tuple of (stdout, execution_time_seconds)

    Raises:
        FileNotFoundError: If script doesn't exist
        ValueError: If script is not a .py file
        RuntimeError: If script execution fails (or output validation fails when validate_output=True)

        Examples:
        # 方式1: 使用 kwargs（推荐）
        safe_exec_code("script.py", input="data.csv", output_path_dir="./results")
        # 生成: python script.py --input data.csv --output_path_dir ./results
        
        safe_exec_code("eval.py", o="result.jsonl")
        # 生成: python eval.py -o result.jsonl
        
        safe_exec_code("script.py", input=["file1.csv", "file2.csv"])
        # 生成: python script.py --input file1.csv file2.csv
        
        # 方式2: 使用 args 列表
        safe_exec_code("script.py", args=["--input", "data.csv"])
        
        # 无参数执行
        safe_exec_code("script.py")
    """
    time_before = time.time()
    py_path = Path(py_path)
    
    if not py_path.is_file():
        raise FileNotFoundError(f"Script not found: {py_path}")
    if py_path.suffix.lower() != '.py':
        raise ValueError("Only .py files are allowed")
    
    cmd = [sys.executable, py_path]
    
    if args:
        cmd.extend(args)
    elif kwargs:
        for key, value in kwargs.items():
            arg_name = key if key.startswith('-') else f"--{key}"
            if isinstance(value, (list, tuple)):
                cmd.extend([arg_name, *map(str, value)])
            else:
                cmd.extend([arg_name, str(value)])
    
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout
    )

    if result.returncode != 0:
        raise RuntimeError(f"Script failed:\n{result.stderr}")

    # Optional output validation (inspired by DM Insight _code_parser)
    if validate_output:
        output_dir = Path(expected_output_dir) if expected_output_dir else py_path.parent
        _validate_code_output(output_dir, json_max_chars=json_max_chars)

    return result.stdout.strip(), time.time() - time_before


def exec_eval_function(eval_script_path, output_files):
    """
    直接导入并执行评估函数，获取返回值

    Args:
        eval_script_path: 评估脚本路径
        output_files: 输出文件列表

    Returns:
        float: 评估分数
    """
    import importlib.util

    eval_path = Path(eval_script_path)
    if not eval_path.exists():
        raise FileNotFoundError(f"Eval script not found: {eval_path}")

    spec = importlib.util.spec_from_file_location("eval_module", eval_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    if not hasattr(module, 'evaluate'):
        raise ValueError(f"Eval script must define an 'evaluate' function")

    score = module.evaluate(output_files)
    return float(score)


def _validate_code_output(output_dir: Path, json_max_chars: int = 180000) -> None:
    """
    Validate that the expected output files were generated after code execution.

    Inspired by DM Insight's _code_parser() validation logic.
    Checks for: stat.json, x_axis.json, y_axis.json, plot.jpg

    Raises:
        RuntimeError: If validation fails
    """
    if not output_dir.exists():
        raise RuntimeError(
            f"Output validation failed: output directory does not exist: {output_dir}"
        )

    json_files = [f.name for f in output_dir.glob("*.json")]
    plot_files = [f.name for f in output_dir.glob("*.jpg")] + [f.name for f in output_dir.glob("*.png")]

    missing = []
    if "stat.json" not in json_files:
        missing.append("stat.json")
    if "x_axis.json" not in json_files:
        missing.append("x_axis.json")
    if "y_axis.json" not in json_files:
        missing.append("y_axis.json")
    if not any(p.endswith(".jpg") or p.endswith(".png") for p in plot_files):
        missing.append("plot.jpg / plot.png")

    if missing:
        raise RuntimeError(
            f"Output validation failed: missing expected output files: {', '.join(missing)}. "
            f"Found JSON files: {json_files}, Found plot files: {plot_files}"
        )

    # Validate JSON file sizes
    json_lengths = []
    for fname in ["stat.json", "x_axis.json", "y_axis.json"]:
        fpath = output_dir / fname
        if fpath.exists():
            content = fpath.read_text(encoding="utf-8")
            if len(content) > json_max_chars:
                raise RuntimeError(
                    f"Output validation failed: {fname} exceeds {json_max_chars} chars "
                    f"(got {len(content)} chars)"
                )
            json_lengths.append(len(content))

    total_json_chars = sum(json_lengths)
    if total_json_chars > json_max_chars * 3:
        raise RuntimeError(
            f"Output validation failed: total JSON content ({total_json_chars} chars) "
            f"exceeds limit ({json_max_chars * 3} chars)"
        )


def extract_python_code_block(content: str) -> str:
    """
    Extract Python code block from LLM output
    
    Args:
        content: Raw LLM output content
        
    Returns:
        Extracted Python code, or fallback if not found
    """
    match = re.search(r"```python\s*(.*?)\s*```", content, re.DOTALL)
    if match:
        return match.group(1).strip()
    return content.strip()


def write_code_file(res_path: str, code: str) -> Path:
    """
    Write code to a file
    
    Args:
        res_path: Base directory path
        code: Code content to write
        
    Returns:
        Path to the written file
    """
    from tableagent.utils import get_project_root
    
    code_path = os.path.join(res_path, 'generated_code.py')
    Path(code_path).write_text(code, encoding="utf-8")
    return Path(code_path)


__all__ = [
    'CodeExecutor',
    'safe_exec_code',
    'exec_eval_function',
    'extract_python_code_block',
    'write_code_file'
]
