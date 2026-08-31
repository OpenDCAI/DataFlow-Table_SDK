"""PlotCraft single-turn dataset, execution, and official-score helpers."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
import requests
from PIL import Image

from tableflow_bench.analysis.common import classify_failure, first_text, usage_metrics
from tableflow_bench.analysis.scorer import percentile


TASK_KEYS = (
    "layout_compliance",
    "chart_type_compliance",
    "visualization_requirement_fulfillment",
    "complete_task_fulfillment",
)
QUALITY_KEYS = (
    "clarity_no_overlap",
    "layout_quality",
    "color_quality",
    "text_clarity",
    "formatting_and_professional_standards",
)

JUDGE_IMAGE_MAX_SIDE = 4096
JUDGE_IMAGE_MAX_PIXELS = 16_000_000


def _judge_image_data_url(image_path: str | Path) -> tuple[str, dict[str, Any]]:
    """Encode an image for the judge, bounding pathological canvas sizes."""
    path = Path(image_path)
    with Image.open(path) as source:
        original_size = source.size
        width, height = original_size
        scale = min(
            1.0,
            JUDGE_IMAGE_MAX_SIDE / max(width, height),
            math.sqrt(JUDGE_IMAGE_MAX_PIXELS / (width * height)),
        )
        if scale >= 1.0:
            raw = path.read_bytes()
            mime = "image/png"
            transport_size = original_size
        else:
            transport_size = (max(1, round(width * scale)), max(1, round(height * scale)))
            image = source.convert("RGBA")
            image.thumbnail(transport_size, Image.Resampling.LANCZOS)
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            buffer = io.BytesIO()
            background.save(buffer, format="JPEG", quality=90, optimize=True)
            raw = buffer.getvalue()
            mime = "image/jpeg"
            transport_size = background.size
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}", {
        "judge_image_original_width": original_size[0],
        "judge_image_original_height": original_size[1],
        "judge_image_width": transport_size[0],
        "judge_image_height": transport_size[1],
        "judge_image_resized": transport_size != original_size,
        "judge_image_bytes": len(raw),
    }


def find_data_root(root: str | Path) -> Path:
    root = Path(root)
    candidates = (root / "data", root)
    for candidate in candidates:
        if candidate.is_dir() and any(candidate.glob("*/task_*.md")):
            return candidate
    raise FileNotFoundError(f"PlotCraft task directories were not found under {root}")


def parse_task_file(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    content = path.read_text(encoding="utf-8")

    def section(name: str) -> str:
        match = re.search(rf"## {re.escape(name)}\s*\n(.+?)(?=\n##|\n---|$)", content, re.S)
        return match.group(1).strip() if match else ""

    files = []
    for line in section("Files").splitlines():
        name = line.strip().lstrip("-* ").strip("`")
        if name.lower().endswith((".csv", ".xlsx")):
            files.append(name)
    stem = path.stem
    difficulty_match = re.search(r"_(simple|middle|hard)(?:_mul)?$", stem)
    difficulty = difficulty_match.group(1) if difficulty_match else "unknown"
    task_id = f"{path.parent.name}/{stem}"
    return {
        "task_id": task_id,
        "task_file": str(path),
        "dataset": path.parent.name,
        "difficulty": difficulty,
        "is_multi": stem.endswith("_mul"),
        "category": section("Category"),
        "instruction": section("Instruction"),
        "data_filenames": files,
    }


def _find_named_files(directory: Path, names: Iterable[str]) -> dict[str, Path]:
    wanted = set(names)
    found: dict[str, Path] = {}
    for path in directory.rglob("*"):
        if path.is_file() and path.name in wanted:
            found.setdefault(path.name, path)
    return found


def load_plotcraft(root: str | Path, *, require_data: bool = False) -> list[dict[str, Any]]:
    data_root = find_data_root(root)
    rows = [parse_task_file(path) for path in sorted(data_root.glob("*/task_*.md"))]
    rows = [row for row in rows if row["difficulty"] in {"simple", "middle", "hard"} and row["instruction"]]
    inventories: dict[Path, set[str]] = {}
    for row in rows:
        directory = Path(row["task_file"]).parent
        if directory not in inventories:
            inventories[directory] = {
                path.name
                for path in directory.rglob("*")
                if path.is_file() and path.suffix.lower() in {".csv", ".xlsx"}
            }
        available = inventories[directory]
        row["available_files"] = sorted(set(row["data_filenames"]) & available)
        row["missing_files"] = sorted(set(row["data_filenames"]) - available)
    if require_data:
        rows = [row for row in rows if row["data_filenames"] and not row["missing_files"]]
    return rows


def _stable_key(row: dict[str, Any], seed: int) -> str:
    return hashlib.sha256(f"{seed}:{row['task_id']}".encode()).hexdigest()


def stratified_sample(rows: Iterable[dict[str, Any]], size: int = 300, seed: int = 20260829) -> list[dict[str, Any]]:
    """Select a deterministic, difficulty-balanced PlotCraft sample."""
    rows = list(rows)
    if size < 1 or size > len(rows):
        raise ValueError(f"sample size {size} is outside 1..{len(rows)}")
    difficulties = ("simple", "middle", "hard")
    groups = {difficulty: [row for row in rows if row.get("difficulty") == difficulty] for difficulty in difficulties}
    targets = {difficulty: size // len(difficulties) for difficulty in difficulties}
    for difficulty in difficulties[: size % len(difficulties)]:
        targets[difficulty] += 1
    if any(len(groups[difficulty]) < targets[difficulty] for difficulty in difficulties):
        return sorted(rows, key=lambda row: _stable_key(row, seed))[:size]
    selected: list[dict[str, Any]] = []
    for offset, difficulty in enumerate(difficulties):
        selected.extend(sorted(groups[difficulty], key=lambda row: _stable_key(row, seed + offset))[: targets[difficulty]])
    return sorted(selected, key=lambda row: _stable_key(row, seed + 10))


def materialize_task(task: dict[str, Any], destination: str | Path) -> tuple[Path, list[Path]]:
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    source_dir = Path(task["task_file"]).parent
    found = _find_named_files(source_dir, task.get("data_filenames") or [])
    missing = sorted(set(task.get("data_filenames") or []) - set(found))
    if missing:
        raise FileNotFoundError(f"PlotCraft data files missing for {task['task_id']}: {missing}")
    task_copy = destination / Path(task["task_file"]).name
    shutil.copy2(task["task_file"], task_copy)
    paths: list[Path] = []
    for name in task.get("data_filenames") or []:
        target = destination / name
        shutil.copy2(found[name], target)
        paths.append(target)
    return destination, paths


def data_preview(
    path: str | Path,
    max_rows: int = 5,
    max_columns: int = 24,
    max_chars: int = 8000,
) -> str:
    path = Path(path)
    frame = pd.read_csv(path) if path.suffix.lower() == ".csv" else pd.read_excel(path)
    columns = list(frame.columns)
    visible_columns = columns[:max_columns]
    omitted_columns = len(columns) - len(visible_columns)
    visible_rows = 0 if len(columns) > 48 else min(max_rows, len(frame))
    lines = [
        f"Dataset: {path.name}",
        f"Shape: {frame.shape}",
        f"Columns: {visible_columns}"
        + (f" (+{omitted_columns} omitted; inspect the file for the complete schema)" if omitted_columns else ""),
        "",
        "Data types:",
        *(f"  {column}: {frame.dtypes[column]}" for column in visible_columns),
        "",
        (
            f"First {visible_rows} rows:"
            if visible_rows
            else "Rows omitted from inline preview for this wide table; inspect the complete file when needed."
        ),
        frame.loc[:, visible_columns].head(visible_rows).to_string(index=False) if visible_rows else "",
    ]
    preview = "\n".join(lines)
    if len(preview) > max_chars:
        preview = preview[:max_chars].rstrip() + "\n[preview truncated; inspect the complete file in the task directory]"
    return preview


def generation_prompt(task: dict[str, Any], paths: list[Path], experiment: str) -> str:
    chunks = [
        "# Task",
        f"Category: {task.get('category', '')}",
        f"Instruction: {task.get('instruction', '')}",
        "",
        "# Data",
    ]
    per_file_budget = min(8000, max(1500, 24000 // max(1, len(paths))))
    for path in paths:
        chunks.extend((f"## {path.name}", data_preview(path, max_chars=per_file_budget), ""))
    chunks.extend(
        (
            "All data files are in the current task directory. Use relative filenames so the code is portable.",
            "Do not execute the generated visualization or perform exhaustive data analysis during generation; "
            "the benchmark harness will execute the returned code. Read files only when essential to produce valid code.",
            "Do not access the network. Produce only executable Python code in one fenced block.",
            f"Benchmark experiment: {experiment}",
        )
    )
    return "\n".join(chunks)


def extract_python_code(text: str) -> str:
    for pattern in (r"```python\s*\n(.*?)\n```", r"```\s*\n(.*?)\n```"):
        match = re.search(pattern, text or "", re.S | re.I)
        if match:
            return match.group(1).strip()
    stripped = (text or "").strip()
    return stripped if re.search(r"\b(?:import|from)\s+\w+", stripped) else ""


def execute_plot_code(code: str, task_dir: str | Path, artifact_dir: str | Path, timeout_s: int = 120) -> dict[str, Any]:
    task_dir = Path(task_dir)
    artifact_dir = Path(artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    code_path = artifact_dir / "generated.py"
    image_path = artifact_dir / "generated.png"
    raw_path = json.dumps(str(image_path.resolve()))
    wrapped = (
        code.rstrip()
        + "\n\n# Benchmark-side noninteractive capture.\n"
        + "import matplotlib.pyplot as _plotcraft_plt\n"
        + f"if _plotcraft_plt.get_fignums() and not __import__('pathlib').Path({raw_path}).is_file():\n"
        + f"    _plotcraft_plt.savefig({raw_path}, dpi=160, bbox_inches='tight', facecolor='white')\n"
    )
    code_path.write_text(wrapped, encoding="utf-8")
    safe_env = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str((artifact_dir / ".mplconfig").resolve()),
    }
    started = time.perf_counter()
    try:
        process = subprocess.run(
            [sys.executable, str(code_path.resolve())],
            cwd=task_dir,
            env=safe_env,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
        returncode = process.returncode
        stdout = process.stdout[-8000:]
        stderr = process.stderr[-8000:]
    except subprocess.TimeoutExpired as exc:
        returncode = -1
        stdout = first_text(exc.stdout)[-8000:]
        stderr = first_text(exc.stderr)[-8000:]
    if not image_path.is_file():
        candidates = sorted(task_dir.rglob("*.png"), key=lambda path: path.stat().st_mtime, reverse=True)
        if candidates:
            shutil.copy2(candidates[0], image_path)
    plot_generated = image_path.is_file() and image_path.stat().st_size > 0
    return {
        "code_path": str(code_path),
        "image_path": str(image_path) if plot_generated else None,
        "execution_success": returncode == 0,
        "plot_generated": plot_generated,
        "execution_returncode": returncode,
        "execution_stdout": stdout,
        "execution_stderr": stderr,
        "execution_ms": int((time.perf_counter() - started) * 1000),
    }


def empty_evaluation() -> dict[str, Any]:
    return {
        "task_compliance": {key: {"score": 0, "reason": ""} for key in TASK_KEYS},
        "chart_quality": {key: {"score": 0, "reason": ""} for key in QUALITY_KEYS},
        "improvement_suggestions": "",
    }


def parse_evaluation(text: str) -> dict[str, Any] | None:
    candidates = [(text or "").strip()]
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S | re.I)
    if fenced:
        candidates.insert(0, fenced.group(1))
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if start >= 0 and end > start:
        candidates.append((text or "")[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and isinstance(value.get("task_compliance"), dict) and isinstance(value.get("chart_quality"), dict):
            return value
    return None


def calculate_scores(evaluation: dict[str, Any] | None) -> dict[str, Any]:
    evaluation = evaluation or empty_evaluation()

    def bounded(section: str, key: str, maximum: int) -> int:
        try:
            value = int((evaluation.get(section, {}).get(key, {}) or {}).get("score", 0))
        except (TypeError, ValueError):
            value = 0
        return min(maximum, max(0, value))

    task_scores = {key: bounded("task_compliance", key, 1) for key in TASK_KEYS}
    quality_scores = {key: bounded("chart_quality", key, 2) for key in QUALITY_KEYS}
    task_total = sum(task_scores.values())
    quality_total = sum(quality_scores.values())
    return {
        "task_compliance_scores": task_scores,
        "chart_quality_scores": quality_scores,
        "task_compliance_total": task_total,
        "task_compliance_pass_rate": task_total / len(TASK_KEYS),
        "chart_quality_total": quality_total,
        "chart_quality_avg_score": quality_total / len(QUALITY_KEYS),
        "plotcraft_score": (task_total + quality_total) / (len(TASK_KEYS) + 2 * len(QUALITY_KEYS)),
    }


def _openai_base(url: str) -> str:
    base = url.rstrip("/")
    return base if base.endswith("/v1") else base + "/v1"


def judge_plot(
    task: dict[str, Any],
    image_path: str | Path,
    *,
    api_url: str,
    api_key: str,
    model: str,
    prompt: str,
    timeout_s: int = 240,
) -> dict[str, Any]:
    image_url, image_metrics = _judge_image_data_url(image_path)
    task_prompt = f"# Task\nCategory: {task.get('category', '')}\nInstruction: {task.get('instruction', '')}"
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"**Task Prompt**:\n{task_prompt}\n\n**Generated Chart**: Please evaluate the following chart image."},
                    {"type": "image_url", "image_url": {"url": image_url, "detail": "high"}},
                ],
            },
        ],
        "max_tokens": 4096,
        "temperature": 0,
    }
    started = time.perf_counter()
    try:
        response = requests.post(
            _openai_base(api_url) + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
            timeout=timeout_s,
        )
        if response.status_code >= 400:
            detail = f"HTTP {response.status_code}: {response.text[:500]}"
            return {
                "failure_type": classify_failure(detail),
                "error": detail,
                "judge_ms": int((time.perf_counter() - started) * 1000),
                **image_metrics,
            }
        payload = response.json()
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        return {
            "failure_type": classify_failure(detail),
            "error": detail,
            "judge_ms": int((time.perf_counter() - started) * 1000),
            **image_metrics,
        }
    message = ((payload.get("choices") or [{}])[0].get("message") or {})
    text = first_text(message.get("content"))
    evaluation = parse_evaluation(text)
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    normalized_usage = {
        **usage,
        "input_tokens": int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0),
        "output_tokens": int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0),
    }
    judge_usage = usage_metrics(normalized_usage, model)
    return {
        "failure_type": None if evaluation is not None else "judge_parse_error",
        "evaluation": evaluation or empty_evaluation(),
        "judge_response": text,
        "judge_ms": int((time.perf_counter() - started) * 1000),
        "judge_input_tokens": judge_usage["input_tokens"],
        "judge_output_tokens": judge_usage["output_tokens"],
        "judge_cost_usd": judge_usage["cost_usd"],
        "judge_gateway_cost_usd": judge_usage["gateway_cost_usd"],
        "judge_cost_rate_source": judge_usage["cost_rate_source"],
        **image_metrics,
    }


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def mean(key: str) -> float:
        values = [float(row[key]) for row in rows if isinstance(row.get(key), (int, float))]
        return sum(values) / len(values) if values else 0.0

    durations = [float(row["duration_ms"]) for row in rows if isinstance(row.get("duration_ms"), (int, float))]
    return {
        "tasks": len(rows),
        "completed": sum(int(not row.get("failure_type")) for row in rows),
        "failed": sum(int(bool(row.get("failure_type"))) for row in rows),
        "code_generation_rate": mean("code_generated"),
        "execution_success_rate": mean("execution_success"),
        "plot_generation_rate": mean("plot_generated"),
        "task_compliance_pass_rate": mean("task_compliance_pass_rate"),
        "chart_quality_avg_score": mean("chart_quality_avg_score"),
        "plotcraft_score": mean("plotcraft_score"),
        "latency_ms_mean": mean("duration_ms"),
        "latency_ms_p50": percentile(durations, 50),
        "latency_ms_p95": percentile(durations, 95),
        "generation_cost_usd": sum(float(row.get("generation_cost_usd", 0) or 0) for row in rows),
        "judge_cost_usd": sum(float(row.get("judge_cost_usd", 0) or 0) for row in rows),
        "judge_gateway_cost_usd": sum(float(row.get("judge_gateway_cost_usd", 0) or 0) for row in rows),
        "cost_usd": sum(float(row.get("cost_usd", 0) or 0) for row in rows),
        "gateway_cost_usd": sum(float(row.get("gateway_cost_usd", 0) or 0) for row in rows),
        "input_tokens": sum(int(row.get("input_tokens", 0) or 0) for row in rows),
        "output_tokens": sum(int(row.get("output_tokens", 0) or 0) for row in rows),
        "cache_read_input_tokens": sum(int(row.get("cache_read_input_tokens", 0) or 0) for row in rows),
        "cache_creation_input_tokens": sum(int(row.get("cache_creation_input_tokens", 0) or 0) for row in rows),
        "judge_input_tokens": sum(int(row.get("judge_input_tokens", 0) or 0) for row in rows),
        "judge_output_tokens": sum(int(row.get("judge_output_tokens", 0) or 0) for row in rows),
        "failure_types": dict(Counter(row.get("failure_type") for row in rows if row.get("failure_type"))),
    }
