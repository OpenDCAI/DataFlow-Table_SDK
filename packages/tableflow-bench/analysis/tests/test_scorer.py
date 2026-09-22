import json
import pytest

from tableflow_bench.analysis.preflight import stratified_t2r
from tableflow_bench.analysis import common
from tableflow_bench.analysis.runner import _task_folder, _task_id
from tableflow_bench.analysis.scorer import exact_match, score_dabench, score_t2rbench


def test_stratified_t2r_is_stable_and_balanced():
    rows = [{"language": lang, "index": i} for lang in ("zh", "en") for i in range(80)]
    first = stratified_t2r(rows, 100, 7)
    second = stratified_t2r(rows, 100, 7)
    assert first == second
    assert sum(row["language"] == "zh" for row in first) == 50
    assert sum(row["language"] == "en" for row in first) == 50


def test_stratified_t2r_uses_release_proportions_for_300_tasks():
    rows = [
        *({"language": "zh", "index": index} for index in range(261)),
        *({"language": "en", "index": index} for index in range(125)),
    ]

    sample = stratified_t2r(rows, 300, 20260813)

    assert len(sample) == 300
    assert sum(row["language"] == "zh" for row in sample) == 203
    assert sum(row["language"] == "en" for row in sample) == 97


def test_numeric_exact_match_ignores_formatting():
    assert exact_match("1,000.00", "1000")
    assert exact_match("1e3", "1000")
    assert not exact_match("The answer is 1000 based on 715 rows.", "1000")
    assert not exact_match("1001", "1000")
    assert exact_match(0, "0")
    assert exact_match(False, "false")
    assert not exact_match(False, "0")
    assert not exact_match("nonlinear 0.99", ["linear", "0.99"])


@pytest.mark.parametrize("prediction", [
    '@class1_mean[87.96] @is_normal[no]',
    '@is_normal[no] @class1_mean[8.796e1]',
    '{"answer":{"is_normal":"no","class1_mean":87.96}}',
    '```json\n{"class1_mean":87.96,"is_normal":"no"}\n```',
])
def test_named_answers_ignore_order_and_digits_in_names(prediction):
    scored = score_dabench(prediction, {"common_answers": [["class1_mean", "87.96"], ["is_normal", "no"]]})
    assert scored["exact_match"] == 1
    assert scored["answer_accuracy"] == 1


@pytest.mark.parametrize("prediction", [
    '@a[1] @a[2]', '{"a":1,"a":2}', '@a[1', '@other[1]',
    'The answer may be 1 or 2.',
])
def test_ambiguous_or_missing_answers_are_not_mined_from_prose(prediction):
    assert score_dabench(prediction, {"common_answers": [["a", "1"]]})["exact_match"] == 0


def test_matching_duplicate_tags_partial_answers_and_empty_values():
    assert score_dabench('@a[1] @a[1.0]', {"common_answers": [["a", "1"]]})["exact_match"] == 1
    scored = score_dabench('@a[1]', {"common_answers": [["a", "1"], ["b", "yes"]]})
    assert scored["answer_accuracy"] == 0.5
    assert scored["missing_answers"] == ["b"]
    assert score_dabench('@a[]', {"common_answers": [["a", ""]]})["exact_match"] == 1
    assert score_dabench('', {"common_answers": [["a", ""]]})["exact_match"] == 0
    assert score_dabench('@a[[1,2]]', {"common_answers": [["a", [1, 2]]]})["exact_match"] == 1
    assert score_dabench('@a[[1,2]]', {"common_answers": [["a", "[1, 2]"]]})["exact_match"] == 1


def test_wrong_text_is_not_ignored_when_numeric_value_matches():
    scored = score_dabench('@relation[nonlinear] @r[0.99]', {"common_answers": [["relation", "linear"], ["r", "0.99"]]})
    assert scored["exact_match"] == 0
    assert scored["answer_accuracy"] == 0.5


@pytest.mark.parametrize("prediction,gold", [
    ('Yes', '"Yes"'), ('"Yes"', 'Yes'),
    ("{'A':0,'B':3}", "{'A': 0, 'B': 3}"),
    ('{"B":3,"A":0}', "{'A': 0, 'B': 3}"),
    ('["a", 2]', "['a', 2.0]"),
])
def test_symmetric_structured_value_normalization(prediction, gold):
    assert exact_match(prediction, gold)
    assert exact_match(gold, prediction)


@pytest.mark.parametrize("prediction,gold", [
    ('{"A":0,"A":3}', '{"A":3}'),
    ("{'A':0,'A':3}", "{'A':3}"),
    ('{"a":false,"a":true}', '{"a":true}'),
    ('[1,2]', '[2,1]'),
    ("['b', 'a']", "['a', 'b']"),
    ('month=1, year=2020, price=3', '1, 2020, 3'),
    ('A is 1 and B is 3', '3'),
    ("__import__('os').system('true')", '0'),
])
def test_literal_normalization_does_not_guess_or_accept_duplicates(prediction, gold):
    assert not exact_match(prediction, gold)


