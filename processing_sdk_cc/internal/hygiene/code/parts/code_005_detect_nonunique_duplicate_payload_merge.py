def _detect_nonunique_duplicate_payload_merge(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if ".merge(" not in code or "[[" not in code:
        return []
    raw_headers: dict[str, list[str]] = {}
    raw_path_by_name: dict[str, Path] = {}
    for path_like in raw_paths or []:
        path = Path(path_like)
        header = _read_csv_header(path)
        if header:
            raw_headers[path.name] = header
            raw_headers[path.stem] = header
            raw_path_by_name[path.name] = path
            raw_path_by_name[path.stem] = path
    if not raw_headers:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    columns: dict[str, set[str]] = {}
    input_name_by_var: dict[str, str] = {}
    merges: list[dict[str, Any]] = []

    def _process(statements: list[ast.stmt]) -> None:
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _process(list(statement.body))
                continue
            if isinstance(statement, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
                nested: list[ast.stmt] = []
                for attr in ("body", "orelse", "finalbody"):
                    nested.extend(getattr(statement, attr, []) or [])
                for handler in getattr(statement, "handlers", []) or []:
                    nested.extend(getattr(handler, "body", []) or [])
                if nested:
                    _process(nested)
                continue
            if not isinstance(statement, ast.Assign):
                continue
            target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
            if not target_names:
                continue
            input_name = _read_csv_input_name(statement.value)
            if input_name:
                normalized = Path(input_name).name
                header = raw_headers.get(normalized) or raw_headers.get(Path(input_name).stem)
                if header:
                    for target in target_names:
                        columns[target] = set(header)
                        input_name_by_var[target] = normalized
                continue
            merge = _merge_call_parts(statement.value)
            if merge:
                left_cols = columns.get(merge["left"], set())
                right_cols = set(merge.get("right_columns") or columns.get(merge["right"], set()))
                keys = set(merge["keys"])
                payload_cols = sorted(right_cols - keys)
                right_input_name = input_name_by_var.get(merge["right"])
                right_path = raw_path_by_name.get(right_input_name or "")
                key = next(iter(keys), "")
                if (
                    left_cols
                    and right_cols
                    and payload_cols
                    and set(payload_cols).issubset(left_cols)
                    and len(keys) == 1
                    and right_path is not None
                    and _csv_column_has_duplicates(right_path, key)
                ):
                    for target in target_names:
                        merges.append(
                            {
                                "target": target,
                                "right": merge["right"],
                                "key": key,
                                "payload_columns": payload_cols,
                                "right_input": right_input_name,
                            }
                        )
                if left_cols and right_cols:
                    merged = _merge_output_columns(
                        left_cols,
                        right_cols,
                        keys=keys,
                        suffixes=merge["suffixes"],
                    )
                    for target in target_names:
                        columns[target] = set(merged)
                continue
            source = _copy_source_name(statement.value)
            if source and source in columns:
                for target in target_names:
                    columns[target] = set(columns[source])

    _process(list(tree.body))
    if not merges:
        return []
    return [
        CodeHygieneIssue(
            code="nonunique_duplicate_payload_merge_row_explosion",
            severity="warning",
            message=(
                "The script merges a non-unique right table only to add payload columns that already exist in "
                "the current result, which can multiply rows without adding requested information."
            ),
            evidence=json.dumps({"merges": merges}, ensure_ascii=False),
            recommendation="Skip the duplicate-payload merge or aggregate/deduplicate the right table before merging.",
        )
    ]

def _detect_categorical_unknown_missing_values_not_filled(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    if "Unknown" not in task_objective or "Unknown" not in code or ".replace(" not in code:
        return []
    if not re.search(r"Unknown\s+(?:remains|remain|keeps|keep|stays|stay)\s+Unknown", task_objective, flags=re.IGNORECASE):
        return []
    columns: list[str] = []
    pattern = re.compile(
        r"\b(?P<frame>[A-Za-z_]\w*)\s*\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]\s*="
        r"[^\n]*\.replace\([^\n]*['\"]Unknown['\"][^\n]*\)",
        flags=re.MULTILINE,
    )
    for match in pattern.finditer(code):
        column = match.group("column")
        frame = match.group("frame")
        tail = code[match.end() : match.end() + 300]
        if re.search(
            rf"{re.escape(frame)}\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*="
            rf"[^\n]*\.fillna\(\s*['\"]Unknown['\"]\s*\)",
            tail,
        ):
            continue
        if column not in columns:
            columns.append(column)
    if not columns:
        return []
    return [
        CodeHygieneIssue(
            code="categorical_unknown_missing_values_not_filled",
            severity="warning",
            message=(
                "The public task says Unknown remains Unknown, but the script standardizes the categorical "
                "column without filling missing values introduced by joins."
            ),
            evidence=json.dumps({"columns": columns}, ensure_ascii=False),
            recommendation="After categorical standardization, fill missing values in that column with 'Unknown'.",
        )
    ]

def _detect_custom_rank_sort_ascending_for_descending_task(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "descending" not in task_lower or "_severity_rank" not in code:
        return []
    if not re.search(r"violation_severity[^\n.]*descending", task_objective, flags=re.IGNORECASE):
        return []
    if not re.search(
        r"sort_values\(\s*\[[^\]]*['\"]_severity_rank['\"][^\]]*\]\s*,\s*ascending\s*=\s*\[[^\]]*True\s*,\s*True[^\]]*\]",
        code,
        flags=re.MULTILINE,
    ):
        return []
    return [
        CodeHygieneIssue(
            code="custom_rank_sort_ascending_for_descending_task",
            severity="warning",
            message=(
                "The task requests descending order for the categorical severity field, but the script sorts "
                "the derived severity rank ascending."
            ),
            evidence="sort_values includes _severity_rank with ascending=[..., True] while task says violation_severity descending",
            recommendation="Sort the derived severity rank with descending direction for that key.",
        )
    ]

def _detect_raw_input_merge_without_overlap_projection(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if ".merge(" not in code or "_sdk_project_right_payload" in code:
        return []
    symbol_columns = _input_columns_by_symbol(raw_paths)
    if not symbol_columns:
        return []
    input_symbols = {symbol for symbol in symbol_columns if re.fullmatch(r"input\d+", symbol)}
    if not input_symbols:
        return []
    pattern = re.compile(
        r"\b\w+\.merge\(\s*(?P<right>input\d+)\s*,\s*"
        r"on\s*=\s*(?P<on>['\"][^'\"]+['\"]|\[[^\]]+\])(?P<tail>\s*(?:,[^)]*)?)\)",
        flags=re.DOTALL,
    )
    right_symbols: list[str] = []
    details: list[dict[str, Any]] = []
    for match in pattern.finditer(code):
        tail = match.group("tail") or ""
        if "suffixes" in tail or "[[" in match.group(0):
            continue
        right = match.group("right")
        right_cols = symbol_columns.get(right, set())
        if not right_cols:
            continue
        right_index = _input_symbol_index(right)
        earlier_cols: set[str] = set()
        for symbol in input_symbols:
            if _input_symbol_index(symbol) < right_index:
                earlier_cols.update(symbol_columns.get(symbol, set()))
        keys = set(_parse_merge_on_columns(match.group("on")))
        overlap = sorted((right_cols & earlier_cols) - keys)
        if not overlap:
            continue
        right_symbols.append(right)
        details.append({"right": right, "keys": sorted(keys), "overlap": overlap})
    if not right_symbols:
        return []
    return [
        CodeHygieneIssue(
            code="raw_input_merge_without_overlap_projection",
            severity="warning",
            message="The script directly merges a raw right input that has non-key column names already present on the left side; pandas will suffix those columns and may break later exact-column references.",
            evidence=json.dumps({"right_symbols": sorted(set(right_symbols)), "details": details}, ensure_ascii=False),
            recommendation="Project the right side to merge keys plus columns not already present on the left before merging, unless the task explicitly requires duplicated columns.",
        )
    ]

def _read_csv_input_name(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Name) and node.func.id.lower() in {"read_csv", "load_csv"} and node.args:
        return _literal_string(node.args[0])
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "read_csv"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pd"
        and node.args
    ):
        literal = _literal_string(node.args[0])
        if literal:
            return literal
        arg = node.args[0]
        if isinstance(arg, ast.Subscript):
            key = _literal_string(arg.slice)
            if key:
                return key
    return None

def _rename_columns_call_parts(node: ast.AST) -> dict[str, Any] | None:
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "rename"
    ):
        return None
    source = _copy_source_name(node.func.value)
    mapping_node = _keyword(node, "columns")
    if not isinstance(mapping_node, ast.Dict):
        return None
    mapping: dict[str, str] = {}
    for key_node, value_node in zip(mapping_node.keys, mapping_node.values):
        key = _literal_string(key_node)
        value = _literal_string(value_node)
        if key is not None and value is not None:
            mapping[key] = value
    if not source or not mapping:
        return None
    return {"source": source, "mapping": mapping}

def _ordered_merge_on_keys(node: ast.Call) -> list[str]:
    on_node = _keyword(node, "on")
    if on_node is not None:
        return _literal_string_list(on_node)
    left = _literal_string_list(_keyword(node, "left_on"))
    right = _literal_string_list(_keyword(node, "right_on"))
    return left if left == right else []

def _merge_output_key_set(node: ast.Call) -> set[str]:
    on_node = _keyword(node, "on")
    if on_node is not None:
        return set(_literal_string_list(on_node))
    return set(_literal_string_list(_keyword(node, "left_on"))) | set(
        _literal_string_list(_keyword(node, "right_on"))
    )

def _merge_call_names(node: ast.AST) -> tuple[str, str] | None:
    if not isinstance(node, ast.Call):
        return None
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pd"
        and len(node.args) >= 2
        and isinstance(node.args[0], ast.Name)
        and isinstance(node.args[1], ast.Name)
    ):
        return node.args[0].id, node.args[1].id
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        and isinstance(node.func.value, ast.Name)
        and node.args
        and isinstance(node.args[0], ast.Name)
    ):
        return node.func.value.id, node.args[0].id
    return None

def _detect_merge_on_right_payload_key(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if "merge" not in code or "on" not in code:
        return []
    raw_columns = _input_columns_by_symbol(raw_paths)
    if not raw_columns:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    columns: dict[str, set[str]] = {name: set(values) for name, values in raw_columns.items()}
    replacements: list[dict[str, Any]] = []

    for statement in tree.body:
        statements = list(statement.body) if isinstance(statement, ast.FunctionDef) else [statement]
        for node in ast.walk(ast.Module(body=statements, type_ignores=[])):
            if not isinstance(node, ast.Assign):
                continue
            target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if not target_names:
                continue

            input_name = _read_csv_input_name(node.value)
            if input_name:
                header = raw_columns.get(input_name.rsplit(".", 1)[0], set())
                if header:
                    for target_name in target_names:
                        columns[target_name] = set(header)
                continue

            renamed = _rename_columns_call_parts(node.value)
            if renamed and renamed["source"] in columns:
                updated = set(columns[renamed["source"]])
                for before, after in renamed["mapping"].items():
                    if before in updated:
                        updated.remove(before)
                        updated.add(after)
                for target_name in target_names:
                    columns[target_name] = set(updated)
                continue

            dropped = _drop_columns_call_parts(node.value)
            if dropped and dropped["source"] in columns:
                updated = set(columns[dropped["source"]]) - set(dropped["columns"])
                for target_name in target_names:
                    columns[target_name] = set(updated)
                continue

            merge_names = _merge_call_names(node.value)
            if merge_names:
                left, right = merge_names
                left_columns = columns.get(left, set())
                right_columns = columns.get(right, set())
                keys = _ordered_merge_on_keys(node.value)
                if left_columns and right_columns and keys:
                    missing_left = [key for key in keys if key not in left_columns and key in right_columns]
                    missing_right = [key for key in keys if key in left_columns and key not in right_columns]
                    keep_keys = [key for key in keys if key in left_columns and key in right_columns]
                    missing = missing_left + missing_right
                    if missing and keep_keys and len(keep_keys) < len(keys):
                        replacements.append(
                            {
                                "start_line": int(getattr(node.value, "lineno", 0) or 0),
                                "end_line": int(getattr(node.value, "end_lineno", 0) or 0),
                                "left": left,
                                "right": right,
                                "drop_keys": missing,
                                "keep_keys": keep_keys,
                            }
                        )
                    suffixes = _literal_string_list(_keyword(node.value, "suffixes"))
                    suffix_pair = tuple(suffixes[:2]) if len(suffixes) == 2 else ("_x", "_y")
                    merged = _merge_output_columns(
                        left_columns,
                        right_columns,
                        keys=set(keys) - set(missing),
                        suffixes=suffix_pair,  # type: ignore[arg-type]
                    )
                    for target_name in target_names:
                        columns[target_name] = set(merged)
                continue

            source = _copy_source_name(node.value)
            if source and source in columns:
                for target_name in target_names:
                    columns[target_name] = set(columns[source])
            for target in node.targets:
                subscript = _subscript_string_key(target)
                if subscript:
                    frame, key = subscript
                    columns.setdefault(frame, set()).add(key)

    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="merge_on_includes_right_payload_key_missing_from_left",
            severity="warning",
            message="A merge(on=[...]) includes a key column that is present on the right table but absent from the current left result; this often means a right payload column was mistaken for a join key.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Remove right-only payload columns from the merge key list and let the merge introduce them as right-side payload columns.",
        )
    ]

