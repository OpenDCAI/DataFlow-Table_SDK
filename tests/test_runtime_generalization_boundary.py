from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_runtime_has_no_task_shaped_word_pair_rule() -> None:
    paths = [
        ROOT / "src" / "tableflow" / "processing" / "runtime",
        ROOT / "src" / "tableflow" / "processing" / "memory" / "lessons",
    ]
    forbidden = (
        "workbook_word_pair",
        "word_pair_public_candidate_set_mismatch",
        "replaced by the same vowel",
        "s-to-vowel",
    )
    hits: list[str] = []
    for root in paths:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".yaml", ".yml"}:
                continue
            text = path.read_text(encoding="utf-8").lower()
            for token in forbidden:
                if token in text:
                    hits.append(f"{path.relative_to(ROOT)}: {token}")
    assert hits == []


def test_runtime_has_no_benchmark_task_provenance_or_retired_spelling_patch() -> None:
    roots = [
        ROOT / "src" / "tableflow" / "processing" / "runtime",
        ROOT / "src" / "tableflow" / "processing" / "hygiene",
        ROOT / "src" / "tableflow" / "processing" / "memory",
    ]
    forbidden_patterns = (
        re.compile(r"(?:offline|online)_replay:T\d+", re.IGNORECASE),
        re.compile(r"blocks?\s+T\d+", re.IGNORECASE),
        re.compile(r"unrequested_acquired_spelling_normalization", re.IGNORECASE),
    )
    hits: list[str] = []
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".yaml", ".yml"}:
                continue
            text = path.read_text(encoding="utf-8")
            for pattern in forbidden_patterns:
                if pattern.search(text):
                    hits.append(f"{path.relative_to(ROOT)}: {pattern.pattern}")
    assert hits == []
