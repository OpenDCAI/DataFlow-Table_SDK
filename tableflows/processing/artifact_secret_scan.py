from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Iterable, TextIO


DEFAULT_EXTENSIONS = {".json", ".md", ".txt", ".yaml", ".yml", ".csv", ".log"}
SECRET_PATTERNS = (
    ("openai_style_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("anthropic_style_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b")),
    (
        "long_key_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret|token)\b[\"']?\s*[:=]\s*[\"']?"
            r"(?!absent\b|present\b|true\b|false\b|null\b|none\b|lab\b|personal\b)"
            r"([A-Za-z0-9_\-]{24,})"
        ),
    ),
)


def build_artifact_secret_scan_report(
    paths: list[str | Path],
    *,
    extensions: Iterable[str] | None = None,
    max_file_bytes: int = 2_000_000,
) -> dict[str, Any]:
    allowed_extensions = {item.lower() for item in (extensions or DEFAULT_EXTENSIONS)}
    files = _iter_files(paths, allowed_extensions)
    findings = []
    scanned_count = 0
    skipped_count = 0
    for path in files:
        if path.stat().st_size > max_file_bytes:
            skipped_count += 1
            continue
        scanned_count += 1
        findings.extend(_scan_file(path))
    return {
        "schema_version": "p6.artifact_secret_scan.v1",
        "status": "pass" if not findings else "fail",
        "summary": {
            "input_path_count": len(paths),
            "scanned_file_count": scanned_count,
            "skipped_file_count": skipped_count,
            "finding_count": len(findings),
        },
        "guardrails": {
            "artifact_scan_only_no_model_calls": True,
            "allows_environment_variable_names": True,
            "redacts_secret_values": True,
        },
        "findings": findings[:100],
    }


def write_artifact_secret_scan_report(report: dict[str, Any], handle: TextIO) -> None:
    handle.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    handle.write("\n")


def _iter_files(paths: list[str | Path], extensions: set[str]) -> list[Path]:
    files: list[Path] = []
    for item in paths:
        path = Path(item)
        if path.is_file() and path.suffix.lower() in extensions:
            files.append(path)
        elif path.is_dir():
            files.extend(
                child
                for child in path.rglob("*")
                if child.is_file() and child.suffix.lower() in extensions
            )
    return sorted(files)


def _scan_file(path: Path) -> list[dict[str, Any]]:
    findings = []
    text = path.read_text(encoding="utf-8", errors="ignore")
    for line_no, line in enumerate(text.splitlines(), start=1):
        matched_spans: list[tuple[int, int]] = []
        for name, pattern in SECRET_PATTERNS:
            for match in pattern.finditer(line):
                if any(_overlaps((match.start(), match.end()), span) for span in matched_spans):
                    continue
                matched_spans.append((match.start(), match.end()))
                findings.append(
                    {
                        "path": str(path),
                        "line": line_no,
                        "pattern": name,
                        "preview": _redact_line(line, match.start(), match.end()),
                    }
                )
    return findings


def _overlaps(left: tuple[int, int], right: tuple[int, int]) -> bool:
    return max(left[0], right[0]) < min(left[1], right[1])


def _redact_line(line: str, start: int, end: int) -> str:
    before = line[max(0, start - 24) : start]
    after = line[end : min(len(line), end + 24)]
    return f"{before}[REDACTED]{after}".strip()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scan experiment artifacts for leaked secret values.")
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--output")
    parser.add_argument("--max-file-bytes", type=int, default=2_000_000)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_artifact_secret_scan_report(args.paths, max_file_bytes=args.max_file_bytes)
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as handle:
            write_artifact_secret_scan_report(report, handle)
    else:
        write_artifact_secret_scan_report(report, handle=__import__("sys").stdout)
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