def _public_entity_match_key_sets(task_objective: str) -> list[list[str]]:
    if not task_objective:
        return []
    lowered = task_objective.lower()
    if "same entity" not in lowered and "matched result" not in lowered and "match rows" not in lowered:
        return []
    key_sets: list[list[str]] = []
    pattern = re.compile(
        r"based\s+on\s+(?P<body>[A-Za-z_][\w.]*\s*(?:(?:,|\band\b)\s*[A-Za-z_][\w.]*)+)\s+columns?",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective):
        context = task_objective[max(0, match.start() - 220) : min(len(task_objective), match.end() + 220)].lower()
        if "same entity" not in context and "match rows" not in context and "matched result" not in context:
            continue
        keys = re.findall(r"[A-Za-z_][\w.]*", match.group("body"))
        cleaned = [key for key in keys if key.lower() not in {"and", "or"}]
        if len(cleaned) >= 2 and cleaned not in key_sets:
            key_sets.append(cleaned)
    return key_sets

def _public_entity_match_payload_preserve_key_sets(task_objective: str) -> list[set[str]]:
    """Return public entity-match key sets whose local rule is payload-supplementing.

    These rules still benefit from composite-key normalization, but the join
    direction should preserve the current result because the public text asks to
    supplement/add payload columns rather than filter down to matched rows.
    """

    if not task_objective:
        return []
    key_sets: list[set[str]] = []
    pattern = re.compile(
        r"based\s+on\s+(?P<body>[A-Za-z_][\w.]*\s*(?:(?:,|\band\b)\s*[A-Za-z_][\w.]*)*)\s+columns?",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective):
        context = task_objective[max(0, match.start() - 260) : min(len(task_objective), match.end() + 320)].lower()
        if "same entity" not in context and "match rows" not in context and "matched result" not in context:
            continue
        payload_context = (
            "supplement with" in context
            or "supplement columns" in context
            or "add the" in context and " column" in context
            or "prioritize keeping all columns" in context
            or "prioritize keeping" in context and "from the result" in context
            or "prioritize keeping" in context and "from rule" in context
        )
        if not payload_context:
            continue
        keys = re.findall(r"[A-Za-z_][\w.]*", match.group("body"))
        cleaned = {key for key in keys if key.lower() not in {"and", "or"}}
        if cleaned:
            key_sets.append(cleaned)
    return key_sets

