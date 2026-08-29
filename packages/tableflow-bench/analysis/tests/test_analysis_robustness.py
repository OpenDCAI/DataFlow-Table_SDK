from tableflow_bench.analysis import runner


def test_runner_does_not_fuzzy_match_unrelated_files(tmp_path):
    english = tmp_path / "TeleTableBench" / "data" / "English"
    (english / "unrelated").mkdir(parents=True)
    (english / "unrelated" / "train.csv").write_text("x\n1\n", encoding="utf-8")

    output = runner._task_folder(
        tmp_path,
        {"language": "en", "index": 4, "file_path": "./missing/table", "question": "analyze training"},
        tmp_path / "work",
    )

    assert output.name == "en-4"
    assert list(output.iterdir()) == []


def test_runner_stages_all_files_and_namespaces_language(tmp_path):
    source = tmp_path / "TeleTableBench" / "data" / "English" / "domain" / "table"
    source.mkdir(parents=True)
    for index in range(9):
        (source / f"part_{index}.csv").write_text(f"x\n{index}\n", encoding="utf-8")

    output = runner._task_folder(
        tmp_path,
        {"language": "en", "index": 8, "file_path": "./domain/table"},
        tmp_path / "work",
    )

    assert output.name == "en-8"
    assert len(list(output.glob("*.csv"))) == 9
