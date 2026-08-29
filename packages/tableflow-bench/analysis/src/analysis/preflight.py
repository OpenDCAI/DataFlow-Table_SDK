"""Dataset and API preflight helpers for the standalone analysis benchmark."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class ApiConfig:
    url: str
    key: str
    model: str = "claude-sonnet-5"

    @property
    def openai_base_url(self) -> str:
        return self.url if self.url.rstrip("/").endswith("/v1") else f"{self.url.rstrip('/')}/v1"

    def sdk_environment(self) -> dict[str, str]:
        return {
            "DF_API_URL": self.openai_base_url,
            "DF_API_KEY": self.key,
            "DF_MODEL": self.model,
            "ANTHROPIC_API_KEY": self.key,
            "DF_API_PROTOCOL": "openai",
            "OPENAI_API_BASE": self.openai_base_url,
            "OPENAI_BASE_URL": self.openai_base_url,
            "OPENAI_API_KEY": self.key,
        }


def api_config_from_env(environ: dict[str, str] | None = None) -> ApiConfig:
    env = os.environ if environ is None else environ
    url = (env.get("TABLE_API_URL") or env.get("DF_API_URL") or "").strip().rstrip("/")
    key = (env.get("TABLE_API_KEY") or env.get("DF_API_KEY") or "").strip()
    model = (env.get("TABLE_MODEL") or env.get("DF_MODEL") or "claude-sonnet-5").strip()
    if not url or not key:
        raise ValueError("Set TABLE_API_URL and TABLE_API_KEY before a benchmark run")
    return ApiConfig(url=url, key=key, model=model)


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_dabench(root: str | Path) -> list[dict[str, Any]]:
    root = Path(root)
    questions = {int(row["id"]): row for row in _jsonl(root / "da-dev-questions.jsonl")}
    labels = {int(row["id"]): row for row in _jsonl(root / "da-dev-labels.jsonl")}
    if set(questions) != set(labels):
        raise ValueError("DABench question/label ids do not match")
    return [{**questions[task_id], "label": labels[task_id]} for task_id in sorted(questions)]


def load_t2rbench(root: str | Path) -> list[dict[str, Any]]:
    root = Path(root) / "data"
    rows: list[dict[str, Any]] = []
    for language, filename in (("zh", "data_zh.json"), ("en", "data_en.json")):
        payload = json.loads((root / filename).read_text(encoding="utf-8"))
        for index, row in enumerate(payload):
            rows.append({"language": language, "index": index, **row})
    return rows


def stable_key(row: dict[str, Any], seed: int) -> str:
    payload = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(f"{seed}:{payload}".encode("utf-8")).hexdigest()


def deterministic_sample(rows: Iterable[dict[str, Any]], size: int, seed: int = 20260813) -> list[dict[str, Any]]:
    if size < 1:
        raise ValueError("sample size must be positive")
    return sorted(rows, key=lambda row: stable_key(row, seed))[:size]


def stratified_t2r(rows: Iterable[dict[str, Any]], size: int = 300, seed: int = 20260813) -> list[dict[str, Any]]:
    """Return a deterministic language-proportional sample.

    Targets are proportional to the runnable language pool after records whose
    released input paths are missing have been excluded.
    """
    rows = list(rows)
    if size > len(rows):
        raise ValueError(f"sample size {size} exceeds T2RBench size {len(rows)}")
    if size < 2:
        return deterministic_sample(rows, size, seed)
    by_lang = {lang: [row for row in rows if row.get("language") == lang] for lang in ("zh", "en")}
    target_zh = round(size * len(by_lang["zh"]) / len(rows))
    target_zh = min(len(by_lang["zh"]), max(0, target_zh))
    target_en = size - target_zh
    if target_en > len(by_lang["en"]):
        target_en = len(by_lang["en"])
        target_zh = size - target_en
    if len(by_lang["zh"]) < target_zh or len(by_lang["en"]) < target_en:
        return deterministic_sample(rows, size, seed)
    return sorted(
        [*deterministic_sample(by_lang["zh"], target_zh, seed), *deterministic_sample(by_lang["en"], target_en, seed + 1)],
        key=lambda row: stable_key(row, seed + 2),
    )


def validate_downloads(analysis_data: str | Path) -> dict[str, int]:
    root = Path(analysis_data)
    dabench = load_dabench(root / "raw" / "DABench")
    t2r = load_t2rbench(root / "raw" / "TeleTableBench")
    if len(dabench) != 257:
        raise ValueError(f"expected 257 DABench tasks, found {len(dabench)}")
    if len(t2r) != 386:
        raise ValueError(f"expected 386 T2RBench tasks, found {len(t2r)}")
    return {"dabench": len(dabench), "t2rbench": len(t2r)}