def _detect_public_composite_entity_match_single_key(
    code: str,
    task_objective: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    key_sets = _public_entity_match_key_sets(task_objective)
    if not key_sets or "merge" not in code:
        return []
    raw_columns = _input_columns_by_symbol(raw_paths)
    if not raw_columns:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    columns: dict[str, set[str]] = {name: set(values) for name, values in raw_columns.items()}
    replacements: list[dict[str, Any]] = []

    for statement in tree.body:
        statements = list(statement.body) if isinstance(statement, ast.FunctionDef) else [statement]
        for node in ast.walk(ast.Module(body=statements, type_ignores=[])):
            if not isinstance(node, ast.Assign):
                continue
            target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if not target_names:
                continue

            input_name = _read_csv_input_name(node.value)
            if input_name:
                header = raw_columns.get(Path(input_name).stem, set())
                if header:
                    for target_name in target_names:
                        columns[target_name] = set(header)
                continue

            renamed = _rename_columns_call_parts(node.value)
            if renamed and renamed["source"] in columns:
                updated = set(columns[renamed["source"]])
                for before, after in renamed["mapping"].items():
                    if before in updated:
                        updated.remove(before)
                        updated.add(after)
                for target_name in target_names:
                    columns[target_name] = set(updated)
                continue

            dropped = _drop_columns_call_parts(node.value)
            if dropped and dropped["source"] in columns:
                updated = set(columns[dropped["source"]]) - set(dropped["columns"])
                for target_name in target_names:
                    columns[target_name] = set(updated)
                continue

            merge_names = _merge_call_names(node.value)
            if merge_names and isinstance(node.value, ast.Call):
                left, right = merge_names
                left_columns = columns.get(left, set())
                right_columns = columns.get(right, set())
                current_keys = _ordered_merge_on_keys(node.value)
                if left_columns and right_columns and current_keys:
                    for key_set in key_sets:
                        missing = [key for key in key_set if key not in current_keys]
                        if not missing or not set(current_keys).issubset(set(key_set)):
                            continue
                        if not all(key in left_columns and key in right_columns for key in missing):
                            continue
                        replacements.append(
                            {
                                "start_line": int(getattr(node.value, "lineno", 0) or 0),
                                "end_line": int(getattr(node.value, "end_lineno", 0) or 0),
                                "left": left,
                                "right": right,
                                "current_keys": current_keys,
                                "add_keys": missing,
                            }
                        )
                        break
                    suffixes = _literal_string_list(_keyword(node.value, "suffixes"))
                    suffix_pair = tuple(suffixes[:2]) if len(suffixes) == 2 else ("_x", "_y")
                    merged = _merge_output_columns(left_columns, right_columns, keys=set(current_keys), suffixes=suffix_pair)  # type: ignore[arg-type]
                    for target_name in target_names:
                        columns[target_name] = set(merged)
                continue

            source = _copy_source_name(node.value)
            if source and source in columns:
                for target_name in target_names:
                    columns[target_name] = set(columns[source])
            for target in node.targets:
                subscript = _subscript_string_key(target)
                if subscript:
                    frame, key = subscript
                    columns.setdefault(frame, set()).add(key)

    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="public_composite_entity_match_single_key_merge",
            severity="warning",
            message="The public task asks to match the same entity using a composite key, but the generated merge uses only part of that key.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Add the omitted public key columns to the merge condition, normalizing text keys when the task describes entity matching.",
        )
    ]

