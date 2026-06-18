"""
Extraction CLI - 数据取数工作流命令行接口
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import time
import traceback
from pathlib import Path
from typing import List, Optional, Set

from tableagent.core import load_config, set_config_path
from tableagent.logger import get_logger

from tableflows.extraction.runner import ExtractionRunner, ExtractionResult

logger = get_logger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="TableAgent Extraction - 数据取数工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python -m tableflows.extraction.cli --task Q0001
  python -m tableflows.extraction.cli --tasks Q0001 Q0002
  python -m tableflows.extraction.cli --task-range 1 10 --execution-strategy core
        """,
    )
    parser.add_argument("--task", type=str, help="运行单个任务，例如 Q0001")
    parser.add_argument("--tasks", nargs="+", type=str, help="运行多个任务")
    parser.add_argument("--task-range", nargs=2, type=int, metavar=("START", "END"), help="运行任务范围")
    parser.add_argument("--model", type=str, default="gpt-4o", help="LLM 模型名称")
    parser.add_argument("--score-threshold", type=float, default=0.0, help="评分阈值")
    parser.add_argument(
        "--execution-strategy",
        type=str,
        default="core",
        choices=["auto", "legacy", "ega", "smoke", "native", "smart", "core"],
        help="执行策略（默认 core；legacy 为外部 SQLBot 备用路径）",
    )
    parser.add_argument(
        "--output-mode",
        type=str,
        default="data",
        choices=["qa", "data"],
        help="输出模式",
    )
    parser.add_argument(
        "--data-format",
        type=str,
        default="csv",
        choices=["json", "markdown", "csv", "dict"],
        help="输出数据格式",
    )
    parser.add_argument("--output-path", type=str, default="extraction_outcome", help="输出目录名称")
    parser.add_argument("--trajectory-dir", type=str, default="./trajectories", help="轨迹保存目录")
    parser.add_argument(
        "--input-path",
        type=str,
        default="NL2Query",
        choices=["NL2Query"],
        help="输入数据类型",
    )
    return parser.parse_args()


def resolve_task_selection(args: argparse.Namespace) -> tuple[Optional[Set[str]], str]:
    selected_tasks: Optional[Set[str]] = None
    selected_tasks_str = ""

    if args.task:
        selected_tasks = {args.task}
        selected_tasks_str = args.task
    elif args.task_range:
        start, end = args.task_range
        if start > end:
            raise ValueError("--task-range START must be <= END")
        selected_tasks = {f"Q{num:04d}" for num in range(start, end + 1)}
        selected_tasks_str = f"{start}-{end}"
    elif args.tasks:
        selected_tasks = set(args.tasks)
        selected_tasks_str = "_".join(args.tasks[:5])
        if len(args.tasks) > 5:
            selected_tasks_str += "_etc"
    else:
        selected_tasks_str = "all"

    return selected_tasks, selected_tasks_str


def setup_output_directory(args: argparse.Namespace) -> str:
    if not os.path.exists("outcomes"):
        os.mkdir("outcomes")

    output_root = f"outcomes/{args.output_path}_{args.model}_{args.input_path}_{args.execution_strategy}"
    os.makedirs(output_root, exist_ok=True)
    return output_root


async def run_single_task(
    task_dir: Path,
    runner: ExtractionRunner,
    output_root_path: str,
    args: argparse.Namespace,
) -> Optional[ExtractionResult]:
    task_name = task_dir.name
    logger.info(f"🚀 启动取数任务: {task_name}")

    task_meta_path = task_dir / "task_meta.json"
    if not task_meta_path.exists():
        logger.warning(f"⚠️ {task_name} 缺少 task_meta.json，跳过")
        return None

    with open(task_meta_path, "r", encoding="utf-8") as f:
        task_data = json.load(f)

    question = task_data.get("question_en") or task_data.get("question") or task_data.get("target_en", "")
    if not question:
        logger.warning(f"⚠️ {task_name} 缺少问题字段，跳过")
        return None

    datasource_specs_path = task_dir / "datasource_specs.json"
    eval_path = task_dir / "eval.py"
    datasource_specs = None
    raw_paths = list((task_dir / "raw").glob("*"))
    if datasource_specs_path.exists():
        datasource_specs = json.loads(datasource_specs_path.read_text(encoding="utf-8"))
    elif not raw_paths:
        logger.warning(f"⚠️ {task_name} 既没有 datasource_specs.json 也没有 raw 文件，跳过")
        return None

    start_ts = time.perf_counter()
    try:
        result = await runner.run(
            task=question,
            datasource_specs=datasource_specs,
            input_files=raw_paths if not datasource_specs else None,
            output_mode=task_data.get("output_mode", args.output_mode),
            data_format=task_data.get("data_format", args.data_format),
            execution_strategy=task_data.get("execution_strategy", args.execution_strategy),
            output_dir=output_root_path,
            task_name=task_name,
            eval_script=eval_path if eval_path.exists() else None,
            score_rule=task_data.get("score_rule", ""),
        )
        return result
    except Exception as exc:
        tb = traceback.format_exc()
        logger.error(f"任务 {task_name} 执行异常: {exc}")
        logger.error(f"Traceback:\n{tb}")
        return None
    finally:
        elapsed = time.perf_counter() - start_ts
        logger.info(f"⏱️ 任务 {task_name} 耗时: {elapsed:.3f}s ({str(datetime.timedelta(seconds=int(elapsed)))})")


async def main_async():
    args = parse_args()

    workflow_dir = Path(__file__).parent
    config_path = str(workflow_dir / "config.yaml")
    set_config_path(config_path)
    config = load_config()

    task_root_path = config["paths"]["task_root_path"]
    if not os.path.isabs(task_root_path):
        task_root_path = os.path.normpath(os.path.join(workflow_dir, task_root_path))
    task_root_path = Path(task_root_path) / args.input_path

    selected_tasks, selected_tasks_str = resolve_task_selection(args)
    output_root_path = setup_output_directory(args)

    runner = ExtractionRunner(
        model=args.model,
        score_threshold=args.score_threshold,
        output_mode=args.output_mode,
        data_format=args.data_format,
        execution_strategy=args.execution_strategy,
        output_dir=output_root_path,
        trajectory_dir=args.trajectory_dir,
    )

    logger.info(f"📂 任务目录: {task_root_path}")
    logger.info(f"📁 输出目录: {output_root_path}")
    logger.info(f"🎯 选中任务: {selected_tasks_str}")
    logger.info(f"🤖 模型: {args.model}")
    logger.info(f"🧭 执行策略: {args.execution_strategy}")

    results: List[ExtractionResult] = []
    for task_dir in task_root_path.iterdir():
        if not task_dir.is_dir():
            continue

        task_code = task_dir.name.split("_")[0]
        if selected_tasks is not None and task_code not in selected_tasks:
            continue

        result = await run_single_task(task_dir, runner, output_root_path, args)
        if result:
            results.append(result)

    success_count = sum(1 for item in results if item.success)
    logger.info(f"\n{'=' * 50}")
    logger.info(f"📊 取数完成: {success_count}/{len(results)} 任务成功")
    logger.info(f"{'=' * 50}")


def main():
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
