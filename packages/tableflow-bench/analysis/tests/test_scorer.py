from tableflow_bench.analysis.preflight import stratified_t2r
from tableflow_bench.analysis.scorer import exact_match, score_t2rbench


def test_stratified_t2r_is_stable_and_balanced():
    rows = [{"language": lang, "index": i} for lang in ("zh", "en") for i in range(80)]
    first = stratified_t2r(rows, 100, 7)
    second = stratified_t2r(rows, 100, 7)
    assert first == second
    assert sum(row["language"] == "zh" for row in first) == 50
    assert sum(row["language"] == "en" for row in first) == 50


def test_numeric_exact_match_ignores_formatting():
    assert exact_match("answer: 1,000.00", "1000")
    assert not exact_match("answer: 1001", "1000")


def test_t2r_unavailable_components_are_null():
    scored = score_t2rbench("42", {"answer": "42"})
    assert scored["nac"] == 1
    assert scored["icc"] is None
