"""
Bridge layer that invokes the external sqlbot repository in its own conda environment.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Sequence


@dataclass
class SqlBotBridgeConfig:
    repo_path: str
    python_executable: str
    model: str
    api_base: str
    api_key: str
    disable_bootstrap: bool = True
    disable_learning: bool = True
    verbose: bool = False
    timeout_seconds: float = 30.0


class SqlBotBridge:
    def __init__(self, config: SqlBotBridgeConfig):
        self.config = config

    async def run(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        primary_datasource_id: int,
        selected_datasource_ids: Sequence[int],
        output_mode: str,
        data_format: str,
        execution_strategy: str,
    ) -> Dict[str, Any]:
        entry_script = Path(__file__).with_name("sqlbot_subprocess_entry.py").resolve()
        repo_path = Path(self.config.repo_path).resolve()
        python_executable = Path(self.config.python_executable).resolve()

        if not repo_path.exists():
            raise FileNotFoundError(f"SQLBot repo path not found: {repo_path}")
        if not python_executable.exists():
            raise FileNotFoundError(f"SQLBot python executable not found: {python_executable}")

        payload = {
            "repo_path": str(repo_path),
            "question": question,
            "datasource_specs": list(datasource_specs),
            "primary_datasource_id": int(primary_datasource_id),
            "selected_datasource_ids": list(selected_datasource_ids),
            "output_mode": output_mode,
            "data_format": data_format,
            "execution_strategy": execution_strategy,
            "model": self.config.model,
            "api_base": self.config.api_base,
            "api_key": self.config.api_key,
            "disable_bootstrap": self.config.disable_bootstrap,
            "disable_learning": self.config.disable_learning,
            "verbose": self.config.verbose,
        }

        with tempfile.TemporaryDirectory(prefix="tableflows_sqlbot_bridge_") as temp_dir:
            payload_path = Path(temp_dir) / "payload.json"
            result_path = Path(temp_dir) / "result.json"
            payload_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

            process = await asyncio.create_subprocess_exec(
                str(python_executable),
                str(entry_script),
                "--payload",
                str(payload_path),
                "--result-file",
                str(result_path),
                cwd=str(repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=os.environ.copy(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=self.config.timeout_seconds,
                )
            except asyncio.TimeoutError:
                process.kill()
                await process.communicate()
                raise RuntimeError(
                    f"SQLBot bridge timed out after {self.config.timeout_seconds:.1f}s."
                )

            if process.returncode != 0:
                stderr_text = (stderr or b"").decode("utf-8", errors="replace")
                stdout_text = (stdout or b"").decode("utf-8", errors="replace")
                raise RuntimeError(
                    "SQLBot bridge subprocess failed.\n"
                    f"stdout:\n{stdout_text}\n"
                    f"stderr:\n{stderr_text}"
                )

            if not result_path.exists():
                raise RuntimeError("SQLBot bridge did not produce a result file.")

            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["stdout"] = (stdout or b"").decode("utf-8", errors="replace").strip()
            result["stderr"] = (stderr or b"").decode("utf-8", errors="replace").strip()
            return result