@pytest.mark.parametrize("prediction", [
    '**amount[42]**', 'amount = 42', '**amount = 42**',
    '- **amount**: 42', '`amount: 42`', '@amount[42]\namount=42',
])
def test_explicit_standalone_fields_without_at_sign(prediction):
    assert score_dabench(prediction, {"common_answers": [["amount", "42"]]})["exact_match"] == 1


def test_contradictions_across_tags_and_assignments_are_not_ignored():
    scored = score_dabench('@a[1]\na=2', {"common_answers": [["a", "1"]]})
    assert scored["exact_match"] == 0 and scored["conflicting_answers"] == ["a"]
    assert score_dabench('Maybe a[1] or a[2].', {"common_answers": [["a", "1"]]})["exact_match"] == 0
    assert score_dabench('@a[1]\n- `a` = 1, another statistic = 2', {"common_answers": [["a", "1"]]})["exact_match"] == 1


def test_dictionary_keys_with_brackets_and_quoted_labels():
    label = {"common_answers": [["counts", "{'x]': 2}"], ["kind", '"Non-Normal"']]}
    scored = score_dabench("@counts[{'x]':2}] @kind[\"Non-Normal\"]", label)
    assert scored["exact_match"] == 1


def test_explicit_json_envelope_in_prose_and_conflicting_blocks():
    label = {"common_answers": [["rate", "6.25"]]}
    text = 'Calculated on 16 rows.\n```json\n{"answer":"6.25","explanation":"1 of 16"}\n```'
    assert score_dabench(text, label)["exact_match"] == 1
    scored = score_dabench(text + '\n@rate[7]', label)
    assert scored["exact_match"] == 0 and scored["conflicting_answers"] == ["rate"]
    assert score_dabench(text + '\n```json\n{"answer":"7"}\n```', label)["exact_match"] == 0
    assert score_dabench('```json\n{"answer":"6.25","answer":"7"}\n```', label)["exact_match"] == 0


def test_user_format_overrides_default_markdown_in_all_routes():
    from tableflow.analysis.prompts.system_prompts import ANALYSIS_OUTPUT_JSON_SCHEMA, build_orchestrator_system
    from tableflow.analysis.routing import plan_analysis
    prompt = build_orchestrator_system(plan_analysis("mean", [{"category": "tabular"}]))
    assert "USER OUTPUT FORMAT TAKES PRIORITY" in prompt
    assert "preserve it exactly" in ANALYSIS_OUTPUT_JSON_SCHEMA["properties"]["answer"]["description"]


def test_invalid_gold_rejected():
    with pytest.raises(ValueError):
        score_dabench("1", {"id": 42})


def test_repeated_unscoped_gold_is_reported_unscorable():
    scored = score_dabench('@r[0.38] @r[0.78]', {"common_answers": [["r", "0.38"], ["r", "0.78"]]})
    assert scored["score_status"] == "unscorable_label"
    assert scored["exact_match"] is None


def test_t2r_sentence_splitting_does_not_split_letter_n():
    single = score_t2rbench("annual revenue", {"reference_key_points": "annual revenue"})
    two = score_t2rbench("annual\nrevenue", {"reference_key_points": "annual revenue"})
    assert two["gec"] - single["gec"] == pytest.approx(0.025)


def test_t2r_keypoints_split_before_removing_labels():
    scored = score_t2rbench("alpha", {"reference_key_points": "Key Point 1: alpha\nKey Point 2: beta gamma"})
    assert scored["icc"] == 0.5


def test_dabench_common_answers_label():
    label = {"common_answers": [["mean_fare", "34.65"]]}
    assert score_dabench('{"answer":"34.65"}', label)["exact_match"] == 1


def test_t2r_reference_keypoint_proxy_scores_all_components():
    scored = score_t2rbench("The result is 42 and therefore improves.", {"reference_key_points": "Key Point 1: The result is 42 and improves."})
    assert scored["nac"] == 1
    assert 0 < scored["icc"] <= 1
    assert 0 < scored["gec"] <= 1


def test_t2r_directory_input_is_expanded(tmp_path):
    source = tmp_path / "TeleTableBench" / "data" / "English" / "domain" / "table"
    source.mkdir(parents=True)
    (source / "part.csv").write_text("x\n1\n", encoding="utf-8")
    task = {"index": 3, "file_path": "./domain/table"}
    output = _task_folder(tmp_path, task, tmp_path / "work")
    assert (output / "part.csv").read_text(encoding="utf-8") == "x\n1\n"


