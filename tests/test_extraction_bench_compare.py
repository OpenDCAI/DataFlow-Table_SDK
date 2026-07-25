from tableflow.extraction.bench.run_hdrbench import compare_result


def test_compare_result_treats_database_null_as_empty_csv_cell():
    generated = [{"name": "Ada", "details": None}]
    gold_csv = "name,details\nAda,\n"

    result = compare_result(
        generated,
        gold_csv,
        {"required_columns": ["name", "details"]},
    )

    assert result == {"match": True, "detail": "exact_match"}
