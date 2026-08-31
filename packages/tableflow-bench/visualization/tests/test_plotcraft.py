from pathlib import Path
import importlib.util
import zipfile

from tableflow_bench.visualization.plotcraft import (
    _judge_image_data_url,
    calculate_scores,
    data_preview,
    execute_plot_code,
    extract_python_code,
    load_plotcraft,
    parse_task_file,
    stratified_sample,
)
from PIL import Image


def _task(path: Path, category: str = "Finance") -> None:
    path.write_text(
        f"## Category\n{category}\n\n## Instruction\nCreate a clear chart.\n\n## Files\ndata.csv\n",
        encoding="utf-8",
    )


def test_plotcraft_task_parser_preserves_difficulty_and_multi_layout(tmp_path):
    folder = tmp_path / "dataset"
    folder.mkdir()
    task_path = folder / "task_hard_mul.md"
    _task(task_path)

    task = parse_task_file(task_path)

    assert task["task_id"] == "dataset/task_hard_mul"
    assert task["difficulty"] == "hard"
    assert task["is_multi"] is True
    assert task["data_filenames"] == ["data.csv"]


def test_plotcraft_loader_can_require_downloaded_data(tmp_path):
    folder = tmp_path / "data" / "dataset"
    folder.mkdir(parents=True)
    _task(folder / "task_simple.md")
    _task(folder / "task_middle.md")
    (folder / "data.csv").write_text("x,y\na,1\n", encoding="utf-8")

    rows = load_plotcraft(tmp_path, require_data=True)

    assert len(rows) == 2
    assert all(not row["missing_files"] for row in rows)


def test_plotcraft_sample_is_deterministic_and_difficulty_balanced():
    rows = [
        {"task_id": f"{difficulty}-{index}", "difficulty": difficulty}
        for difficulty in ("simple", "middle", "hard")
        for index in range(120)
    ]

    first = stratified_sample(rows, 300, 17)
    second = stratified_sample(rows, 300, 17)

    assert first == second
    for difficulty in ("simple", "middle", "hard"):
        assert sum(row["difficulty"] == difficulty for row in first) == 100


def test_extract_python_code_accepts_official_fenced_format():
    assert extract_python_code("```python\nprint('ok')\n```") == "print('ok')"


def test_plotcraft_official_score_normalization():
    evaluation = {
        "task_compliance": {
            "layout_compliance": {"score": 1},
            "chart_type_compliance": {"score": 1},
            "visualization_requirement_fulfillment": {"score": 0},
            "complete_task_fulfillment": {"score": 0},
        },
        "chart_quality": {
            "clarity_no_overlap": {"score": 2},
            "layout_quality": {"score": 2},
            "color_quality": {"score": 1},
            "text_clarity": {"score": 1},
            "formatting_and_professional_standards": {"score": 0},
        },
    }

    scores = calculate_scores(evaluation)

    assert scores["task_compliance_total"] == 2
    assert scores["task_compliance_pass_rate"] == 0.5
    assert scores["chart_quality_total"] == 6
    assert scores["chart_quality_avg_score"] == 1.2
    assert scores["plotcraft_score"] == 8 / 14


def test_generated_plot_code_is_captured_headlessly(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    output = execute_plot_code(
        "import matplotlib.pyplot as plt\nplt.plot([1, 2], [3, 4])",
        task_dir,
        tmp_path / "artifacts",
        timeout_s=30,
    )

    assert output["execution_success"] is True
    assert output["plot_generated"] is True
    assert Path(output["image_path"]).stat().st_size > 0


def test_oversized_judge_image_is_resized_without_changing_artifact(tmp_path):
    source = tmp_path / "wide.png"
    Image.new("RGBA", (5000, 20), "white").save(source)
    original_bytes = source.read_bytes()

    data_url, metrics = _judge_image_data_url(source)

    assert data_url.startswith("data:image/jpeg;base64,")
    assert metrics["judge_image_original_width"] == 5000
    assert metrics["judge_image_width"] <= 4096
    assert metrics["judge_image_height"] <= 4096
    assert metrics["judge_image_resized"] is True
    assert source.read_bytes() == original_bytes


def test_data_preview_bounds_wide_tables(tmp_path):
    source = tmp_path / "wide.csv"
    columns = [f"column_{index}" for index in range(60)]
    source.write_text(",".join(columns) + "\n" + ",".join("value" for _ in columns) + "\n", encoding="utf-8")

    preview = data_preview(source, max_rows=1, max_columns=4, max_chars=500)

    assert "column_0" in preview
    assert "column_3" in preview
    assert "column_4" not in preview
    assert "+56 omitted" in preview
    assert "Rows omitted from inline preview" in preview
    assert "value" not in preview
    assert len(preview) <= 570


def test_kaggle_single_file_zip_is_unwrapped_but_xlsx_is_not(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "download_plotcraft_data.py"
    spec = importlib.util.spec_from_file_location("download_plotcraft_data", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    wrapped_csv = tmp_path / "data.csv"
    with zipfile.ZipFile(wrapped_csv, "w") as archive:
        archive.writestr("nested/data.csv", "x,y\n1,2\n")
    assert module.unwrap_single_file_download(wrapped_csv, "data.csv") is True
    assert wrapped_csv.read_text(encoding="utf-8") == "x,y\n1,2\n"

    workbook = tmp_path / "book.xlsx"
    with zipfile.ZipFile(workbook, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types />")
        archive.writestr("xl/workbook.xml", "<workbook />")
    assert module.unwrap_single_file_download(workbook, "book.xlsx") is False
    assert zipfile.is_zipfile(workbook)