def test_runner_does_not_fuzzy_match_unrelated_files(tmp_path):
    english = tmp_path / "TeleTableBench" / "data" / "English"
    (english / "unrelated").mkdir(parents=True)
    (english / "unrelated" / "train.csv").write_text("x\n1\n", encoding="utf-8")

    output = _task_folder(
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

    output = _task_folder(
        tmp_path,
        {"language": "en", "index": 8, "file_path": "./domain/table"},
        tmp_path / "work",
    )

    assert output.name == "en-8"
    assert len(list(output.glob("*.csv"))) == 9


def test_headless_cli_strips_embedded_nul(monkeypatch):
    seen = {}

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return Result()

    monkeypatch.setattr(common.subprocess, "run", fake_run)
    common.run_headless_cli(["fake-cli", "-p"], "left\x00right", env={})
    assert seen["argv"][-1] == "leftright"


def test_t2r_task_ids_are_language_scoped():
    assert _task_id({"language": "zh", "index": 0}, "t2rbench") == "zh-0"
    assert _task_id({"language": "en", "index": 0}, "t2rbench") == "en-0"


def test_proxy_usage_expands_cached_input_tokens(tmp_path):
    usage_path = tmp_path / "proxy_usage.jsonl"
    usage_path.write_text(
        json.dumps(
            {
                "status": "completed",
                "task_id": "task-1",
                "usage": {
                    "input_tokens": 7,
                    "output_tokens": 14,
                    "total_tokens": 21,
                    "input_tokens_details": {"cached_tokens": 64},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rows = [{"task_id": "task-1", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}]

    summary = common.apply_proxy_usage(rows, usage_path, "claude-sonnet-5")

    assert rows[0]["input_tokens"] == 7
    assert rows[0]["cache_read_input_tokens"] == 64
    assert rows[0]["output_tokens"] == 14
    assert summary["proxy_matched_request_count"] == 1
    assert summary["cache_read_input_tokens"] == 64


def test_comparable_cost_uses_one_rate_card_and_preserves_gateway_cost():
    usage = {
        "input_tokens": 10,
        "prompt_tokens": 10,
        "output_tokens": 5,
        "completion_tokens": 5,
        "cache_read_input_tokens": 4,
        "total_cost_usd": 99.0,
    }

    metrics = common.usage_metrics(usage, "gpt-5.6-terra")

    assert metrics["input_tokens"] == 10
    assert metrics["output_tokens"] == 5
    assert metrics["cache_read_input_tokens"] == 4
    assert metrics["cost_usd"] == (10 * 2 + 5 * 12 + 4 * 0.2) / 1_000_000
    assert metrics["gateway_cost_usd"] == 99.0


def test_api_failures_do_not_count_as_a_valid_trial(tmp_path, monkeypatch):
    responses = iter(
        [
            {"failure_type": "api_timeout", "accuracy": 0},
            {"failure_type": "api_rate_limit", "accuracy": 0},
            {"failure_type": "tool_error", "accuracy": 0},
        ]
    )
    monkeypatch.setattr(common.time, "sleep", lambda _: None)

    result = common.run_valid_trial(
        lambda: next(responses),
        metadata={"task_id": "task-1", "trial_index": 1},
        attempts_path=tmp_path / "attempts.jsonl",
        results_path=tmp_path / "results.jsonl",
    )

    attempts = common.load_jsonl(tmp_path / "attempts.jsonl")
    results = common.load_jsonl(tmp_path / "results.jsonl")
    assert result["attempt_index"] == 3
    assert result["failure_type"] == "tool_error"
    assert [row["api_failure"] for row in attempts] == [True, True, False]
    assert len(results) == 1
    assert results[0]["valid_trial"] is True


def test_resume_selects_exactly_one_result_per_task_and_trial(tmp_path):
    results_path = tmp_path / "results.jsonl"
    common.write_jsonl(
        results_path,
        [
            {"task_id": "a", "trial_index": 1, "score": 0.2},
            {"task_id": "a", "trial_index": 1, "score": 0.9},
            {"task_id": "a", "trial_index": 2, "failure_type": "api_timeout"},
            {"task_id": "b", "trial_index": 1, "score": 0.5},
        ],
    )

    rows, completed = common.load_trial_results(results_path, {"a"}, 3)

    assert len(rows) == 1
    assert rows[0]["score"] == 0.2
    assert completed == {("a", 1)}


def test_trial_aggregates_report_mean_min_max_and_range():
    rows = [
        {"trial_index": 1, "score": 0.2},
        {"trial_index": 2, "score": 0.8},
        {"trial_index": 3, "score": 0.5},
    ]

    rounds, spread = common.trial_aggregates(
        rows,
        3,
        lambda trial_rows: {"score": trial_rows[0]["score"]},
        ("score",),
    )

    assert [row["score"] for row in rounds] == [0.2, 0.8, 0.5]
    assert spread == {
        "score_trial_mean": 0.5,
        "score_trial_min": 0.2,
        "score_trial_max": 0.8,
        "score_trial_range": 0.6000000000000001,
    }
