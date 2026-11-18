"""DeepAnalyze code-execution loop, adapted to an OpenAI-compatible gateway.

Vendored from ruc-datalab/DeepAnalyze ``deepanalyze.py`` (DeepAnalyze-8B's
official inference scaffold). The analysis protocol is unchanged: the model
emits <Analyze>/<Code>/<Answer> blocks, code is executed in the task workspace,
and the <Execute> output is fed back for the next round.

Gateway adaptations (a vLLM-served model does not need them):
- bearer auth header;
- vLLM-only request fields removed;
- the ``execute`` role becomes a user turn carrying <Execute> tags, because
  standard OpenAI-compatible endpoints accept only system/user/assistant/tool;
- a response cut by the ``</Code>`` stop sequence gets the closing tag restored;
- per-request retries and token-usage accumulation.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import time
import traceback
from pathlib import Path

import requests


class DeepAnalyzeGateway:
    def __init__(
        self,
        model_name: str,
        api_url: str,
        api_key: str,
        max_rounds: int = 30,
        max_tokens: int = 8192,
        temperature: float = 0.5,
        timeout: int = 600,
    ):
        self.model_name = model_name
        self.api_url = api_url
        self.api_key = api_key
        self.max_rounds = max_rounds
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout = timeout
        self.usage = {"input_tokens": 0, "output_tokens": 0}

    # ---- official execution semantics -----------------------------------
    def execute_code(self, code_str: str) -> str:
        stdout_capture = io.StringIO()
        stderr_capture = io.StringIO()
        try:
            with contextlib.redirect_stdout(stdout_capture), contextlib.redirect_stderr(
                stderr_capture
            ):
                exec(code_str, {})
            output = stdout_capture.getvalue()
            if stderr_capture.getvalue():
                output += stderr_capture.getvalue()
            return output
        except Exception as exec_error:
            code_lines = code_str.splitlines()
            tb_lines = traceback.format_exc().splitlines()
            error_line = None
            for line in tb_lines:
                if 'File "<string>", line' in line:
                    try:
                        error_line = int(line.split(", line ")[1].split(",")[0])
                        break
                    except (IndexError, ValueError):
                        continue
            error_message = "Traceback (most recent call last):\n"
            if error_line and 1 <= error_line <= len(code_lines):
                error_message += f'  File "<string>", line {error_line}, in <module>\n'
                error_message += f"    {code_lines[error_line - 1].strip()}\n"
            error_message += f"{type(exec_error).__name__}: {str(exec_error)}"
            if stderr_capture.getvalue():
                error_message += f"\n{stderr_capture.getvalue()}"
            return f"[Error]:\n{error_message.strip()}"

    # ---- gateway call ----------------------------------------------------
    def _post(self, messages: list[dict]) -> tuple[str, bool]:
        payload = {
            "model": self.model_name,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stop": ["</Code>"],
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        last_exc: Exception | None = None
        for attempt in range(6):
            try:
                response = requests.post(
                    self.api_url, headers=headers, json=payload, timeout=self.timeout
                )
                if response.status_code in (401, 403, 404):
                    # Auth/model errors are infrastructure for the harness:
                    # mark them so the batch retries instead of scoring a 0.
                    raise RuntimeError(f"gateway HTTP {response.status_code}: {response.text[:300]}")
                if response.status_code == 400:
                    # Measured 2026-11-15/16: the gateway intermittently returns
                    # 400 "服务可能有问题" mid-run (upstream failure or context
                    # growth). Retry with a shorter history; drop vLLM's stop
                    # parameter first because some upstreams reject it.
                    text = response.text[:300]
                    payload.pop("stop", None)
                    if len(messages) > 6:
                        del messages[1:-4]
                    payload["messages"] = messages
                    payload["max_tokens"] = min(int(payload["max_tokens"]), 4096)
                    last_exc = RuntimeError(f"gateway HTTP 400: {text}")
                    if attempt == 5:
                        break
                    time.sleep(5 * (attempt + 1))
                    continue
                response.raise_for_status()
                data = response.json()
                usage = data.get("usage") or {}
                self.usage["input_tokens"] += int(
                    usage.get("prompt_tokens") or usage.get("input_tokens") or 0
                )
                self.usage["output_tokens"] += int(
                    usage.get("completion_tokens") or usage.get("output_tokens") or 0
                )
                choice = (data.get("choices") or [{}])[0]
                ans = (choice.get("message") or {}).get("content") or ""
                finish = str(choice.get("finish_reason") or "")
                cut_by_stop = finish in ("stop", "stop_sequence") and "<Code>" in ans and "</Code>" not in ans
                return ans, cut_by_stop
            except RuntimeError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt == 4:
                    break
                time.sleep(10 * (attempt + 1))
        raise RuntimeError(f"gateway request failed after retries: {last_exc!r}")

    def generate(self, prompt: str, workspace: str) -> dict:
        original_cwd = os.getcwd()
        os.chdir(workspace)
        reasoning = ""
        messages: list[dict] = [{"role": "user", "content": prompt}]
        response_message: list[str] = []
        rounds = 0
        write_reminded = False
        try:
            for round_idx in range(self.max_rounds):
                rounds = round_idx + 1
                ans, cut_by_stop = self._post(messages)
                if cut_by_stop:
                    ans += "</Code>"
                response_message.append(ans)

                if "<Answer>" in ans:
                    deliverable = Path("prediction.csv")
                    if deliverable.is_file() and deliverable.stat().st_size > 0:
                        break
                    if not write_reminded:
                        write_reminded = True
                        messages.append({"role": "assistant", "content": ans})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "prediction.csv does not exist in the current "
                                    "working directory. Write the final answer table "
                                    "to prediction.csv NOW with a <Code> block "
                                    "(pandas to_csv), then reply with <Answer>."
                                ),
                            }
                        )
                        continue
                    break

                code_match = re.search(r"<Code>(.*?)</Code>", ans, re.DOTALL)
                if not code_match:
                    messages.append({"role": "assistant", "content": ans[:6000]})
                    if len(messages) > 9:
                        messages[:] = [messages[0]] + messages[-8:]
                    continue

                code_content = code_match.group(1).strip()
                md_match = re.search(r"```(?:python)?(.*?)```", code_content, re.DOTALL)
                code_str = md_match.group(1).strip() if md_match else code_content

                exe_output = self.execute_code(code_str)
                if len(exe_output) > 4000:
                    exe_output = exe_output[:4000] + "\n...[output truncated]"
                rounds_left = self.max_rounds - round_idx - 1
                if rounds_left <= 3:
                    exe_output += (
                        f"\n[ROUND LIMIT] You have {rounds_left} round(s) left. "
                        "Stop exploring. Write the final answer table to "
                        "prediction.csv NOW with a <Code> block, then answer."
                    )
                response_message.append(f"<Execute>\n{exe_output}\n</Execute>")
                messages.append({"role": "assistant", "content": ans[:6000]})
                messages.append(
                    {
                        "role": "user",
                        "content": f"<Execute>\n{exe_output}\n</Execute>",
                    }
                )
                if len(messages) > 9:
                    messages[:] = [messages[0]] + messages[-8:]
            reasoning = "\n".join(response_message)
        finally:
            os.chdir(original_cwd)
        return {
            "reasoning": reasoning,
            "rounds": rounds,
            "usage": dict(self.usage),
            "answer": "\n".join(response_message[-1:]),
        }