def _detect_public_entity_match_left_join(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    if "merge" not in code:
        return []
    lowered = task_objective.lower()
    if "same entity" not in lowered and "matched result" not in lowered and "match rows" not in lowered:
        return []
    if any(term in lowered for term in ("preserve all rows", "keep all rows", "all rows from the left", "left table rows")):
        return []
    if re.search(r"retain(?:ing)?\s+all\s+columns\s+from\s+input\d+", lowered) and not any(
        term in lowered
        for term in ("matched rows only", "only matched", "intersection", "inner join", "keep only matching")
    ):
        return []
    public_keys = {key for key_set in _public_entity_match_key_sets(task_objective) for key in key_set}
    payload_preserve_key_sets = _public_entity_match_payload_preserve_key_sets(task_objective)
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    replacements: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        how = _merge_how_keyword(node)
        if how != "left":
            continue
        keys = set(_ordered_merge_on_keys(node))
        if public_keys and not (keys & public_keys):
            continue
        if any(keys and keys.issubset(preserve_keys) for preserve_keys in payload_preserve_key_sets):
            continue
        if _is_left_payload_fill_or_update_merge(node, code):
            continue
        replacements.append(
            {
                "start_line": int(getattr(node, "lineno", 0) or 0),
                "end_line": int(getattr(node, "end_lineno", 0) or 0),
                "keys": sorted(keys),
            }
        )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="public_entity_match_written_as_left_join",
            severity="warning",
            message="The public task describes matched entity rows, but the script uses a left join that can keep unmatched rows.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Use an inner join for matched-result entity merges unless the public task explicitly says to preserve unmatched left rows.",
        )
    ]

def _is_left_payload_fill_or_update_merge(node: ast.Call, code: str) -> bool:
    suffixes = _literal_string_list(_keyword(node, "suffixes"))
    if len(suffixes) == 2 and suffixes[0] == "" and suffixes[1].lower() in {"_fill", "_new", "_update"}:
        return True
    right_columns: set[str] = set()
    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "pd":
        right_arg = node.args[1] if len(node.args) >= 2 else None
    else:
        right_arg = node.args[0] if node.args else None
    projected = _projected_name_and_columns(right_arg)
    if projected:
        right_columns = set(projected[1])
    payload_markers = ("fill", "new", "update", "replacement", "corrected")
    if any(any(marker in column.lower() for marker in payload_markers) for column in right_columns):
        return True
    if len(suffixes) == 2 and suffixes[0] == "" and suffixes[1]:
        end_line = int(getattr(node, "end_lineno", 0) or getattr(node, "lineno", 0) or 0)
        tail = "\n".join(code.splitlines()[end_line : end_line + 30]) if end_line else ""
        suffix = re.escape(suffixes[1])
        suffixed_reference = rf"['\"][^'\"]+{suffix}['\"]"
        if re.search(suffixed_reference, tail) and re.search(
            r"\b(?:fillna|combine_first|where|mask|update)\s*\(",
            tail,
            flags=re.IGNORECASE,
        ):
            return True
    return False

