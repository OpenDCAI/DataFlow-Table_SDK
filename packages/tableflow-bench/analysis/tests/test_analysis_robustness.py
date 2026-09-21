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


def test_filter_tasks_from_sample_records_exact_intersection(tmp_path):
    sample = tmp_path / "historical-sample.jsonl"
    sample.write_text(
        '{"language":"en","index":2}\n'
        '{"language":"zh","index":7}\n'
        '{"language":"zh","index":99}\n',
        encoding="utf-8",
    )
    tasks = [
        {"language": "zh", "index": 7},
        {"language": "en", "index": 1},
        {"language": "en", "index": 2},
    ]

    selected, metadata = runner.filter_tasks_from_sample(tasks, "t2rbench", sample)

    assert [runner._task_id(task, "t2rbench") for task in selected] == ["zh-7", "en-2"]
    assert metadata is not None
    assert metadata["source_tasks"] == 3
    assert metadata["matched_tasks"] == 2
    assert metadata["missing_tasks"] == 1
    assert len(metadata["sha256"]) == 64


def test_sdk_service_interruption_text_is_not_proof_of_api_failure():
    result = {
        "status": "needs_input",
        "summary": "The analysis service cannot continue right now.",
        "needs_input": {
            "question": "What would you like to do?",
            "reason": "This appears to be a connection, authentication, or service-availability issue.",
        },
    }

    assert runner._sdk_failure_type(result) == "needs_input"


def test_sdk_data_clarification_is_not_an_api_failure():
    result = {
        "status": "needs_input",
        "summary": "Which column should be used?",
        "needs_input": {"reason": "The requested business metric is ambiguous."},
    }

    assert runner._sdk_failure_type(result) == "needs_input"
