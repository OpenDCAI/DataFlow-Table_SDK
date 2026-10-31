"""Small offline fixtures: no DBT, databases, model calls, or scoring."""

import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from experiments.spider33 import public_contract_first as planner


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def fixture_project(root, models=None, project=None):
    config = {"name": "demo", "config-version": 2, "model-paths": ["models"]}
    config.update(project or {})
    write(root, "dbt_project.yml", yaml.safe_dump(config))
    write(root, "models/marts/schema.yml", yaml.safe_dump({"version": 2, "models": models or [
        {"name": "answer", "description": "Public answer", "columns": [
            {"name": "id", "description": "Public key", "tests": ["not_null"]}]}]}))


def test_single_contract_evidence_no_sql_or_executor(tmp_path):
    fixture_project(tmp_path)
    before = {p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["status"] == "candidate"
    job = result["jobs"][0]
    assert job["identity"] == "demo.answer"
    assert job["model_path"] == "models/marts/answer.sql"
    assert job["placement"] == "proposed_beside_public_declaration"
    assert job["columns"][0]["tests"] == ["not_null"]
    assert job["description"] == "Public answer"
    assert job["source_provenance"]["model_index"] == 0
    assert result["snapshot"]["files"] == {p: hashlib.sha256(raw).hexdigest() for p, raw in before.items()}
    assert result["model_calls"] == 0 and not result["sql_generated"]
    assert not result["correctness_certified"]
    assert result["runtime_integration"] == "not_implemented"
    assert result["future_executor_requires_shared_http_budget"] == 20
    assert before == {p.relative_to(tmp_path).as_posix(): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert result == planner.plan_public_contract_jobs(tmp_path)


def test_existing_sql_elsewhere_matches_identity_and_python_fails_closed(tmp_path):
    fixture_project(tmp_path)
    write(tmp_path, "models/elsewhere/answer.sql", "select 1 as id")
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["reasons"] == ["no_missing_enabled_models"]
    assert result["existing_models"][0]["model_path"] == "models/elsewhere/answer.sql"
    write(tmp_path, "models/python_model.py", "def model(dbt, session): pass")
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == ["python_model_config_unverified"]


@pytest.mark.parametrize("configuration", [
    {"models": {"+enabled": False}},
    {"models": {"demo": {"+enabled": False}}},
    {"models": {"demo": {"marts": {"+enabled": False}}}},
    {"models": {"demo": {"marts": {"answer": {"+enabled": False}}}}},
])
def test_disabled_inheritance(tmp_path, configuration):
    fixture_project(tmp_path, project=configuration)
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["reasons"] == ["no_missing_enabled_models"]
    assert result["disabled_models"][0]["name"] == "answer"


def test_yaml_enabled_override_and_record_config(tmp_path):
    fixture_project(tmp_path, models=[{"name": "answer", "config": {"enabled": True},
                                     "columns": [{"name": "id"}]}],
                    project={"models": {"demo": {"+enabled": False, "marts": {"+materialized": "table"}}}})
    job = planner.plan_public_contract_jobs(tmp_path)["jobs"][0]
    assert job["effective_config"] == {"enabled": True, "materialized": "table"}
    assert len(job["config_scopes"]) == 2


def test_existing_inline_config_takes_precedence(tmp_path):
    fixture_project(tmp_path, models=[{"name": "answer", "config": {"enabled": False}}])
    write(tmp_path, "models/answer.sql", "{{ config(enabled=True, materialized='table') }} select 1")
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["existing_models"][0]["effective_config"]["enabled"] is True


@pytest.mark.parametrize("project,reason", [
    ({"models": {"demo": {"+enabled": "false"}}}, "non_boolean_enabled"),
    ({"models": {"demo": {"+enabled": "{{ var('go') }}"}}}, "dynamic_model_config:enabled"),
    ({"models": {"demo": {"+made_up_option": True}}}, "unsupported_model_config:made_up_option"),
    ({"models": {"demo": "table"}}, "invalid_project_model_config"),
    ({"vars": {"x": "{{ env_var('X') }}"}}, "dynamic_project_variables"),
    ({"model-paths": ["../elsewhere"]}, "unsafe_model_path"),
    ({"model-paths": ["C:/outside"]}, "unsafe_model_path"),
    ({"model-paths": ["models", "models/marts"]}, "overlapping_model_paths"),
    ({"model-paths": ["models\\marts"]}, "unsafe_model_path"),
    ({"model-paths": ["target"]}, "excluded_model_path"),
    ({"on-run-start": ["select 1"]}, "project_execution_hooks"),
])
def test_unsafe_or_unresolved_configuration(tmp_path, project, reason):
    fixture_project(tmp_path, project=project)
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["status"] == "fallback" and result["jobs"] == []
    assert result["reasons"] == [reason]


@pytest.mark.parametrize("text,reason", [
    ("version: 2\nmodels: [", "invalid_yaml"),
    ("models: []\nmodels: []", "duplicate_or_non_string_yaml_key"),
    ("models: [{name: answer}, {name: answer}]", "ambiguous_declared_identity:answer"),
    ("models: [{name: answer}, {name: ANSWER}]", "ambiguous_declared_identity:ANSWER"),
    ("models: [{name: ../escape}]", "invalid_declared_identity"),
    ("models: [{name: answer, columns: [{name: id}, {name: ID}]}]", "ambiguous_columns:answer"),
    ("models: [{name: answer, columns: nope}]", "invalid_columns:answer"),
    ("models: [{name: answer, config: {enabled: '{{ var(\"go\") }}'}}]", "dynamic_yaml_variable"),
])
def test_bad_yaml_and_identities(tmp_path, text, reason):
    fixture_project(tmp_path)
    write(tmp_path, "models/marts/schema.yml", text)
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == [reason]


def test_multiple_missing_never_invents_order_from_relationship_test(tmp_path):
    fixture_project(tmp_path, models=[
        {"name": "b", "columns": [{"name": "id", "tests": [{"relationships": {"to": "ref('a')"}}]}]},
        {"name": "a", "columns": [{"name": "id"}]}])
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["reasons"] == ["multiple_missing_models_without_explicit_order"]
    assert len(result["missing_models"]) == 2 and not result["jobs"]


def test_single_missing_requires_columns_disabled_model_needs_none(tmp_path):
    fixture_project(tmp_path, models=[{"name": "answer"}, {"name": "disabled", "config": {"enabled": False}}])
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["reasons"] == ["missing_explicit_columns"]
    assert len(result["disabled_models"]) == 1


def test_duplicate_implementation(tmp_path):
    fixture_project(tmp_path)
    write(tmp_path, "models/a/answer.sql", "select 1")
    write(tmp_path, "models/b/answer.sql", "select 2")
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == ["ambiguous_implementation_identity"]


@pytest.mark.parametrize("sql,variables,reason", [
    ("select {{ var('x') }}", {}, "unresolved_variable:x"),
    ("select {{ var(other) }}", {}, "dynamic_variable_call"),
    ("select {{ env_var('X') }}", {}, "unfrozen_environment_variable"),
    ("{{ config(enabled=var('go')) }} select 1", {"go": True}, "dynamic_inline_config"),
    ("{% if var('go') %}select 1{% endif %}", {"go": True}, "dynamic_statement_configuration_or_variable"),
])
def test_dynamic_variables_fail_closed(tmp_path, sql, variables, reason):
    fixture_project(tmp_path, project={"vars": variables})
    write(tmp_path, "models/upstream.sql", sql)
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == [reason]


def test_literal_variables_and_defaults_are_evidence_not_rendered_sql(tmp_path):
    fixture_project(tmp_path, project={"vars": {"x": 1, "demo": {"x": 2}}})
    write(tmp_path, "models/upstream.sql", "select {{ var('x') }} as x, {{ var('optional', 3) }} as y")
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["status"] == "candidate"
    assert [item["value"] for item in result["variable_resolutions"]] == [2, 3]
    assert result["variable_resolutions"][1]["resolution"] == "literal_default"


def test_docs_nested_provenance(tmp_path):
    fixture_project(tmp_path, models=[{"name": "answer", "description": "{{ doc('outer') }}",
                                     "columns": [{"name": "id", "description": "{{ doc('inner') }}"}]}])
    path = write(tmp_path, "docs/public.md", "{% docs outer %}Public {{ doc('inner') }}{% enddocs %}\n"
                 "{% docs inner %}Literal meaning{% enddocs %}")
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["status"] == "candidate"
    blocks = result["jobs"][0]["documentation_blocks"]
    assert [block["name"] for block in blocks] == ["outer", "inner"]
    assert all(block["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest() for block in blocks)
    assert result["jobs"][0]["description"] == "{{ doc('outer') }}"


@pytest.mark.parametrize("description,doc_text,reason", [
    ("{{ doc('missing') }}", "", "unresolved_or_ambiguous_doc:missing"),
    ("{{ doc('a') }}", "{% docs a %}one{% enddocs %}{% docs a %}two{% enddocs %}", "unresolved_or_ambiguous_doc:a"),
    ("{{ doc('a') }}", "{% docs a %}{{ doc('a') }}{% enddocs %}", "cyclic_documentation"),
    ("{{ run_query('anything') }}", "", "dynamic_documentation"),
    ("{{ doc(other) }}", "", "dynamic_documentation"),
])
def test_unresolved_docs(tmp_path, description, doc_text, reason):
    fixture_project(tmp_path, models=[{"name": "answer", "description": description, "columns": [{"name": "id"}]}])
    write(tmp_path, "docs/public.md", doc_text)
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == [reason]


def test_snapshot_includes_sources_macros_docs_and_package_metadata_not_db_or_secrets(tmp_path):
    fixture_project(tmp_path)
    public = ["models/sources.yml", "macros/helper.sql", "docs/task.md", "packages.yml", "dbt_packages/pkg/dbt_project.yml"]
    for path in public:
        write(tmp_path, path, "{}" if path.endswith("yml") else "Public metadata")
    forbidden = ["source.duckdb", "seeds/data.csv", "config.local", ".env", "target/manifest.json"]
    for path in forbidden:
        write(tmp_path, path, "DO NOT READ")
    original = Path.read_bytes

    def guarded(path):
        assert path.relative_to(tmp_path).as_posix() not in forbidden
        return original(path)

    with patch.object(Path, "read_bytes", guarded):
        result = planner.plan_public_contract_jobs(tmp_path)
    assert result["status"] == "candidate"
    assert set(public) <= result["snapshot"]["files"].keys()
    assert not set(forbidden) & result["snapshot"]["files"].keys()
    old_hash = result["snapshot"]["manifest_sha256"]
    write(tmp_path, "docs/added.md", "New public metadata")
    assert planner.plan_public_contract_jobs(tmp_path)["snapshot"]["manifest_sha256"] != old_hash


@pytest.mark.parametrize("layer", ["gold", "golden", "gold_answers", "submission", "evaluation_suite", "logs"])
def test_public_model_layers_are_not_evaluator_evidence(tmp_path, layer):
    fixture_project(tmp_path)
    original = tmp_path / "models/marts/schema.yml"
    destination = tmp_path / "models" / layer / "schema.yml"
    destination.parent.mkdir(parents=True, exist_ok=True)
    original.rename(destination)
    write(tmp_path, f"models/{layer}/upstream.sql", "select 1 as id")
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["status"] == "candidate"
    assert result["jobs"][0]["model_path"] == f"models/{layer}/answer.sql"
    assert f"models/{layer}/schema.yml" in result["snapshot"]["files"]
    assert f"models/{layer}/upstream.sql" in result["snapshot"]["files"]


def test_private_evaluator_outside_authorized_root_never_read(tmp_path):
    public = tmp_path / "public"
    fixture_project(public)
    write(tmp_path, "private_gold/answer.sql", "DO NOT READ")
    original = Path.read_bytes

    def guarded(path):
        assert path.is_relative_to(public)
        return original(path)

    with patch.object(Path, "read_bytes", guarded):
        assert planner.plan_public_contract_jobs(public)["status"] == "candidate"


@pytest.mark.parametrize("bound,value,reason", [
    ("MAX_FILES", 1, "metadata_size_or_file_bound"),
    ("MAX_TOTAL_BYTES", 1, "metadata_size_or_file_bound"),
    ("MAX_FILE_BYTES", 1, "metadata_file_size_bound"),
    ("MAX_ENTRIES", 1, "workspace_entry_bound"),
])
def test_bounds(tmp_path, bound, value, reason):
    fixture_project(tmp_path)
    with patch.object(planner, bound, value):
        assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == [reason]


def test_symlink_not_followed(tmp_path):
    fixture_project(tmp_path)
    outside = tmp_path.parent / (tmp_path.name + "_outside.yml")
    outside.write_text("models: []", encoding="utf-8")
    try:
        (tmp_path / "models/link.yml").symlink_to(outside)
    except OSError:
        pytest.skip("Symlinks unavailable for this account")
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == ["unsafe_metadata_path"]


def test_concurrent_metadata_change_invalidates_snapshot(tmp_path):
    fixture_project(tmp_path)
    original = planner._discover

    def changed(*args):
        result = original(*args)
        write(tmp_path, "docs/new.md", "Concurrent addition")
        return result

    with patch.object(planner, "_discover", changed):
        result = planner.plan_public_contract_jobs(tmp_path)
    assert result["reasons"] == ["metadata_changed_during_planning"]
    assert not result["snapshot"]["complete"] and not result["jobs"]


def test_existing_implementation_in_another_model_root(tmp_path):
    fixture_project(tmp_path, project={"model-paths": ["models", "other_models"]})
    write(tmp_path, "other_models/answer.sql", "select 1")
    result = planner.plan_public_contract_jobs(tmp_path)
    assert result["reasons"] == ["no_missing_enabled_models"]
    assert result["existing_models"][0]["model_root"] == "other_models"


def test_existing_case_mismatch_is_not_silently_reused(tmp_path):
    fixture_project(tmp_path)
    write(tmp_path, "models/ANSWER.sql", "select 1")
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == ["case_ambiguous_model_identity:answer"]


@pytest.mark.parametrize("project,reason", [
    ({"models": {"demo": {"other": {"answer": {"+enabled": False}}}}}, "model_config_outside_planned_scope:answer"),
    ({"models": {"+tags": ["a"], "demo": {"+tags": ["b"]}}}, "unresolved_config_merge:tags"),
    ({"macro-paths": ["../macros"]}, "unsafe_model_path"),
    ({"vars": {"x": float("nan")}}, "dynamic_project_variables"),
])
def test_additional_config_boundaries(tmp_path, project, reason):
    fixture_project(tmp_path, project=project)
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == [reason]


def test_yaml_anchors_fail_closed(tmp_path):
    fixture_project(tmp_path)
    write(tmp_path, "models/marts/schema.yml", "models: &models [*models]")
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == ["yaml_anchors_or_aliases_unverified"]


def test_proposed_target_is_an_occupied_directory(tmp_path):
    fixture_project(tmp_path)
    (tmp_path / "models/marts/answer.sql").mkdir()
    assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == ["occupied_model_target"]


def test_junction_detection_without_requiring_symlink_privilege(tmp_path):
    fixture_project(tmp_path)
    (tmp_path / "linked").mkdir()
    actual = planner._linked
    with patch.object(planner, "_linked", side_effect=lambda path: path.name == "linked" or actual(path)):
        assert planner.plan_public_contract_jobs(tmp_path)["reasons"] == ["symlink_or_junction"]