def _detect_append_rows_missing_derived_group_key(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    task = " ".join(str(task_objective or "").split()).lower()
    if not task or "append" not in task or "price_category" not in task or "group by" not in task:
        return []
    if "avg_price" not in task or "new row" not in task:
        return []
    loop_align_snippets = [
        "def cat(",
        "r8_aligned = pd.DataFrame(columns=r7_cols)",
        "r8_aligned[c] = pd.NA",
        "pd.concat([r7, r8_aligned]",
        "group_keys = [\"type1\", \"price_category\"]",
        "\"group_count\"",
    ]
    reindex_append = (
        "price_category" in code
        and "avg_price" in code
        and ("def cat(" in code or "pd.cut" in code)
        and "pd.concat([" in code
        and ".reindex(columns=" in code
        and ".columns.union(" in code
        and ".groupby(" in code
        and "group_count" in code
    )
    if not all(snippet in code for snippet in loop_align_snippets) and not reindex_append:
        return []
    return [
        CodeHygieneIssue(
            code="append_rows_missing_derived_group_key",
            severity="warning",
            message=(
                "The public task derives price_category before appending new rows, then groups by price_category. "
                "The script aligns appended rows to the old schema with pd.NA, so appended rows can be excluded "
                "from the later groupby count."
            ),
            evidence=json.dumps({"derived_key": "price_category", "source_metric": "avg_price"}, ensure_ascii=False),
            recommendation=(
                "Fill price_category for appended rows from avg_price before concat/groupby, and keep group_count "
                "at the lifecycle tail unless the public task gives a different output order."
            ),
        )
    ]

def _groupby_size_rename_assignment(node: ast.Assign) -> dict[str, Any] | None:
    target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
    if len(target_names) != 1:
        return None
    value = node.value
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "rename"
        and isinstance(value.func.value, ast.Call)
    ):
        return None
    size_call = value.func.value
    if not (
        isinstance(size_call.func, ast.Attribute)
        and size_call.func.attr == "size"
        and isinstance(size_call.func.value, ast.Call)
    ):
        return None
    groupby_call = size_call.func.value
    if not (
        isinstance(groupby_call.func, ast.Attribute)
        and groupby_call.func.attr == "groupby"
        and isinstance(groupby_call.func.value, ast.Name)
    ):
        return None
    keys: list[str] = []
    if groupby_call.args:
        keys = _literal_string_list(groupby_call.args[0])
    if not keys:
        keys = _literal_string_list(_keyword(groupby_call, "by"))
    if not keys:
        return None
    return {
        "target": target_names[0],
        "source": groupby_call.func.value.id,
        "keys": keys,
        "lineno": int(getattr(node, "lineno", 0) or 0),
    }

def _detect_groupby_count_drops_later_sort_columns(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    task = " ".join(str(task_objective or "").split()).lower()
    if not task or "group" not in task or "count" not in task or "sort" not in task:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    assignments: dict[str, dict[str, Any]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            info = _groupby_size_rename_assignment(node)
            if info:
                assignments[info["target"]] = info
    if not assignments:
        return []
    issues: list[CodeHygieneIssue] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "sort_values"
            and isinstance(node.func.value, ast.Name)
        ):
            continue
        target = node.func.value.id
        info = assignments.get(target)
        if not info:
            continue
        sort_columns = _literal_string_list(_keyword(node, "by"))
        if not sort_columns and node.args:
            sort_columns = _literal_string_list(node.args[0])
        missing_after_count = [
            column
            for column in sort_columns
            if column not in set(info["keys"]) | {"group_count", "size", "count"}
        ]
        if not missing_after_count:
            continue
        evidence = {
            "target": target,
            "source": info["source"],
            "keys": info["keys"],
            "sort_columns": missing_after_count,
            "groupby_lineno": info.get("lineno"),
            "sort_lineno": int(getattr(node, "lineno", 0) or 0),
        }
        issues.append(
            CodeHygieneIssue(
                code="groupby_count_drops_later_sort_columns",
                severity="warning",
                message=(
                    "The script computes a groupby count-only table and later sorts it by non-key columns "
                    "that were dropped by the count aggregation."
                ),
                evidence=json.dumps(evidence, ensure_ascii=False),
                recommendation=(
                    "Preserve first-value columns during the groupby-count step when later public operations "
                    "need those columns for sorting or final output."
                ),
            )
        )
    return issues

def _groupby_transform_count_assignment(node: ast.Assign) -> dict[str, Any] | None:
    if not isinstance(node.value, ast.Call):
        return None
    call = node.value
    if not (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "transform"
        and call.args
        and _literal_string(call.args[0]) == "count"
    ):
        return None
    if len(node.targets) != 1:
        return None
    target = node.targets[0]
    subscript = _subscript_string_key(target)
    if not subscript:
        return None
    target_frame, target_column = subscript
    if target_column != "group_count":
        return None

    value = call.func.value
    if isinstance(value, ast.Subscript):
        value = value.value
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "groupby"
        and isinstance(value.func.value, ast.Name)
    ):
        return None
    source_frame = value.func.value.id
    if source_frame != target_frame:
        return None
    keys: list[str] = []
    if value.args:
        keys = _literal_string_list(value.args[0])
    if not keys:
        keys = _literal_string_list(_keyword(value, "by"))
    if not keys:
        return None
    return {
        "frame": target_frame,
        "column": target_column,
        "keys": keys,
        "line": int(getattr(node, "lineno", 0) or 0),
        "end_line": int(getattr(node, "end_lineno", 0) or getattr(node, "lineno", 0) or 0),
    }

