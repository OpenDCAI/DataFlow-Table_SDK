from tableflow_bench.visualization.preflight import stratified_sample


def test_viseval_stratification():
    rows = [{"task_id": str(i), "multi_table": i % 2 == 0} for i in range(20)]
    sample = stratified_sample(rows, 10, 11)
    assert len(sample) == 10
    assert sum(bool(row["multi_table"]) for row in sample) == 5
