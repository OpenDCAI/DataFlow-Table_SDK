"""Public entry-point for the dataflow_analysis framework.

Mirrors the legacy `InsightEntry.analyze_folder` interface but returns the
structured dict described in the README:

    {
      "synthesized_insights": [],
      "raw_insights": [],
      "summary": "",
      "detailed_appendix": {},
      "meta": {},
      "_meta": {}
    }
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .agents.orchestrator import RunArtifacts, run_orchestrator
from .config import (
    DEFAULT_BASE_SAVEDIR,
    DEFAULT_FALLBACK_MODEL,
    DEFAULT_MAX_TURNS,
    DEFAULT_MODEL,
    DEFAULT_PERMISSION_MODE,
    DEFAULT_SUBAGENT_MAX_TURNS,
    RunConfig,
)
from .utils.data_reader import folder_signature, list_inputs, resolve_flag_dir
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


def _serialize_artifacts(artifacts: RunArtifacts) -> Dict[str, Any]:
    return {
        "tool_calls": list(artifacts.tool_calls),
        "tool_call_count": len(artifacts.tool_calls),
        "usage": dict(artifacts.usage),
        "cost_usd": float(artifacts.cost_usd),
        "duration_ms": int(artifacts.duration_ms),
        "num_turns": int(artifacts.num_turns),
        "repaired": bool(artifacts.repaired),
        "parse_error": artifacts.parse_error,
        "final_text_chars": len(artifacts.final_text or ""),
    }


def _persist(savedir: Path, payload: Dict[str, Any], artifacts: RunArtifacts) -> None:
    savedir.mkdir(parents=True, exist_ok=True)
    try:
        with open(savedir / "result.json", "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
        with open(savedir / "transcript.json", "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "transcript": artifacts.transcript,
                    "final_text": artifacts.final_text,
                    "tool_calls": artifacts.tool_calls,
                },
                fh,
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        with open(savedir / "usage.json", "w", encoding="utf-8") as fh:
            json.dump(
                _serialize_artifacts(artifacts), fh, ensure_ascii=False, indent=2
            )
    except Exception as exc:
        logger.warning("persist failed: %s", exc)


class InsightEntry:
    """Drop-in replacement for the legacy LangGraph-based InsightEntry."""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        base_savedir: str = DEFAULT_BASE_SAVEDIR,
        fallback_model: Optional[str] = DEFAULT_FALLBACK_MODEL,
        max_turns: int = DEFAULT_MAX_TURNS,
        subagent_max_turns: int = DEFAULT_SUBAGENT_MAX_TURNS,
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        output_mode: str = "detailed",
        allowed_tools: Optional[List[str]] = None,
        disallowed_tools: Optional[List[str]] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> None:
        setup_logging()
        cfg_kwargs: Dict[str, Any] = {
            "model_name": model_name,
            "fallback_model": fallback_model,
            "base_savedir": base_savedir,
            "max_turns": max_turns,
            "subagent_max_turns": subagent_max_turns,
            "permission_mode": permission_mode,
            "output_mode": output_mode,
            "extra_env": dict(extra_env or {}),
        }
        if allowed_tools is not None:
            cfg_kwargs["allowed_tools"] = list(allowed_tools)
        if disallowed_tools is not None:
            cfg_kwargs["disallowed_tools"] = list(disallowed_tools)
        self.config = RunConfig(**cfg_kwargs)

    def analyze_folder(
        self,
        data_folder: str,
        use_meta_goal: bool = True,
        output_mode: Optional[str] = None,
        include_background: bool = True,
    ) -> Dict[str, Any]:
        """Analyze one flag folder and return the documented dict schema."""

        cfg = RunConfig(**self.config.__dict__)
        if output_mode:
            cfg.output_mode = output_mode

        flag_name, meta = folder_signature(data_folder)
        if not use_meta_goal:
            meta = dict(meta or {})
            meta.pop("goal", None)
            meta.pop("question", None)

        inputs = [it.to_dict() for it in list_inputs(data_folder)]
        resolved = str(resolve_flag_dir(data_folder))
        logger.info(
            "analysis start: model=%s, folder=%s, inputs=%d, types=%s",
            cfg.model_name, resolved, len(inputs),
            [it.get("type", "?") for it in inputs],
        )
        started = time.time()
        try:
            payload, artifacts = asyncio.run(
                run_orchestrator(resolved, meta if include_background else {}, cfg)
            )
        except RuntimeError as exc:
            if "asyncio.run() cannot be called" in str(exc):
                loop = asyncio.new_event_loop()
                try:
                    payload, artifacts = loop.run_until_complete(
                        run_orchestrator(
                            resolved,
                            meta if include_background else {},
                            cfg,
                        )
                    )
                finally:
                    loop.close()
            else:
                raise
        duration = time.time() - started

        result: Dict[str, Any] = dict(payload)
        result["meta"] = meta or {}
        result["_meta"] = {
            "flag": flag_name,
            "model": cfg.model_name,
            "fallback_model": cfg.fallback_model,
            "output_mode": cfg.output_mode,
            "permission_mode": cfg.permission_mode,
            "duration_seconds": round(duration, 3),
            "inputs": inputs,
            "artifacts": _serialize_artifacts(artifacts),
        }

        savedir = cfg.savedir_for_flag(flag_name)
        _persist(savedir, result, artifacts)

        # Render a downloadable Markdown report from the persisted result.json.
        # Best-effort: a report failure must not break the analysis result.
        try:
            from .reports.report_builder import build_report

            logger.info("analysis generating report...")
            report_path = build_report(str(savedir))
            result["_meta"]["report_path"] = report_path
        except Exception as exc:  # pragma: no cover - rendering is non-critical
            logger.warning("report generation failed: %s", exc)

        logger.info(
            "analysis done: insights=%d, duration=%.1fs, parse_error=%s, savedir=%s",
            len(result.get("synthesized_insights") or []),
            duration,
            artifacts.parse_error,
            savedir,
        )
        return result


def main() -> None:  # pragma: no cover - manual smoke harness
    import argparse

    parser = argparse.ArgumentParser(description="dataflow_analysis smoke runner")
    parser.add_argument("folder", help="path to a flag folder or its output dir")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--output-mode", default="detailed")
    args = parser.parse_args()

    entry = InsightEntry(model_name=args.model, output_mode=args.output_mode)
    out = entry.analyze_folder(args.folder)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":  # pragma: no cover
    main()