def _detect_groupby_transform_count_keeps_detail_rows(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    task = " ".join(str(task_objective or "").split()).lower()
    if not task or "group" not in task or "count" not in task or "group_count" not in task:
        return []
    feature_column_markers = (
        "feature column named group_count",
        "add a feature column named group_count",
        "add a new column named group_count",
    )
    if any(marker in task for marker in feature_column_markers):
        return []
    if "transform" not in code or "group_count" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    issues: list[CodeHygieneIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        info = _groupby_transform_count_assignment(node)
        if not info:
            continue
        evidence = {
            "frame": info["frame"],
            "keys": info["keys"],
            "line": info["line"],
            "end_line": info["end_line"],
        }
        issues.append(
            CodeHygieneIssue(
                code="groupby_transform_count_keeps_detail_rows",
                severity="warning",
                message=(
                    "The public task asks for a group-level count table, but the script uses transform('count'), "
                    "which keeps one row per detail record."
                ),
                evidence=json.dumps(evidence, ensure_ascii=False),
                recommendation=(
                    "After computing group_count, collapse to one representative row per public group key and "
                    "project group keys first before later sort/top-k/final output."
                ),
            )
        )
    return issues

def _detect_append_groupby_agg_drops_payload_columns(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    task = " ".join(str(task_objective or "").split()).lower()
    if not task or "append" not in task or "group" not in task or "count" not in task:
        return []
    if "pd.concat" not in code or ".agg(" not in code or "group_count" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    issues: list[CodeHygieneIssue] = []
    for statement in ast.walk(tree):
        if not isinstance(statement, ast.Assign):
            continue
        info = _groupby_agg_assignment_info(statement)
        if not info:
            continue
        outputs = [str(output) for output in info.get("outputs", [])]
        if "group_count" not in outputs:
            continue
        payload_outputs = [output for output in outputs if output not in set(info["keys"]) | {"group_count"}]
        if len(payload_outputs) >= 6:
            continue
        evidence = {
            "target": info["target"],
            "source": info["source"],
            "keys": info["keys"],
            "outputs": outputs,
            "start_line": info.get("line"),
            "end_line": info.get("end_line"),
        }
        issues.append(
            CodeHygieneIssue(
                code="append_groupby_agg_drops_payload_columns",
                severity="warning",
                message=(
                    "The script appends rows into a multi-column table, then performs a groupby/count aggregation "
                    "that keeps only a small subset of payload columns."
                ),
                evidence=json.dumps(evidence, ensure_ascii=False),
                recommendation=(
                    "Preserve all non-key source columns with first-value aggregation during append/groupby/count "
                    "unless the public task explicitly requests a reduced projection."
                ),
            )
        )
    return issues

def _public_payload_columns_added_to_result(task_objective: str) -> set[str]:
    if not task_objective:
        return set()
    pattern = re.compile(
        r"\badd\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column\b[^.。;\n]{0,220}\bto\s+(?:the\s+)?(?:current\s+)?result\b",
        flags=re.IGNORECASE,
    )
    return {match.group("column") for match in pattern.finditer(task_objective)}

def _is_merge_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Attribute) and node.func.attr == "merge":
        return True
    return False

def _merge_how_keyword(node: ast.Call) -> str | None:
    for keyword in node.keywords:
        if keyword.arg == "how":
            return _literal_string(keyword.value)
    return None

def _ast_contains_any_literal_string(node: ast.AST, values: set[str]) -> bool:
    if not values:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value in values:
            return True
    return False

def _detect_payload_column_add_inner_join(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    payload_columns = _public_payload_columns_added_to_result(task_objective)
    if not payload_columns or "merge" not in code or "inner" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    spans: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        if _merge_how_keyword(node) != "inner":
            continue
        if not _ast_contains_any_literal_string(node, payload_columns):
            continue
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", None)
        if not start or not end:
            continue
        spans.append({"start_line": int(start), "end_line": int(end)})
    if not spans:
        return []
    return [
        CodeHygieneIssue(
            code="payload_column_add_inner_join_drops_current_rows",
            severity="warning",
            message="A merge that only adds public payload columns uses an inner join and can drop current-result rows.",
            evidence=json.dumps({"payload_columns": sorted(payload_columns), "merge_spans": spans}, ensure_ascii=False),
            recommendation="When public wording says to add payload columns to the current result, use a left join from the current result unless the task explicitly asks to keep only matched rows.",
        )
    ]

def _detect_inner_merge_loses_left_rows_under_left_retention_language(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "merge" not in code or "inner" not in code:
        return []
    if re.search(r"\b(?:only\s+matched|matched\s+rows\s+only|intersection|inner\s+join|keep\s+only\s+matching)\b", task_lower):
        return []
    left_retention = re.search(
        r"\b(?:retain(?:ing)?|preserve|keep(?:ing)?)\s+all\s+(?:rows|records)\s+from\s+(?P<left>input\d+|left|current\s+result|result)",
        task_lower,
    )
    if not left_retention:
        return []
    left_name = left_retention.group("left").replace(" ", "_")
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    spans: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        if _merge_how_keyword(node) != "inner":
            continue
        merge_left = _merge_left_symbol(node)
        if left_name.startswith("input") and merge_left != left_name:
            continue
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", None)
        if not start or not end:
            continue
        spans.append({"start_line": int(start), "end_line": int(end), "left": merge_left or ""})
    if not spans:
        return []
    return [
        CodeHygieneIssue(
            code="inner_merge_loses_left_rows_under_left_retention_language",
            severity="warning",
            message="The public task asks to retain all rows from the left input, but the script uses an inner merge.",
            evidence=json.dumps({"merge_spans": spans, "left_retention": left_name}, ensure_ascii=False),
            recommendation="Use a left merge from the retained left input unless the public task explicitly asks for only matched rows.",
        )
    ]

def _merge_left_symbol(node: ast.Call) -> str | None:
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        and isinstance(node.func.value, ast.Name)
    ):
        if node.func.value.id != "pd":
            return node.func.value.id
        if node.args and isinstance(node.args[0], ast.Name):
            return node.args[0].id
    return None

def _detect_strict_mapping_transform_passthrough(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "mapping relationship" not in task_lower or "transform" not in task_lower:
        return []
    if re.search(r"\bunmapped\b[^.。;\n]{0,120}\b(?:keep|remain|preserve|original)", task_lower):
        return []
    passthrough_patterns = [
        r"def\s+map_or_keep\s*\(",
        r"\.where\(\s*~\s*[A-Za-z_]\w*\.isna\(\)\s*,\s*[A-Za-z_]\w*",
        r"\.where\(\s*[A-Za-z_]\w*\.notna\(\)\s*,\s*[A-Za-z_]\w*",
        r"\.map\([^)]*\)\.fillna\(",
    ]
    if not any(re.search(pattern, code, flags=re.IGNORECASE | re.DOTALL) for pattern in passthrough_patterns):
        return []
    return [
        CodeHygieneIssue(
            code="strict_mapping_transform_should_not_passthrough",
            severity="warning",
            message="The task asks to transform values using a mapping relationship, but the script keeps unmapped source values.",
            evidence="Detected mapping passthrough such as map_or_keep, mapped.where(..., source), or map(...).fillna(source).",
            recommendation="For strict public mapping transforms, unmapped source values should become missing unless the task explicitly says to preserve unmapped/original values.",
        )
    ]

def _find_mapping_payload_join_source_key_replacements(code: str) -> list[dict[str, str]]:
    if ".merge(" not in code or "dict(zip(" not in code or ".map(" not in code:
        return []

    mapping_pattern = re.compile(
        r"(?P<mapvar>[A-Za-z_]\w*)\s*=\s*dict\(\s*zip\(\s*"
        r"(?P<right>[A-Za-z_]\w*)\s*\[\s*['\"](?P<source>[^'\"]+)['\"]\s*\]\s*,\s*"
        r"(?P=right)\s*\[\s*['\"](?P<target>[^'\"]+)['\"]\s*\]\s*\)\s*\)",
        flags=re.DOTALL,
    )
    mappings: dict[str, dict[str, str]] = {}
    for match in mapping_pattern.finditer(code):
        if match.group("source") == match.group("target"):
            continue
        mappings[match.group("mapvar")] = {
            "right": match.group("right"),
            "source": match.group("source"),
            "target": match.group("target"),
        }
    if not mappings:
        return []

    transformed: list[dict[str, str]] = []
    assignment_pattern = re.compile(
        r"(?P<left_df>[A-Za-z_]\w*)\s*\[\s*['\"](?P<left_col>[^'\"]+)['\"]\s*\]\s*=\s*"
        r"(?P=left_df)\s*\[\s*['\"](?P=left_col)['\"]\s*\]\s*\.map\(\s*(?P<mapvar>[A-Za-z_]\w*)\s*\)",
        flags=re.DOTALL,
    )
    for match in assignment_pattern.finditer(code):
        mapping = mappings.get(match.group("mapvar"))
        if not mapping:
            continue
        transformed.append(
            {
                **mapping,
                "left_df": match.group("left_df"),
                "left_col": match.group("left_col"),
                "mapvar": match.group("mapvar"),
            }
        )
    if not transformed:
        return []

    replacements: list[dict[str, str]] = []
    for item in transformed:
        right = re.escape(item["right"])
        source = re.escape(item["source"])
        left_col = re.escape(item["left_col"])
        merge_pattern = re.compile(
            rf"{right}\s*\[\[\s*(?P<cols>[^\]]*['\"]{source}['\"][^\]]*)\]\]\s*,\s*"
            rf"left_on\s*=\s*['\"]{left_col}['\"]\s*,\s*right_on\s*=\s*['\"]{source}['\"]",
            flags=re.DOTALL,
        )
        for merge in merge_pattern.finditer(code):
            replacements.append(
                {
                    "right": item["right"],
                    "source": item["source"],
                    "target": item["target"],
                    "left_col": item["left_col"],
                    "mapvar": item["mapvar"],
                    "projection": merge.group("cols"),
                }
            )
    return replacements

def _detect_mapping_payload_join_uses_source_key_after_transform(code: str) -> list[CodeHygieneIssue]:
    replacements = _find_mapping_payload_join_source_key_replacements(code)
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="mapping_payload_join_uses_source_key_after_transform",
            severity="warning",
            message=(
                "The script transforms a left column with a mapping table and later joins payload columns from the same "
                "mapping table using the original source key instead of the transformed target key."
            ),
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation=(
                "When the current left column already contains the mapped target values, join later payload columns on "
                "the mapping table target column."
            ),
        )
    ]

def _detect_column_position_swap_reorders_columns_only(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(
        phrase in task_lower
        for phrase in (
            "column swapping rules",
            "swap specified column positions",
            "swap specified columns",
            "swap column positions",
        )
    ):
        return []
    if not re.search(
        r"cols\s*\[[^\]]+\]\s*,\s*cols\s*\[[^\]]+\]\s*=\s*cols\s*\[[^\]]+\]\s*,\s*cols\s*\[[^\]]+\][\s\S]{0,800}?(?:return\s+df\s*(?:\[\s*cols\s*\]|\.loc\s*\[\s*:\s*,\s*cols\s*\])|(?P<frame>[A-Za-z_]\w*)\s*=\s*(?P=frame)\s*\[\s*cols\s*\])",
        code,
        flags=re.IGNORECASE,
    ):
        return []
    return [
        CodeHygieneIssue(
            code="column_position_swap_reorders_columns_only",
            severity="warning",
            message="A column-position swap helper only reorders columns, leaving later field-name references bound to the old data.",
            evidence="Detected a column-swap helper reordering df/out by cols after swapping names in cols.",
            recommendation="For public column-position swap rules, swap the column labels over the current data positions so later rules bind names to the swapped positions.",
        )
    ]

def _input_symbol_index(symbol: str) -> int:
    match = re.search(r"(\d+)$", symbol)
    return int(match.group(1)) if match else 10**9

def _parse_merge_on_columns(expr: str) -> list[str]:
    try:
        value = ast.literal_eval(expr)
    except Exception:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []

def _detect_merge_suffix_reference_on_unsuffixed_columns(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if "suffixes" not in code or ".merge" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    base_columns = {name: set(values) for name, values in _input_columns_by_symbol(raw_paths).items()}
    raw_columns: dict[str, set[str]] = {}
    for path_like in raw_paths or []:
        path = Path(path_like)
        header = set(_read_csv_header(path))
        if not header:
            continue
        raw_columns[path.name] = set(header)
        raw_columns[path.stem] = set(header)
    replacements: dict[str, dict[str, Any]] = {}

    ghost_suffix_re = re.compile(
        r"\b(?P<frame>[A-Za-z_]\w*)\s*\[\s*['\"](?P<column>[A-Za-z_]\w*_(?:x|y|r\d+|input\d+))['\"]\s*\]"
    )

    def _register_ghost_suffix_references(columns: dict[str, set[str]]) -> None:
        for match in ghost_suffix_re.finditer(code):
            frame = match.group("frame")
            column = match.group("column")
            available = columns.get(frame, set())
            if not available or column in available:
                continue
            base = re.sub(r"_(?:x|y|r\d+|input\d+)$", "", column)
            if base and base in available:
                replacements.setdefault(
                    column,
                    {
                        "before": column,
                        "after": base,
                        "side": "known_frame_base_column",
                        "merge_targets": [frame],
                    },
                )

    def _process(statements: list[ast.stmt], inherited_columns: dict[str, set[str]]) -> dict[str, set[str]]:
        columns = {name: set(values) for name, values in inherited_columns.items()}
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _process(list(statement.body), columns)
                continue
            if isinstance(statement, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
                nested: list[ast.stmt] = []
                for attr in ("body", "orelse", "finalbody"):
                    nested.extend(getattr(statement, attr, []) or [])
                for handler in getattr(statement, "handlers", []) or []:
                    nested.extend(getattr(handler, "body", []) or [])
                if nested:
                    _process(nested, columns)
                continue
            if not isinstance(statement, ast.Assign):
                continue
            target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
            input_name = _read_csv_input_name(statement.value)
            if input_name and target_names:
                header = raw_columns.get(Path(input_name).name) or raw_columns.get(Path(input_name).stem)
                if header:
                    for target_name in target_names:
                        columns[target_name] = set(header)
                continue
            merge = _merge_call_parts(statement.value)
            if merge and target_names:
                left_cols = columns.get(merge["left"], set())
                right_cols = set(merge.get("right_columns") or columns.get(merge["right"], set()))
                suffixes: tuple[str, str] = merge["suffixes"]
                keys = set(merge["keys"])
                if left_cols and right_cols:
                    for column in sorted(left_cols - right_cols - keys):
                        before = f"{column}{suffixes[0]}"
                        if suffixes[0] and re.search(rf"['\"]{re.escape(before)}['\"]", code):
                            replacements.setdefault(
                                before,
                                {
                                    "before": before,
                                    "after": column,
                                    "side": "left",
                                    "merge_targets": list(target_names),
                                },
                            )
                    for column in sorted(right_cols - left_cols - keys):
                        before = f"{column}{suffixes[1]}"
                        if suffixes[1] and re.search(rf"['\"]{re.escape(before)}['\"]", code):
                            replacements.setdefault(
                                before,
                                {
                                    "before": before,
                                    "after": column,
                                    "side": "right",
                                    "merge_targets": list(target_names),
                                },
                            )
                    merged = _merge_output_columns(left_cols, right_cols, keys=keys, suffixes=suffixes)
                    for target_name in target_names:
                        columns[target_name] = set(merged)
                continue
            source = _copy_source_name(statement.value)
            if source and source in columns and target_names:
                for target_name in target_names:
                    columns[target_name] = set(columns[source])
            for target in statement.targets:
                subscript = _subscript_string_key(target)
                if subscript:
                    frame, key = subscript
                    columns.setdefault(frame, set()).add(key)
        _register_ghost_suffix_references(columns)
        return columns

    final_columns = _process(list(tree.body), base_columns)
    _register_ghost_suffix_references(final_columns)
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="merge_suffix_reference_on_unsuffixed_column",
            severity="warning",
            message="The script references suffixed pandas merge columns for fields that exist on only one side; pandas keeps those columns unsuffixed.",
            evidence=json.dumps({"replacements": list(replacements.values())}, ensure_ascii=False),
            recommendation="Use the base column name for merge payload fields that occur on only one side; suffixes are applied only to overlapping non-key columns.",
        )
    ]
