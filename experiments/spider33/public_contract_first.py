"""Offline, fail-closed public-contract job discovery. No SQL or executor.

Candidate means one enabled, explicitly column-declared missing model under the
placement policy below. It does NOT certify semantics, inputs, or correctness.
Only public text metadata is read; databases, seeds, and evaluation data are not.
"""

import ast
import hashlib
import math
import os
from pathlib import Path, PurePosixPath
import re

import yaml


MAX_FILES = 2000
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 16_000_000
MAX_ENTRIES = 20000
TEXT_SUFFIXES = {".yml", ".yaml", ".sql", ".py", ".md"}
ROOT_EXCLUDED = {
    ".git", ".venv", ".venv-spider-dbt", "target", "logs", "__pycache__",
    ".pytest_cache", ".tableflow-provided", "node_modules",
}
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
EXPRESSION = re.compile(r"\{\{(.*?)\}\}", re.S)
DOC_BLOCK = re.compile(
    r"\{%[-+]?\s*docs\s+([A-Za-z_][A-Za-z0-9_]*)\s*[-+]?%\}"
    r"(.*?)\{%[-+]?\s*enddocs\s*[-+]?%\}", re.S,
)
CONFIG_KEYS = {
    "enabled", "materialized", "alias", "schema", "database", "tags", "meta",
    "persist_docs", "quoting", "contract", "on_schema_change", "unique_key",
    "incremental_strategy", "full_refresh",
}


class _Unsupported(Exception):
    pass


class _UniqueLoader(yaml.SafeLoader):
    """Do not let YAML silently overwrite identities or configuration."""


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in result:
            raise _Unsupported("duplicate_or_non_string_yaml_key")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _yaml(text):
    try:
        if any(isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
               for token in yaml.scan(text)):
            raise _Unsupported("yaml_anchors_or_aliases_unverified")
        value = yaml.load(text, Loader=_UniqueLoader)
    except (yaml.YAMLError, RecursionError, ValueError) as error:
        raise _Unsupported("invalid_yaml") from error
    if not isinstance(value, dict):
        raise _Unsupported("yaml_not_mapping")
    return value


