"""Read-only checks of caller-declared files and database relation interfaces."""

from pathlib import Path

import duckdb


def check_delivery(root, contract):
    root = Path(root).resolve()
    if not isinstance(contract, dict) or set(contract) - {"required_files", "required_relations"}:
        raise ValueError("Delivery contract accepts required_files and required_relations only")
    files, relations = contract.get("required_files", []), contract.get("required_relations", [])
    if not isinstance(files, list) or not isinstance(relations, list) or len(files) + len(relations) > 64:
        raise ValueError("Delivery requires at most64 explicit file/relation declarations")
    issues, observations = [], []
    def file_path(relative):
        if not isinstance(relative, str) or not relative or ":" in relative or Path(relative).is_absolute():
            raise ValueError("Delivery paths must be nonempty relative paths")
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or path == root:
            raise ValueError("Delivery path escapes its declared workspace")
        return path
    for relative in files:
        path = file_path(relative)
        if not path.is_file() or path.stat().st_size == 0:
            issues.append({"kind": "missing_or_empty_file", "path": relative})
        else:
            observations.append({"kind": "file_present", "path": relative})
    for relation in relations:
        if not isinstance(relation, dict) or set(relation) - {"database", "schema", "name", "required_columns"}:
            raise ValueError("Unsupported delivery relation declaration")
        database = file_path(relation.get("database"))
        schema, name = relation.get("schema", "main"), relation.get("name")
        columns = relation.get("required_columns", [])
        if (not isinstance(schema, str) or not schema or not isinstance(name, str) or not name
                or not isinstance(columns, list) or any(not isinstance(column, str) or not column for column in columns)):
            raise ValueError("Relation names and required columns must be explicit nonempty strings")
        if not database.is_file():
            issues.append({"kind": "missing_database", "path": relation["database"]})
            continue
        try:
            with duckdb.connect(str(database), read_only=True) as connection:
                present = connection.execute("SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_catalog=current_database() AND table_schema=? AND table_name=?", [schema, name]).fetchone()[0]
                if not present:
                    issues.append({"kind": "missing_relation", "schema": schema, "name": name})
                    continue
                actual = [row[0] for row in connection.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_catalog=current_database() AND table_schema=? AND table_name=?", [schema, name]).fetchall()]
                missing = [column for column in columns if column not in actual]
                if missing:
                    issues.append({"kind": "missing_relation_columns", "name": name, "columns": missing})
                else:
                    observations.append({"kind": "relation_interface_present", "schema": schema, "name": name})
        except duckdb.Error as exc:
            issues.append({"kind": "relation_unverified", "name": name, "error_type": type(exc).__name__})
    return {"status": "violated" if any(issue["kind"] != "relation_unverified" for issue in issues)
            else "unverified" if issues else "passed", "issues": issues, "observations": observations,
            "model_calls": 0, "data_modified": False, "scope": "Declared delivery interfaces, not semantic correctness"}
