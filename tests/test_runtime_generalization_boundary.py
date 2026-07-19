from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_runtime_has_no_task_shaped_word_pair_rule() -> None:
    paths = [
        ROOT / "processing_sdk_cc" / "internal" / "runtime",
        ROOT / "processing_sdk_cc" / "memory" / "lessons",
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