def _literal(value, depth=0):
    if depth > 24:
        return False
    if type(value) is float:
        return math.isfinite(value)
    if value is None or type(value) in (bool, int):
        return True
    if isinstance(value, str):
        return not any(token in value for token in ("{{", "{%", "{#"))
    if isinstance(value, list):
        return all(_literal(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _literal(key, depth + 1) and _literal(item, depth + 1)
                   for key, item in value.items())
    return False


def _linked(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _excluded_directory(path):
    # Names such as models/gold are public model layers, not evaluator boundaries.
    return (any(part.startswith(".") for part in path.parts)
            or bool(path.parts and path.parts[0].lower() in ROOT_EXCLUDED)
            or (len(path.parts) >= 3 and path.parts[0] == "dbt_packages"
                and path.parts[2].lower() in {"target", "logs", "__pycache__"}))


def _inventory(root):
    texts, hashes, folded = {}, {}, set()
    entries = total = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        kept = []
        for name in dirs:
            entries += 1
            relative = PurePosixPath((Path(directory) / name).relative_to(root).as_posix())
            if _excluded_directory(relative):
                continue
            path = Path(directory) / name
            if _linked(path):
                raise _Unsupported("symlink_or_junction")
            kept.append(name)
        dirs[:] = kept
        for name in files:
            entries += 1
            path = Path(directory) / name
            if name.startswith(".") or path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            if _linked(path) or not path.resolve().is_relative_to(root):
                raise _Unsupported("unsafe_metadata_path")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise _Unsupported("metadata_file_size_bound")
            raw = path.read_bytes()
            total += len(raw)
            if len(raw) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or len(texts) >= MAX_FILES:
                raise _Unsupported("metadata_size_or_file_bound")
            relative = path.relative_to(root).as_posix()
            if relative.casefold() in folded:
                raise _Unsupported("case_ambiguous_metadata_path")
            folded.add(relative.casefold())
            texts[relative] = raw.decode("utf-8-sig", errors="strict")
            hashes[relative] = hashlib.sha256(raw).hexdigest()
        if entries > MAX_ENTRIES:
            raise _Unsupported("workspace_entry_bound")
    return texts, hashes


def _paths(project, key="model-paths"):
    paths = project.get(key, ["models"])
    if not isinstance(paths, list) or not paths:
        raise _Unsupported("invalid_model_paths")
    result = []
    for value in paths:
        if not isinstance(value, str) or "\\" in value or not value or not _literal(value):
            raise _Unsupported("unsafe_model_path")
        path = PurePosixPath(value)
        if path.is_absolute() or ":" in value or any(part in (".", "..") for part in value.split("/")):
            raise _Unsupported("unsafe_model_path")
        if _excluded_directory(path):
            raise _Unsupported("excluded_model_path")
        folded = PurePosixPath(str(path).casefold())
        if any(folded == PurePosixPath(str(old).casefold())
               or folded.is_relative_to(PurePosixPath(str(old).casefold()))
               or PurePosixPath(str(old).casefold()).is_relative_to(folded) for old in result):
            raise _Unsupported("overlapping_model_paths")
        result.append(path)
    return result


def _config(value):
    if not isinstance(value, dict):
        raise _Unsupported("invalid_model_config")
    for key, item in value.items():
        if key not in CONFIG_KEYS:
            raise _Unsupported("unsupported_model_config:" + key)
        if not _literal(item):
            raise _Unsupported("dynamic_model_config:" + key)
        if key == "enabled" and type(item) is not bool:
            raise _Unsupported("non_boolean_enabled")
        if key in ("alias", "schema", "database", "materialized") and not isinstance(item, str):
            raise _Unsupported("invalid_model_config:" + key)
    return value


def _config_tree(tree):
    if not isinstance(tree, dict):
        raise _Unsupported("invalid_project_model_config")
    for key, value in tree.items():
        if key.startswith("+") or key in CONFIG_KEYS:
            _config({key.removeprefix("+"): value})
        elif not IDENTIFIER.fullmatch(key):
            raise _Unsupported("unresolved_config_inheritance")
        else:
            _config_tree(value)


def _effective(tree, project_name, directories, name):
    config, origins = {}, []
    scope = tree
    trail = []
    for part in [None, project_name, *directories, name]:
        if part is not None:
            scope = scope.get(part, {})
            trail.append(part)
        local = {key.removeprefix("+"): value for key, value in scope.items()
                 if key.startswith("+") or key in CONFIG_KEYS}
        _merge_config(config, local)
        if local:
            origins.append({"scope": "/".join(trail) or "models", "config": local})
    return config, origins


def _merge_config(config, local):
    for key, value in local.items():
        if key in config and (isinstance(value, (dict, list)) or isinstance(config[key], (dict, list))):
            raise _Unsupported("unresolved_config_merge:" + key)
        config[key] = value


def _check_named_scope(tree, project_name, directories, name):
    expected = (project_name, *directories, name)

    def visit(scope, trail=()):
        for key, item in scope.items():
            if key.startswith("+") or key in CONFIG_KEYS:
                continue
            location = (*trail, key)
            if key.casefold() == name.casefold() and location != expected:
                raise _Unsupported("model_config_outside_planned_scope:" + name)
            visit(item, location)

    visit(tree)


def _call(expression):
    try:
        return ast.parse(expression.strip(" -+\n\r\t"), mode="eval").body
    except SyntaxError as error:
        raise _Unsupported("unparsed_jinja_expression") from error


def _inline_and_vars(text, variables, evidence, path):
    config = {}
    expressions = EXPRESSION.findall(text)
    if text.count("{{") != len(expressions):
        raise _Unsupported("unclosed_jinja_expression")
    for expression in expressions:
        # This parses Python-shaped literal calls; it never evaluates Jinja.
        if not re.search(r"\b(config|var|env_var)\s*\(", expression):
            continue
        node = _call(expression)
        for call in (item for item in ast.walk(node) if isinstance(item, ast.Call)):
            if not isinstance(call.func, ast.Name):
                continue
            function = call.func.id
            if function == "env_var":
                raise _Unsupported("unfrozen_environment_variable")
            if function == "config":
                if call is not node or call.args or "{%" in text:
                    raise _Unsupported("dynamic_inline_config")
                try:
                    local = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
                except (ValueError, TypeError) as error:
                    raise _Unsupported("dynamic_inline_config") from error
                if None in local or len(local) != len(call.keywords):
                    raise _Unsupported("dynamic_inline_config")
                _merge_config(config, _config(local))
            if function == "var":
                if not 1 <= len(call.args) <= 2 or call.keywords:
                    raise _Unsupported("dynamic_variable_call")
                try:
                    name = ast.literal_eval(call.args[0])
                    default = ast.literal_eval(call.args[1]) if len(call.args) == 2 else None
                except (ValueError, TypeError) as error:
                    raise _Unsupported("dynamic_variable_call") from error
                if not isinstance(name, str) or not _literal(default):
                    raise _Unsupported("dynamic_variable_call")
                if name not in variables and len(call.args) != 2:
                    raise _Unsupported("unresolved_variable:" + name)
                evidence.append({"path": path, "name": name,
                                 "resolution": "root_project" if name in variables else "literal_default",
                                 "value": variables.get(name, default)})
    if re.search(r"\{%.*?\b(var|env_var|config)\s*\(", text, re.S):
        raise _Unsupported("dynamic_statement_configuration_or_variable")
    return config


def _documentation(text, blocks, seen=None):
    if not isinstance(text, str):
        raise _Unsupported("non_string_description")
    seen = set() if seen is None else seen
    result = []
    if "{%" in text or "{#" in text:
        raise _Unsupported("dynamic_documentation")
    for expression in EXPRESSION.findall(text):
        node = _call(expression)
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "doc" and len(node.args) == 1 and not node.keywords
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            raise _Unsupported("dynamic_documentation")
        name = node.args[0].value
        if name in seen:
            raise _Unsupported("cyclic_documentation")
        choices = blocks.get(name, [])
        if len(choices) != 1:
            raise _Unsupported("unresolved_or_ambiguous_doc:" + name)
        block = choices[0]
        result.append(block)
        result.extend(_documentation(block["text"], blocks, seen | {name}))
    if text.count("{{") != len(EXPRESSION.findall(text)):
        raise _Unsupported("dynamic_documentation")
    return result


def _discover(texts, hashes):
    if "dbt_project.yml" not in texts:
        raise _Unsupported("missing_dbt_project")
    project = _yaml(texts["dbt_project.yml"])
    name = project.get("name")
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
        raise _Unsupported("invalid_project_name")
    if project.get("config-version", 2) != 2:
        raise _Unsupported("unsupported_project_config_version")
    if "source-paths" in project:
        raise _Unsupported("legacy_model_paths")
    for key in ("on-run-start", "on-run-end"):
        if project.get(key):
            raise _Unsupported("project_execution_hooks")
    paths = _paths(project)
    for key in ("macro-paths", "docs-paths", "analysis-paths", "test-paths", "seed-paths", "snapshot-paths"):
        if key in project:
            _paths(project, key)
    tree = project.get("models", {})
    _config_tree(tree)
    variables = project.get("vars", {})
    if not isinstance(variables, dict) or not _literal(variables):
        raise _Unsupported("dynamic_project_variables")
    scoped = variables.get(name, {})
    if not isinstance(scoped, dict):
        raise _Unsupported("ambiguous_project_variable_scope")
    variables = {**variables, **scoped}
    variable_evidence = []
    implementations, declarations, blocks = {}, {}, {}
    for path, text in texts.items():
        if path.endswith(".md"):
            for block_name, body in DOC_BLOCK.findall(text):
                blocks.setdefault(block_name, []).append({"name": block_name, "text": body.strip(),
                                                          "path": path, "sha256": hashes[path]})
    for path, text in texts.items():
        pure = PurePosixPath(path)
        model_root = next((root for root in paths if pure.is_relative_to(root)), None)
        if model_root is None:
            continue
        if pure.suffix.lower() in (".sql", ".py"):
            model_name = pure.stem
            if not IDENTIFIER.fullmatch(model_name) or model_name.casefold() in implementations:
                raise _Unsupported("ambiguous_implementation_identity")
            if pure.suffix.lower() == ".py":
                raise _Unsupported("python_model_config_unverified")
            inline = _inline_and_vars(text, variables, variable_evidence, path)
            implementations[model_name.casefold()] = {"name": model_name, "path": path,
                                                      "model_root": model_root.as_posix(),
                                                      "inline_config": inline, "sha256": hashes[path]}
        if pure.suffix.lower() not in (".yml", ".yaml"):
            continue
        document = _yaml(text)
        if any(re.search(r"\b(var|env_var)\s*\(", expression) for expression in EXPRESSION.findall(text)):
            raise _Unsupported("dynamic_yaml_variable")
        models = document.get("models", [])
        if not isinstance(models, list):
            raise _Unsupported("invalid_model_declarations")
        for index, model in enumerate(models):
            if not isinstance(model, dict):
                raise _Unsupported("invalid_model_declaration")
            model_name = model.get("name")
            if not isinstance(model_name, str) or not IDENTIFIER.fullmatch(model_name):
                raise _Unsupported("invalid_declared_identity")
            identity = model_name.casefold()
            if identity in declarations:
                raise _Unsupported("ambiguous_declared_identity:" + model_name)
            declarations[identity] = (model, pure, model_root, index)
    missing, disabled, existing = [], [], []
    for identity, (model, yaml_path, model_root, index) in sorted(declarations.items()):
        model_name = model["name"]
        implementation = implementations.get(identity)
        if implementation and implementation["name"] != model_name:
            raise _Unsupported("case_ambiguous_model_identity:" + model_name)
        proposed = yaml_path.parent / (model_name + ".sql")
        target = PurePosixPath(implementation["path"]) if implementation else proposed
        target_root = PurePosixPath(implementation["model_root"]) if implementation else model_root
        directories = target.relative_to(target_root).parent.parts
        _check_named_scope(tree, name, directories, model_name)
        effective, origins = _effective(tree, name, directories, model_name)
        yaml_config = _config(model.get("config", {}))
        if "enabled" in model:
            raise _Unsupported("legacy_model_enabled_configuration")
        _merge_config(effective, yaml_config)
        if implementation:
            _merge_config(effective, implementation["inline_config"])
        record = {"name": model_name, "identity": name + "." + model_name,
                  "model_path": target.as_posix(), "model_root": target_root.as_posix(),
                  "placement": "existing_implementation" if implementation else "proposed_beside_public_declaration",
                  "effective_config": effective, "config_scopes": origins,
                  "yaml_config": yaml_config,
                  "source_provenance": {"path": yaml_path.as_posix(), "sha256": hashes[str(yaml_path)],
                                        "model_index": index, "origin": "public_yaml"}}
        if effective.get("enabled", True) is False:
            disabled.append(record)
            continue
        if implementation:
            existing.append({**record, "implementation_sha256": implementation["sha256"]})
            continue
        if target.as_posix().casefold() in {path.casefold() for path in texts}:
            raise _Unsupported("occupied_model_target")
        columns = model.get("columns", [])
        if not isinstance(columns, list):
            raise _Unsupported("invalid_columns:" + model_name)
        seen_columns = set()
        for column in columns:
            if (not isinstance(column, dict) or not isinstance(column.get("name"), str)
                    or not column["name"].strip() or "\x00" in column["name"]):
                raise _Unsupported("invalid_columns:" + model_name)
            if column["name"].casefold() in seen_columns:
                raise _Unsupported("ambiguous_columns:" + model_name)
            seen_columns.add(column["name"].casefold())
            if not _literal(column.get("name")):
                raise _Unsupported("dynamic_column_name")
        doc_blocks = _documentation(model.get("description", ""), blocks)
        for column in columns:
            doc_blocks.extend(_documentation(column.get("description", ""), blocks))
        if not _literal(model.get("docs", {})):
            raise _Unsupported("dynamic_model_docs_configuration")
        record.update({"columns": columns, "description": model.get("description", ""),
                       "docs": model.get("docs", {}), "public_model_contract": model,
                       "documentation_blocks": list({(b["path"], b["name"]): b for b in doc_blocks}.values())})
        missing.append(record)
    return {"project": name, "model_paths": [str(path) for path in paths],
            "missing_models": missing, "disabled_models": disabled, "existing_models": existing,
            "implementations": list(implementations.values()), "variable_resolutions": variable_evidence,
            "root_project_vars": variables}


def plan_public_contract_jobs(workspace):
    """Return a frozen public-metadata plan; never render Jinja, write, or run DBT.

    A missing model is placed beside its declaring YAML, NOT inferred to have had
    that original path. Multiple missing models need an explicit execution order;
    this prototype accepts no order source and therefore falls back for all of them.
    Snapshot verification must compare both the file set and every hash, under
    these same exclusions/bounds, before any future executor uses the plan.
    """
    result = {"status": "fallback", "reasons": [], "jobs": [], "model_calls": 0,
              "sql_generated": False, "runtime_integration": "not_implemented",
              "future_executor_requires_shared_http_budget": 20,
              "correctness_certified": False,
              "snapshot": {"complete": False, "files": {},
                           "scope": "Public .sql/.py/.yml/.yaml/.md metadata only; no DB/seed contents.",
                           "excluded_root_directories": sorted(ROOT_EXCLUDED),
                           "excluded_package_artifact_directories": ["dbt_packages/*/target", "dbt_packages/*/logs", "dbt_packages/*/__pycache__"],
                           "hidden_paths_excluded": True,
                           "bounds": {"files": MAX_FILES, "file_bytes": MAX_FILE_BYTES,
                                      "total_bytes": MAX_TOTAL_BYTES, "entries": MAX_ENTRIES}},
              "limitations": ["Proposed missing-model placement, not an inferred original path.",
                              "No dependency inference, SQL, source bridge, DB access, or execution.",
                              "Caller must still validate source bindings, contracts, and shared HTTP budget."]}
    try:
        original = Path(workspace).absolute()
        if _linked(original) or os.path.normcase(str(original)) != os.path.normcase(str(original.resolve())):
            raise _Unsupported("unsafe_workspace_root")
        root = original.resolve()
        texts, hashes = _inventory(root)
        result["snapshot"].update({"complete": True, "files": hashes,
                                  "manifest_sha256": hashlib.sha256(
                                      "\n".join(f"{path}\t{sha}" for path, sha in sorted(hashes.items())).encode()
                                  ).hexdigest()})
        result.update(_discover(texts, hashes))
        for job in result["missing_models"]:
            if (root / job["model_path"]).exists():
                raise _Unsupported("occupied_model_target")
        # Recheck the inventory, not only listed hashes, to catch additions too.
        _, after = _inventory(root)
        if hashes != after:
            result["snapshot"]["complete"] = False
            raise _Unsupported("metadata_changed_during_planning")
        missing = result["missing_models"]
        if not missing:
            result["reasons"].append("no_missing_enabled_models")
        elif len(missing) != 1:
            result["reasons"].append("multiple_missing_models_without_explicit_order")
        elif not missing[0]["columns"]:
            result["reasons"].append("missing_explicit_columns")
        else:
            result.update(status="candidate", jobs=missing)
    except (_Unsupported, OSError, UnicodeError, RecursionError) as error:
        result["reasons"].append(str(error) if isinstance(error, _Unsupported) else type(error).__name__)
    return result
