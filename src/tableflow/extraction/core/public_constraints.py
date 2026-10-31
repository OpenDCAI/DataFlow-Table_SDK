"""Extract only explicit, unconditional public column tests; never infer from prose."""

import json

from .output_contract import normalize_output_contract


def public_column_contract(documentation):
    try:
        payload = json.loads(documentation or "{}")
    except (TypeError, ValueError, RecursionError):
        return None, {"status": "unavailable"}
    model = payload.get("public_model_contract") if isinstance(payload, dict) else None
    if not isinstance(model, dict) or not isinstance(model.get("columns"), list):
        return None, {"status": "not_applicable"}
    if model.get("truncated") or model.get("ambiguous_name"):
        return None, {"status": "unverified_public_metadata"}
    columns = model["columns"]
    names = [column.get("name") for column in columns if isinstance(column, dict)]
    if (len(names) != len(columns) or any(not isinstance(name, str) or not name.strip() for name in names)
            or len({name.casefold() for name in names}) != len(names)):
        return None, {"status": "ambiguous_columns"}
    not_null, unique, evidence, skipped = [], [], [], []
    for column in columns:
        for field in ("tests", "data_tests"):
            tests = column.get(field) or []
            if not isinstance(tests, list):
                skipped.append({"column": column["name"], "reason": "unsupported_test_container"})
                continue
            for index, test in enumerate(tests[:32]):
                name = test if isinstance(test, str) else next(iter(test), "") if isinstance(test, dict) and len(test) == 1 else ""
                arguments = {} if isinstance(test, str) else test.get(name) if name else None
                if name not in {"not_null", "unique"} or arguments not in ({}, None):
                    skipped.append({"column": column["name"], "test": str(name), "reason": "not_unconditional_builtin"})
                    continue
                if name == "not_null":
                    not_null.append(column["name"])
                else:
                    unique.append([column["name"]])
                evidence.append({"column": column["name"], "field": field, "index": index, "test": name})
    contract = normalize_output_contract({"required_columns": names, "not_null": list(dict.fromkeys(not_null)),
        "unique": [list(group) for group in dict.fromkeys(tuple(group) for group in unique)],
        "case_sensitive_columns": False})
    return contract, {"status": "extracted", "source": "public_model_contract.columns", "evidence": evidence,
                      "skipped": skipped, "model_calls": 0, "prose_inference": False}


def merge_contracts(explicit, public):
    if explicit is None:
        return public
    if public is None:
        return explicit
    explicit, public = normalize_output_contract(explicit), normalize_output_contract(public)
    # Different identifier policies must not be silently reconciled.
    explicit_names = list(dict.fromkeys([*explicit["required_columns"], *explicit["not_null"],
                                         *(value for group in explicit["unique"] for value in group)]))
    canonical = {name.casefold(): name for name in explicit_names}
    if len(canonical) != len(explicit_names):
        raise ValueError("Cannot merge case-ambiguous public and explicit column constraints")
    def name(value):
        return canonical.get(value.casefold(), value)
    return normalize_output_contract({"required_columns": list(dict.fromkeys(
        [*explicit["required_columns"], *map(name, public["required_columns"])])),
        "not_null": list(dict.fromkeys([*explicit["not_null"], *map(name, public["not_null"])])),
        "unique": [list(group) for group in dict.fromkeys(tuple(group) for group in
            [*explicit["unique"], *[[name(value) for value in group] for group in public["unique"]]])],
        "minimum_rows": max(explicit["minimum_rows"], public["minimum_rows"]),
        "case_sensitive_columns": explicit.get("case_sensitive_columns", True)})
