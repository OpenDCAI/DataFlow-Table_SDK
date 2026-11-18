#!/usr/bin/env python3
"""Run MetaGPT's DataInterpreter role on one task payload."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

_PIPELINE_ROOT = Path(__file__).resolve().parents[3]
if str(_PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_PIPELINE_ROOT))

MARKER = "__RESULT__"


def _extract_code(text: str) -> str:
    """Extract Python from normal, unclosed, or bare code responses."""
    import re

    t = str(text)
    match = re.search(r"```(?:python)?\s*(.*?)```", t, re.S)
    if match:
        return match.group(1).strip()
    match = re.search(r"```(?:python)?\s*(.*)$", t, re.S)
    if match:
        return match.group(1).strip()
    if any(token in t for token in ("import ", "def ", "print(", "pd.", "to_csv")):
        return t.strip()
    return ""

CONFIG_TEMPLATE = """llm:
  api_type: openai
  model: {model}
  base_url: {base_url}
  api_key: {api_key}
  max_token: 8192
  temperature: 0.0
  stream: false
  timeout: 600
"""


def main() -> None:
    payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    workspace = Path(payload["workspace"])
    run_dir = workspace.parent
    result = {"usage": {}, "error": "", "infra": False}

    # MetaGPT resolves ~/.metagpt/config2.yaml at import time, so isolate the
    # HOME before importing it. The key stays on disk only inside the run dir.
    home = run_dir / "mg_home"
    config_dir = home / ".metagpt"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "config2.yaml"
    config_path.write_text(
        CONFIG_TEMPLATE.format(
            model=payload["model"],
            base_url=payload["base_url"],
            api_key=os.environ["DF_API_KEY"],
        ),
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    os.environ["HOME"] = str(home)
    os.chdir(workspace)

    try:
        from metagpt.roles.di.data_interpreter import DataInterpreter

        async def _run() -> dict:
            from metagpt.provider.base_llm import BaseLLM

            raw_responses: list[dict] = []
            _orig_aask = BaseLLM.aask

            async def _logged_aask(self, msg, *args, **kwargs):
                rsp = await _orig_aask(self, msg, *args, **kwargs)
                if len(raw_responses) < 20:
                    raw_responses.append(
                        {
                            "prompt_head": str(msg)[:240],
                            "response": str(rsp)[:3000],
                        }
                    )
                return rsp

            BaseLLM.aask = _logged_aask
            use_plan = os.environ.get("DF_METAGPT_USE_PLAN", "1") != "0"
            role = DataInterpreter(
                react_mode="plan_and_act" if use_plan else "react",
                max_react_loop=12,
            )
            await role.run(payload["prompt"])
            deliverable = workspace / "prediction.csv"
            try:
                memory = [str(m.content)[:1200] for m in role.rc.memory.get()[-6:]]
            except Exception:
                memory = []
            rescue_ran = False
            contract_issues = None
            contract_repaired = False
            contract_error = ""
            if not (deliverable.is_file() and deliverable.stat().st_size > 0):
                # The plan-and-act loop often ends after exploration: the
                # model's final code cell is empty because CodeParser rejects
                # prose responses, and the role's kernel is terminated. A
                # direct, strict code-generation finalizer using MetaGPT's LLM
                # plus a fresh ExecuteNbCode is the deliverable enforcement.
                rescue_ran = True
                from metagpt.actions.di.execute_nb_code import ExecuteNbCode

                def _prompt(error: str = "") -> str:
                    notes = "\n".join(memory[-2:])[:1800]
                    text = (
                        "You are a Python data analyst working in the current "
                        "working directory; task files are under context/.\n\n"
                        f"Question: {payload['question']}\n\n"
                        "Compute the final answer from the context/ files. Your "
                        "code MUST write the complete result table to "
                        "`prediction.csv` in the current working directory "
                        "(UTF-8, header row, ALL result rows). Do not print the "
                        "answer instead of saving it.\n"
                        "Output ONLY one Python code block (```python ... ```). "
                        "Do not explain or answer in prose.\n"
                    )
                    if notes:
                        text += f"\nEarlier exploration notes:\n{notes}\n"
                    if error:
                        text += (
                            f"\nThe previous attempt failed: {error}\n"
                            "Write corrected Python code only."
                        )
                    return text

                executor = ExecuteNbCode(timeout=600)
                last_error = ""
                try:
                    await executor.build()
                    for _attempt in range(3):
                        rsp = await role.llm.aask(
                            _prompt(last_error),
                            system_msgs=["You output only Python code."],
                        )
                        code = _extract_code(rsp)
                        if not code:
                            last_error = (
                                "No Python code block found; output only "
                                "```python ... ```."
                            )
                            continue
                        result_text, _success = await executor.run(code)
                        if deliverable.is_file() and deliverable.stat().st_size > 0:
                            break
                        last_error = (
                            "prediction.csv was not created. "
                            + str(result_text)[-1200:]
                        )
                    if deliverable.is_file() and deliverable.stat().st_size > 0:
                        # MetaGPT has no delivery-contract verification. The
                        # finalizer fixes file creation, but measured failures
                        # are dominated by extra columns / empty or full-table
                        # rows. Apply the same question-derived contract used
                        # by the in-house system, then one code repair.
                        try:
                            from dataspace_pipeline.answer_contract import (
                                _CONTRACT_SYSTEM,
                                build_repair_feedback,
                                check_delivery,
                                parse_contract,
                                read_delivery_shape,
                            )

                            rsp = await role.llm.aask(
                                f"Question: {payload['question']}",
                                system_msgs=[_CONTRACT_SYSTEM],
                            )
                            contract = parse_contract(str(rsp))
                            if contract:
                                contract_issues = check_delivery(
                                    contract, read_delivery_shape(deliverable)
                                )
                                if contract_issues:
                                    repair_prompt = (
                                        "You already wrote prediction.csv, but it fails "
                                        "the deliverable contract:\n"
                                        + build_repair_feedback(
                                            contract_issues, contract
                                        )
                                        + "\nRewrite prediction.csv now, preserving the "
                                        "computed answer and fixing ONLY the columns/rows/"
                                        "shape issues. Output ONLY one Python code block "
                                        "(```python ... ```)."
                                    )
                                    rsp2 = await role.llm.aask(
                                        repair_prompt,
                                        system_msgs=["You output only Python code."],
                                    )
                                    repair_code = _extract_code(rsp2)
                                    if repair_code:
                                        await executor.run(repair_code)
                                        contract_repaired = True
                        except Exception as exc:
                            contract_error = f"{type(exc).__name__}: {exc}"[:300]
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                finally:
                    try:
                        await executor.terminate()
                    except Exception:
                        pass
            cm = role.llm.cost_manager
            input_tokens = int(getattr(cm, "total_prompt_tokens", 0) or 0)
            output_tokens = int(getattr(cm, "total_completion_tokens", 0) or 0)
            return {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "memory_tail": memory,
                "raw_code_responses": raw_responses,
                "rescue_ran": rescue_ran,
                "use_plan": use_plan,
                "contract_issues": contract_issues,
                "contract_repaired": contract_repaired,
                "contract_error": contract_error,
            }

        out = asyncio.run(_run())
        result["usage"] = {
            "input_tokens": out.pop("input_tokens", 0),
            "output_tokens": out.pop("output_tokens", 0),
        }
        result.update(out)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:800]
        text = result["error"].lower()
        result["infra"] = any(
            token in text
            for token in (
                "401", "403", "429", "500", "502", "503", "504", "invalid token",
                "unauthorized", "rate limit", "connection", "timeout", "timed out",
                "authenticationerror", "apiconnectionerror", "ratelimiterror",
                "model_not_found", "no available channel",
            )
        )
    print(MARKER + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
