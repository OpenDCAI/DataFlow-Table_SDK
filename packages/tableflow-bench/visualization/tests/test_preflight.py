from tableflow_bench.visualization.preflight import stratified_sample


def test_viseval_stratification():
    rows = [{"task_id": str(i), "multi_table": i % 2 == 0} for i in range(20)]
    sample = stratified_sample(rows, 10, 11)
    assert len(sample) == 10
    assert sum(bool(row["multi_table"]) for row in sample) == 5


def test_viseval_partition_metadata_is_respected():
    rows = [
        {"task_id": str(i), "_viseval_split": "single" if i < 8 else "multiple"}
        for i in range(16)
    ]
    sample = stratified_sample(rows, 10, 11)
    assert len(sample) == 10
    assert sum(row["_viseval_split"] == "single" for row in sample) == 5
    assert sum(row["_viseval_split"] == "multiple" for row in sample) == 5


def test_viseval_single_item_sample_is_supported():
    sample = stratified_sample([{"task_id": "one"}], 1, 11)
    assert sample == [{"task_id": "one"}]
