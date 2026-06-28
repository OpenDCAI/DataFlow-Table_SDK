def _detect_merge_overlap_base_reference_after_suffixing(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if ".merge" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    base_columns = {name: set(values) for name, values in _input_columns_by_symbol(raw_paths).items()}
    replacements: dict[str, dict[str, Any]] = {}

    def _register_if_needed(target_name: str, column: str, suffixes: tuple[str, str]) -> None:
        left_name = f"{column}{suffixes[0]}"
        right_name = f"{column}{suffixes[1]}"
        base_pattern = rf"\b{re.escape(target_name)}\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]"
        left_pattern = rf"\b{re.escape(target_name)}\s*\[\s*['\"]{re.escape(left_name)}['\"]\s*\]"
        right_pattern = rf"\b{re.escape(target_name)}\s*\[\s*['\"]{re.escape(right_name)}['\"]\s*\]"
        if not re.search(base_pattern, code):
            return
        has_left = bool(suffixes[0] and re.search(left_pattern, code))
        has_right = bool(suffixes[1] and re.search(right_pattern, code))
        if has_right and suffixes[0]:
            after = left_name
            side = "left"
        elif has_left and suffixes[1]:
            after = right_name
            side = "right"
        else:
            return
        replacements.setdefault(
            f"{target_name}:{column}:{after}",
            {
                "frame": target_name,
                "before": column,
                "after": after,
                "side": side,
            },
        )

    def _process(statements: list[ast.stmt], inherited_columns: dict[str, set[str]]) -> None:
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
            merge = _merge_call_parts(statement.value)
            if merge and target_names:
                left_cols = columns.get(merge["left"], set())
                right_cols = set(merge.get("right_columns") or columns.get(merge["right"], set()))
                suffixes: tuple[str, str] = merge["suffixes"]
                keys = set(merge["keys"])
                if left_cols and right_cols:
                    overlap = (left_cols & right_cols) - keys
                    for target_name in target_names:
                        for column in sorted(overlap):
                            _register_if_needed(target_name, column, suffixes)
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

    _process(list(tree.body), base_columns)
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="merge_overlap_base_reference_after_suffixing",
            severity="warning",
            message="The script merges tables with overlapping non-key columns, then references the merged result by the unsuffixed base name while also referencing a suffixed peer column.",
            evidence=json.dumps({"replacements": list(replacements.values())}, ensure_ascii=False),
            recommendation="After pandas merge suffixing, compare or select the explicit left/right suffixed columns; the base column no longer exists for overlapping non-key fields.",
        )
    ]

def _detect_merge_overlap_payload_used_as_unsuffixed_later_key(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if ".merge" not in code:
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
    lines = code.splitlines()

    def _tail_after(line_number: int) -> str:
        return "\n".join(lines[line_number:])

    def _has_later_unsuffixed_reference(frame: str, column: str, line_number: int) -> bool:
        tail = _tail_after(line_number)
        frame_pattern = re.escape(frame)
        column_pattern = re.escape(column)
        subscript = rf"\b{frame_pattern}\s*\[\s*['\"]{column_pattern}['\"]\s*\]"
        method_left_on = (
            rf"\b{frame_pattern}\s*\.merge\s*\([\s\S]*?left_on\s*=\s*['\"]{column_pattern}['\"]"
        )
        pd_left_on = (
            rf"\bpd\s*\.merge\s*\(\s*{frame_pattern}\s*,[\s\S]*?left_on\s*=\s*['\"]{column_pattern}['\"]"
        )
        return bool(
            re.search(subscript, tail)
            or re.search(method_left_on, tail)
            or re.search(pd_left_on, tail)
        )

    def _has_later_explicit_suffix_reference(
        frame: str,
        left_name: str,
        right_name: str,
        line_number: int,
    ) -> bool:
        tail = _tail_after(line_number)
        frame_pattern = re.escape(frame)
        return bool(
            re.search(rf"\b{frame_pattern}\s*\[\s*['\"]{re.escape(left_name)}['\"]\s*\]", tail)
            or re.search(rf"\b{frame_pattern}\s*\[\s*['\"]{re.escape(right_name)}['\"]\s*\]", tail)
        )

    def _process(statements: list[ast.stmt], inherited_columns: dict[str, set[str]]) -> None:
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
                end_line = int(getattr(statement, "end_lineno", 0) or getattr(statement, "lineno", 0) or 0)
                if left_cols and right_cols and end_line:
                    overlap = (left_cols & right_cols) - keys
                    for target_name in target_names:
                        for column in sorted(overlap):
                            left_name = f"{column}{suffixes[0]}"
                            right_name = f"{column}{suffixes[1]}"
                            if column in keys or not suffixes[0] or not suffixes[1]:
                                continue
                            if not _has_later_unsuffixed_reference(target_name, column, end_line):
                                continue
                            if _has_later_explicit_suffix_reference(target_name, left_name, right_name, end_line):
                                continue
                            replacements.setdefault(
                                f"{target_name}:{column}:{end_line}",
                                {
                                    "line": end_line,
                                    "frame": target_name,
                                    "column": column,
                                    "left_name": left_name,
                                    "right_name": right_name,
                                    "left": merge["left"],
                                    "right": merge["right"],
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

    _process(list(tree.body), base_columns)
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="merge_overlap_payload_used_as_unsuffixed_later_key",
            severity="warning",
            message="The script merges a right payload column whose name overlaps with the current left result, then later uses the disappeared unsuffixed base column as a key.",
            evidence=json.dumps({"replacements": list(replacements.values())}, ensure_ascii=False),
            recommendation="After pandas suffixes overlapping non-key columns, restore the intended base column explicitly before later key use.",
        )
    ]

def _patch_merge_overlap_payload_used_as_unsuffixed_later_key(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    replacements = payload.get("replacements")
    if not isinstance(replacements, list):
        return code
    lines = code.splitlines(keepends=True)
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[int, str, str]] = set()
    for item in replacements:
        if not isinstance(item, dict):
            continue
        try:
            line_no = int(item.get("line"))
        except Exception:
            continue
        frame = str(item.get("frame") or "")
        column = str(item.get("column") or "")
        left_name = str(item.get("left_name") or "")
        right_name = str(item.get("right_name") or "")
        left = str(item.get("left") or "")
        right = str(item.get("right") or "")
        if not line_no or not frame or not column or not left_name or not right_name:
            continue
        key = (line_no, frame, column)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(
            {
                "line": line_no,
                "frame": frame,
                "column": column,
                "left_name": left_name,
                "right_name": right_name,
                "left": left,
                "right": right,
            }
        )
    if not normalized:
        return code

    patched = code
    for item in sorted(normalized, key=lambda value: int(value["line"]), reverse=True):
        frame = item["frame"]
        column = item["column"]
        left_name = item["left_name"]
        right_name = item["right_name"]
        left = item.get("left") or frame
        right = item.get("right") or ""
        if right:
            pattern = re.compile(
                rf"^(?P<indent>[ \t]*){re.escape(frame)}\s*=\s*{re.escape(left)}\.merge\(\s*"
                rf"{re.escape(right)}\b[^\n]*\)\s*$",
                flags=re.MULTILINE,
            )
        else:
            pattern = re.compile(
                rf"^(?P<indent>[ \t]*){re.escape(frame)}\s*=\s*{re.escape(frame)}\.merge\([^\n]*\)\s*$",
                flags=re.MULTILINE,
            )

        def _replace(match: re.Match[str]) -> str:
            line = match.group(0)
            following = patched[match.end() : match.end() + 500]
            if f"{frame}[{column!r}]" in following and right_name in following:
                return line
            indent = match.group("indent")
            block = (
                f"{indent}if {right_name!r} in {frame}.columns:\n"
                f"{indent}    {frame}[{column!r}] = "
                f"{frame}[{right_name!r}].combine_first({frame}[{left_name!r}]) "
                f"if {left_name!r} in {frame}.columns else {frame}[{right_name!r}]\n"
                f"{indent}elif {left_name!r} in {frame}.columns:\n"
                f"{indent}    {frame}[{column!r}] = {frame}[{left_name!r}]\n"
                f"{indent}{frame} = {frame}.drop(columns=[c for c in "
                f"[{left_name!r}, {right_name!r}] if c in {frame}.columns])"
            )
            return line + "\n" + block

        updated = pattern.sub(_replace, patched, count=1)
        if updated != patched:
            patched = updated
            continue

        line_no = int(item["line"])
        lines = patched.splitlines(keepends=True)
        if line_no < 1 or line_no > len(lines):
            continue
        base_line = lines[line_no - 1]
        indent = re.match(r"^[ \t]*", base_line).group(0) if re.match(r"^[ \t]*", base_line) else ""
        block_lines = [
            f"{indent}if {right_name!r} in {frame}.columns:\n",
            (
                f"{indent}    {frame}[{column!r}] = "
                f"{frame}[{right_name!r}].combine_first({frame}[{left_name!r}]) "
                f"if {left_name!r} in {frame}.columns else {frame}[{right_name!r}]\n"
            ),
            f"{indent}elif {left_name!r} in {frame}.columns:\n",
            f"{indent}    {frame}[{column!r}] = {frame}[{left_name!r}]\n",
            (
                f"{indent}{frame} = {frame}.drop(columns=[c for c in "
                f"[{left_name!r}, {right_name!r}] if c in {frame}.columns])\n"
            ),
        ]
        lines[line_no:line_no] = block_lines
        patched = "".join(lines)
    return patched

def _task_mentions_metric_column(task_objective: str, column: str) -> bool:
    task_lower = (task_objective or "").lower()
    if not task_lower:
        return False
    column_lower = column.lower()
    if column_lower in task_lower or column_lower.replace("_", " ") in task_lower:
        return True
    aliases = {
        "avg": ("avg", "average", "mean"),
        "mean": ("mean", "average", "avg"),
        "diff": ("diff", "difference"),
        "span": ("span", "range", "duration"),
        "appearances": ("appearance", "appearances"),
        "appearance": ("appearance", "appearances"),
        "total": ("total", "sum"),
        "sum": ("sum", "total"),
        "count": ("count", "record count", "number of"),
        "record": ("record", "records"),
    }
    words = [word for word in re.split(r"[_\W]+", column_lower) if word]
    significant = [word for word in words if word not in {"avg", "mean", "total", "sum", "record", "count"}]
    if not significant:
        significant = words
    for word in significant:
        forms = aliases.get(word, (word,))
        if not any(form in task_lower for form in forms):
            return False
    return True

def _task_requests_groupby_pivot(task_objective: str) -> bool:
    task_lower = (task_objective or "").lower()
    if not task_lower:
        return False
    has_groupby = bool(re.search(r"group\s*by|groupby|aggregate|aggregation|average|mean|sum|count|total", task_lower))
    has_pivot = bool(
        re.search(
            r"pivot|row\s+dimension|column\s+dimension|rows?\s+(?:to|into)\s+columns?|wide\s+format",
            task_lower,
        )
    )
    return has_groupby and has_pivot

def _empty_or_missing_pivot_index(node: ast.AST | None) -> bool:
    if node is None:
        return True
    if isinstance(node, ast.Constant) and node.value is None:
        return True
    if isinstance(node, (ast.List, ast.Tuple)) and not node.elts:
        return True
    return False

def _groupby_agg_assignment_info(statement: ast.Assign) -> dict[str, Any] | None:
    target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if not target_names:
        return None
    value = statement.value
    while (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr in {"reset_index", "sort_values", "sort_index"}
    ):
        value = value.func.value
    if not isinstance(value, ast.Call):
        return None
    if not isinstance(value.func, ast.Attribute) or value.func.attr != "agg":
        return None
    groupby_call = value.func.value
    if not isinstance(groupby_call, ast.Call):
        return None
    if not isinstance(groupby_call.func, ast.Attribute) or groupby_call.func.attr != "groupby":
        return None
    source = groupby_call.func.value.id if isinstance(groupby_call.func.value, ast.Name) else ""
    key_node = _keyword(groupby_call, "by")
    if key_node is None and groupby_call.args:
        key_node = groupby_call.args[0]
    keys = _literal_string_list(key_node)
    if not keys:
        return None
    outputs = [keyword.arg for keyword in value.keywords if keyword.arg]
    has_star_kwargs = any(keyword.arg is None for keyword in value.keywords)
    if len(outputs) < 2 and not (has_star_kwargs and "group_count" in outputs):
        return None
    return {
        "target": target_names[0],
        "source": source,
        "keys": keys,
        "outputs": outputs,
        "has_star_kwargs": has_star_kwargs,
        "line": int(getattr(statement, "lineno", 0) or 0),
        "end_line": int(getattr(statement, "end_lineno", 0) or getattr(statement, "lineno", 0) or 0),
    }

def _pivot_table_call_info(node: ast.AST) -> dict[str, Any] | None:
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Attribute) and node.func.attr in {
        "reset_index",
        "rename_axis",
        "sort_index",
    }:
        return _pivot_table_call_info(node.func.value)
    if not isinstance(node.func, ast.Attribute) or node.func.attr not in {"pivot_table", "pivot"}:
        return None
    source: str | None = None
    method = node.func.attr
    if isinstance(node.func.value, ast.Name) and node.func.value.id == "pd":
        if node.args and isinstance(node.args[0], ast.Name):
            source = node.args[0].id
    elif isinstance(node.func.value, ast.Name):
        source = node.func.value.id
    if not source:
        return None
    pivot_column = _literal_string(_keyword(node, "columns"))
    pivot_value = _literal_string(_keyword(node, "values"))
    if not pivot_column or not pivot_value:
        return None
    if not _empty_or_missing_pivot_index(_keyword(node, "index")):
        return None
    return {
        "source": source,
        "pivot_column": pivot_column,
        "pivot_value": pivot_value,
        "method": method,
    }

def _metric_name_tokens(value: str) -> set[str]:
    aliases = {
        "avg": "average",
        "mean": "average",
        "diff": "difference",
        "cnt": "count",
        "num": "number",
        "appearances": "appearance",
        "records": "record",
    }
    tokens = set()
    for token in re.split(r"[_\W]+", str(value).lower()):
        if not token:
            continue
        tokens.add(aliases.get(token, token))
    return tokens

def _public_metric_rows(raw_paths: list[str | Path] | None) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for path_like in raw_paths or []:
        path = Path(path_like)
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                fieldnames = {str(name).strip().lower() for name in (reader.fieldnames or [])}
                if "metric" not in fieldnames:
                    continue
                for row in reader:
                    metric = str(row.get("metric") or "").strip()
                    if not metric:
                        continue
                    rows.append(
                        {
                            "metric": metric,
                            "description": str(row.get("description") or "").strip(),
                        }
                    )
        except Exception:
            continue
    return rows

def _public_metric_rename_map(columns: list[str], raw_paths: list[str | Path] | None) -> dict[str, str]:
    metric_rows = _public_metric_rows(raw_paths)
    if not metric_rows:
        return {}
    renames: dict[str, str] = {}
    for column in columns:
        column_tokens = _metric_name_tokens(column)
        if not column_tokens:
            continue
        scored: list[tuple[int, str]] = []
        for row in metric_rows:
            metric = row["metric"]
            metric_tokens = _metric_name_tokens(metric) | _metric_name_tokens(row.get("description", ""))
            if not metric_tokens:
                continue
            overlap = column_tokens & metric_tokens
            if len(overlap) >= max(2, len(column_tokens) - 1):
                scored.append((len(overlap), metric))
        if not scored:
            continue
        scored.sort(key=lambda item: (-item[0], item[1]))
        if len(scored) > 1 and scored[0][0] == scored[1][0] and scored[0][1] != scored[1][1]:
            continue
        if scored[0][1] != column:
            renames[column] = scored[0][1]
    return renames

def _row_subscript_string(node: ast.AST, row_var: str) -> str | None:
    if not isinstance(node, ast.Subscript):
        return None
    if not isinstance(node.value, ast.Name) or node.value.id != row_var:
        return None
    return _literal_string(node.slice)

def _manual_pivot_row_assignment_info(statement: ast.Assign) -> dict[str, Any] | None:
    target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if not target_names or not isinstance(statement.value, ast.DictComp):
        return None
    comp = statement.value
    if len(comp.generators) != 1:
        return None
    generator = comp.generators[0]
    if not (
        isinstance(generator.iter, ast.Call)
        and isinstance(generator.iter.func, ast.Attribute)
        and generator.iter.func.attr == "iterrows"
        and isinstance(generator.iter.func.value, ast.Name)
    ):
        return None
    row_var: str | None = None
    if isinstance(generator.target, ast.Tuple):
        for element in generator.target.elts:
            if isinstance(element, ast.Name) and element.id != "_":
                row_var = element.id
    if not row_var:
        return None
    pivot_column = _row_subscript_string(comp.key, row_var)
    pivot_value = _row_subscript_string(comp.value, row_var)
    if not pivot_column or not pivot_value:
        return None
    return {
        "pivot_var": target_names[0],
        "source": generator.iter.func.value.id,
        "pivot_column": pivot_column,
        "pivot_value": pivot_value,
        "line": int(getattr(statement, "lineno", 0) or 0),
    }

def _dataframe_from_manual_pivot_var_info(
    statement: ast.Assign,
    manual_pivots: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if not target_names or not isinstance(statement.value, ast.Call):
        return None
    if not (
        isinstance(statement.value.func, ast.Attribute)
        and statement.value.func.attr == "DataFrame"
        and isinstance(statement.value.func.value, ast.Name)
        and statement.value.func.value.id == "pd"
    ):
        return None
    try:
        rendered = ast.unparse(statement.value)
    except Exception:
        rendered = ""
    for pivot_var, info in manual_pivots.items():
        if pivot_var in rendered:
            return {
                **info,
                "target": target_names[0],
                "line": int(info.get("line") or getattr(statement, "lineno", 0) or 0),
                "end_line": int(getattr(statement, "end_lineno", 0) or getattr(statement, "lineno", 0) or 0),
            }
    return None

def _detect_multi_metric_groupby_pivot_drops_non_pivot_metrics(
    code: str,
    task_objective: str = "",
    raw_paths: list[str | Path] | None = None,
) -> list[CodeHygieneIssue]:
    if "groupby" not in code or not _task_requests_groupby_pivot(task_objective):
        return []
    if (
        "pivot_table" not in code
        and ".pivot" not in code
        and ".set_index" not in code
        and ("DataFrame" not in code or "iterrows" not in code)
    ):
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    groupby_outputs: dict[str, dict[str, Any]] = {}
    manual_pivots: dict[str, dict[str, Any]] = {}
    replacements: list[dict[str, Any]] = []
    assignments = sorted(
        [statement for statement in ast.walk(tree) if isinstance(statement, ast.Assign)],
        key=lambda statement: int(getattr(statement, "lineno", 0) or 0),
    )
    for statement in assignments:
        groupby_info = _groupby_agg_assignment_info(statement)
        if groupby_info:
            groupby_outputs[groupby_info["target"]] = groupby_info
    metric_renames = _public_metric_rename_map(
        [
            output
            for info in groupby_outputs.values()
            for output in info.get("outputs", [])
        ],
        raw_paths,
    )
    for statement in assignments:
        manual_info = _manual_pivot_row_assignment_info(statement)
        if manual_info:
            manual_pivots[manual_info["pivot_var"]] = manual_info
            continue
        target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
        if not target_names:
            continue
        pivot_info = _pivot_table_call_info(statement.value)
        manual_dataframe_info = _dataframe_from_manual_pivot_var_info(statement, manual_pivots)
        if manual_dataframe_info:
            pivot_info = manual_dataframe_info
        if not pivot_info:
            continue
        source_info = groupby_outputs.get(pivot_info["source"])
        if not source_info:
            continue
        keys = list(source_info["keys"])
        outputs = list(source_info["outputs"])
        pivot_value = str(pivot_info["pivot_value"])
        pivot_column = str(pivot_info["pivot_column"])
        if pivot_column not in keys or pivot_value not in outputs:
            continue
        preserved_metrics = [
            column
            for column in outputs
            if column != pivot_value and _task_mentions_metric_column(task_objective, column)
        ]
        if not preserved_metrics:
            continue
        start_line = int(pivot_info.get("line") or getattr(statement, "lineno", 0) or 0)
        end_line = int(getattr(statement, "end_lineno", 0) or start_line)
        if not start_line or not end_line:
            continue
        replacements.append(
            {
                "line": start_line,
                "end_line": end_line,
                "target": str(pivot_info.get("target") or target_names[0]),
                "source": pivot_info["source"],
                "pivot_column": pivot_column,
                "pivot_value": pivot_value,
                "preserved_metrics": preserved_metrics,
                "metric_renames": {
                    key: value for key, value in metric_renames.items() if key in preserved_metrics
                },
            }
        )
    transpose_pattern = re.compile(
        r"(?m)^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*"
        r"(?P<source>[A-Za-z_]\w*)\.set_index\(\s*['\"](?P<pivot_column>[^'\"]+)['\"]\s*\)"
        r"\s*\[\s*\[\s*['\"](?P<pivot_value>[^'\"]+)['\"]\s*\]\s*\]\s*\.T\s*$"
    )
    for match in transpose_pattern.finditer(code):
        source = match.group("source")
        source_info = groupby_outputs.get(source)
        if not source_info:
            continue
        outputs = list(source_info["outputs"])
        pivot_value = match.group("pivot_value")
        pivot_column = match.group("pivot_column")
        if pivot_value not in outputs or pivot_column not in source_info["keys"]:
            continue
        preserved_metrics = [
            column
            for column in outputs
            if column != pivot_value and _task_mentions_metric_column(task_objective, column)
        ]
        if not preserved_metrics:
            continue
        line = code.count("\n", 0, match.start()) + 1
        replacements.append(
            {
                "line": line,
                "end_line": line,
                "target": match.group("target"),
                "source": source,
                "pivot_column": pivot_column,
                "pivot_value": pivot_value,
                "preserved_metrics": preserved_metrics,
                "metric_renames": {
                    key: value for key, value in metric_renames.items() if key in preserved_metrics
                },
            }
        )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="multi_metric_groupby_pivot_drops_non_pivot_metrics",
            severity="warning",
            message=(
                "The script builds a multi-metric grouped summary, then pivots one value metric with an empty index, "
                "which drops other requested aggregate metrics from the final output."
            ),
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation=(
                "Use the non-pivot aggregate metrics as pivot index/output columns, and sort only the dynamic pivot columns."
            ),
        )
    ]

def _patch_multi_metric_groupby_pivot_drops_non_pivot_metrics(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    replacements = payload.get("replacements")
    if not isinstance(replacements, list):
        return code
    lines = code.splitlines(keepends=True)
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for item in replacements:
        if not isinstance(item, dict):
            continue
        try:
            line_no = int(item.get("line"))
            end_line = int(item.get("end_line"))
        except Exception:
            continue
        target = str(item.get("target") or "")
        source = str(item.get("source") or "")
        pivot_column = str(item.get("pivot_column") or "")
        pivot_value = str(item.get("pivot_value") or "")
        preserved_metrics = [
            str(column)
            for column in item.get("preserved_metrics", [])
            if str(column)
        ]
        metric_renames = {
            str(key): str(value)
            for key, value in (item.get("metric_renames") or {}).items()
            if str(key) and str(value)
        }
        if not line_no or not end_line or not target or not source or not pivot_column or not pivot_value or not preserved_metrics:
            continue
        key = (line_no, target)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(
            {
                "line": line_no,
                "end_line": end_line,
                "target": target,
                "source": source,
                "pivot_column": pivot_column,
                "pivot_value": pivot_value,
                "preserved_metrics": preserved_metrics,
                "metric_renames": metric_renames,
            }
        )
    if not normalized:
        return code
    for item in sorted(normalized, key=lambda value: int(value["line"]), reverse=True):
        line_no = int(item["line"])
        end_line = int(item["end_line"])
        if line_no < 1 or end_line < line_no or end_line > len(lines):
            continue
        base_line = lines[line_no - 1]
        indent_match = re.match(r"^[ \t]*", base_line)
        indent = indent_match.group(0) if indent_match else ""
        target = item["target"]
        source = item["source"]
        pivot_column = item["pivot_column"]
        pivot_value = item["pivot_value"]
        preserved_metrics = item["preserved_metrics"]
        metric_renames = item.get("metric_renames", {})
        output_metrics = [metric_renames.get(column, column) for column in preserved_metrics]
        index_var = f"_{target}_pivot_index_cols"
        output_index_var = f"_{target}_pivot_output_index_cols"
        dynamic_var = f"_{target}_pivot_dynamic_cols"
        fill_arg = ", fill_value=0" if re.search(r"count|record", pivot_value, flags=re.IGNORECASE) else ""
        block = [
            f"{indent}{index_var} = [c for c in {preserved_metrics!r} if c in {source}.columns]\n",
            (
                f"{indent}{target} = {source}.pivot_table(index={index_var}, columns={pivot_column!r}, "
                f"values={pivot_value!r}, aggfunc='first'{fill_arg}).reset_index()\n"
            ),
            f"{indent}{target} = {target}.rename(columns={metric_renames!r})\n" if metric_renames else "",
            f"{indent}{target}.columns.name = None\n",
            f"{indent}{output_index_var} = [c for c in {output_metrics!r} if c in {target}.columns]\n",
            f"{indent}{dynamic_var} = sorted([c for c in {target}.columns if c not in {output_index_var}])\n",
            f"{indent}{target} = {target}[{output_index_var} + {dynamic_var}]\n",
        ]
        block = [line for line in block if line]
        lines[line_no - 1 : end_line] = block
    patched = "".join(lines)
    for item in normalized:
        target = re.escape(str(item["target"]))
        patched = re.sub(
            rf"(?m)^[ \t]*{target}[ \t]*=[ \t]*{target}\.reindex\([ \t]*sorted\([ \t]*{target}\.columns[ \t]*\)[ \t]*,[ \t]*axis[ \t]*=[ \t]*1[ \t]*\)(?:\.reset_index\([^)]*\))?[ \t]*\n?",
            "",
            patched,
        )
        patched = re.sub(
            rf"(?m)^[ \t]*{target}[ \t]*=[ \t]*{target}\.reindex\([ \t]*sorted\([^\n]*{target}\.columns[^\n]*\)[ \t]*,[ \t]*axis[ \t]*=[ \t]*1[ \t]*\)(?:\.reset_index\([^)]*\))?[ \t]*\n?",
            "",
            patched,
        )
        patched = re.sub(
            rf"(?m)^[ \t]*if[ \t]+list\({target}\.columns\)[ \t]*!=[ \t]*sorted\({target}\.columns\):\r?\n"
            rf"[ \t]+raise (?:ValueError|AssertionError)\([^\n]*(?:alphabetical|sorted)[^\n]*\)\r?\n?",
            "",
            patched,
            flags=re.IGNORECASE,
        )
        patched = re.sub(
            rf"(?m)^[ \t]*if[ \t]+{target}\.shape\[0\][ \t]*!=[ \t]*1:\r?\n"
            rf"[ \t]+raise (?:ValueError|AssertionError)\([^\n]*(?:one row|exactly one row|single row)[^\n]*\)\r?\n?",
            "",
            patched,
            flags=re.IGNORECASE,
        )
    return patched

def _detect_overstrict_entity_preserving_row_count_assertion(code: str) -> list[CodeHygieneIssue]:
    if "raise AssertionError" not in code and "raise ValueError" not in code:
        return []
    pattern = re.compile(
        r"raise (?:AssertionError|ValueError)\(f?(['\"])(?P<message>[^'\"]*(?:row count changed unexpectedly|expected matched entity-preserving join|row count mismatch)[^'\"]*)\1\)",
        flags=re.IGNORECASE,
    )
    messages = [match.group("message") for match in pattern.finditer(code)]
    if not messages:
        return []
    return [
        CodeHygieneIssue(
            code="overstrict_entity_preserving_row_count_assertion",
            severity="warning",
            message=(
                "Generated script contains a hard row-count assertion for an entity-preserving intermediate branch; "
                "this can block independent final outputs even when the public final artifact is valid."
            ),
            evidence=f"assertions={len(messages)}; sample={messages[0][:160]}",
            recommendation=(
                "Demote non-final entity-resolution row-count self-checks to diagnostic booleans. "
                "Use hard failures only for execution-critical errors or final public artifact invariants."
            ),
        )
    ]

def _detect_left_join_right_dedup_without_public_contract(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(phrase in task_lower for phrase in ("left join", "left-join", "left merge")):
        return []
    if any(
        phrase in task_lower
        for phrase in (
            "deduplicate",
            "de-duplicate",
            "drop duplicate",
            "drop duplicates",
            "unique right",
            "one row per",
            "first non-empty",
            "collapse duplicates",
        )
    ):
        return []
    if not re.search(r"how\s*=\s*['\"]left['\"]", code):
        return []
    has_right_filter = ".notna().any(axis=1)" in code or re.search(
        r"\.notna\(\)\.any\(axis\s*=\s*1\)",
        code,
    )
    has_right_dedup = ".drop_duplicates(" in code
    has_left_count_assert = re.search(
        r"assert\s+len\([^)]+\)\s*==\s*len\([^)]+\).*?(?:Left-table row count changed|left-table row count|preserve population)",
        code,
        flags=re.IGNORECASE,
    )
    if not (has_right_filter or has_right_dedup or has_left_count_assert):
        return []
    return [
        CodeHygieneIssue(
            code="left_join_right_dedup_without_public_contract",
            severity="warning",
            message=(
                "Generated script filters or deduplicates the right side of a public left join even though the task does not ask for unique right keys."
            ),
            evidence=(
                f"right_filter={bool(has_right_filter)}, right_dedup={bool(has_right_dedup)}, "
                f"left_count_assert={bool(has_left_count_assert)}"
            ),
            recommendation=(
                "Preserve right-side duplicate and blank payload rows for public left joins. "
                "Do not force left row-count preservation unless the task explicitly asks for one-to-one enrichment."
            ),
        )
    ]

def _detect_pandas_index_aligned_sort_self_check(code: str) -> list[CodeHygieneIssue]:
    pattern = re.compile(
        r"if len\((?P<frame>[A-Za-z_]\w*)\) > 1:\s+"
        r"if not (?P=frame)\[['\"][^'\"]+['\"]\]\.iloc\[:-1\]\.ge\("
        r"(?P=frame)\[['\"][^'\"]+['\"]\]\.iloc\[1:\]\)\.all\(\):\s+"
        r"raise AssertionError\(['\"][^'\"]*sorted[^'\"]*['\"]\)",
        flags=re.IGNORECASE,
    )
    if not pattern.search(code):
        return []
    if "sort_values" not in code:
        return []
    return [
        CodeHygieneIssue(
            code="pandas_index_aligned_sort_self_check",
            severity="warning",
            message=(
                "Generated script uses a pandas Series.ge sort self-check on iloc slices; Series comparison aligns by index labels and can fail after a correct sort."
            ),
            evidence="pattern: series.iloc[:-1].ge(series.iloc[1:]).all() after sort_values",
            recommendation=(
                "Do not block output on index-aligned sort self-checks. Use to_numpy/list comparisons if a hard check is required."
            ),
        )
    ]

def _detect_missing_sort_before_monotonic_assertion(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    lowered_task = (task_objective or "").lower()
    if "sort" not in lowered_task and "ascending" not in lowered_task:
        return []
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)assert\s+"
        r"(?P<frame>[A-Za-z_]\w*)\s*\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]"
        r"\.is_monotonic_increasing\b(?P<tail>[^\n]*)$",
        flags=re.MULTILINE,
    )
    issues: list[CodeHygieneIssue] = []
    for match in pattern.finditer(code):
        frame = match.group("frame")
        column = match.group("column")
        tail = match.group("tail").lower()
        if column.lower() not in lowered_task and column.lower() not in tail:
            continue
        if "sort" not in lowered_task and "sort" not in tail:
            continue
        if _task_requests_order_preservation(task_objective) and re.search(
            rf"sort_values\s*\([^)]*['\"]{re.escape(column)}['\"]",
            code,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            continue
        before = code[: match.start()]
        frame_sort_pattern = re.compile(
            rf"\b{re.escape(frame)}\s*=\s*{re.escape(frame)}\.sort_values\s*\([^)]*['\"]{re.escape(column)}['\"]",
            flags=re.IGNORECASE | re.DOTALL,
        )
        if frame_sort_pattern.search(before):
            continue
        issues.append(
            CodeHygieneIssue(
                code="missing_sort_before_monotonic_assertion",
                severity="warning",
                message=(
                    "Generated script asserts final ascending order on a column but does not sort that frame before the assertion."
                ),
                evidence=f"frame={frame}; column={column}; direction=ascending",
                recommendation=(
                    "Insert an explicit sort_values on the asserted column immediately before the monotonic assertion."
                ),
            )
        )
    return issues

def _patch_missing_sort_before_monotonic_assertion(code: str) -> str:
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)assert\s+"
        r"(?P<frame>[A-Za-z_]\w*)\s*\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]"
        r"\.is_monotonic_increasing\b(?P<tail>[^\n]*)$",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        frame = match.group("frame")
        column = match.group("column")
        prefix = code[: match.start()]
        previous_lines = [line for line in prefix.splitlines() if line.strip()]
        if previous_lines and "sort_values" in previous_lines[-1] and frame in previous_lines[-1]:
            return match.group(0)
        sort_line = f"{indent}{frame} = {frame}.sort_values(by={column!r}, ascending=True).reset_index(drop=True)"
        return f"{sort_line}\n{match.group(0)}"

    return pattern.sub(_replace, code)

def _detect_missing_isin_filter_parenthesis(code: str) -> list[CodeHygieneIssue]:
    try:
        ast.parse(code)
    except SyntaxError:
        pass
    else:
        return []
    pattern = re.compile(r"\.isin\(\s*\[[^\]]+\]\s*\)\]\.copy\(\)")
    matches = pattern.findall(code)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="missing_isin_filter_parenthesis",
            severity="warning",
            message=(
                "Generated script has a pandas boolean-filter expression ending with .isin([...])].copy(); "
                "the condition parenthesis is missing before the closing DataFrame bracket."
            ),
            evidence=f"matches={len(matches)}; sample={matches[0][:120]}",
            recommendation="Rewrite .isin([...])].copy() as .isin([...]))].copy() in boolean mask filters.",
        )
    ]

def _patch_missing_isin_filter_parenthesis(code: str) -> str:
    return re.sub(
        r"(\.isin\(\s*\[[^\]]+\]\s*\))\]\.copy\(\)",
        r"\1)].copy()",
        code,
    )

def _detect_pandas_chained_fillna_inplace(code: str) -> list[CodeHygieneIssue]:
    matches = _PANDAS_CHAINED_FILLNA_INPLACE_RE.findall(code)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="pandas_chained_fillna_inplace",
            severity="warning",
            message=(
                "Generated script uses df['col'].fillna(..., inplace=True); this chained inplace "
                "pattern can fail under pandas Copy-on-Write and leave final output nulls."
            ),
            evidence=f"matches={len(matches)}",
            recommendation="Assign the filled Series back: df['col'] = df['col'].fillna(value).",
        )
    ]

_PANDAS_CHAINED_FILLNA_INPLACE_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<frame>[A-Za-z_]\w*)\[(?P<quote>['\"])(?P<column>[^'\"]+)(?P=quote)\]"
    r"\.fillna\((?P<args>[^#\n]*?),\s*inplace\s*=\s*True\s*\)\s*$",
    flags=re.MULTILINE,
)

def _patch_pandas_chained_fillna_inplace(code: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        frame = match.group("frame")
        quote = match.group("quote")
        column = match.group("column")
        args = match.group("args").rstrip().rstrip(",")
        return f"{indent}{frame}[{quote}{column}{quote}] = {frame}[{quote}{column}{quote}].fillna({args})"

    return _PANDAS_CHAINED_FILLNA_INPLACE_RE.sub(_replace, code)

def _patch_missing_stable_sort_for_preserved_prior_sort(code: str) -> str:
    pattern = re.compile(r"sort_values\((?P<args>[^)]*?)\)", flags=re.DOTALL)
    seen = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal seen
        seen += 1
        args = match.group("args")
        if seen == 1 or re.search(r"\bkind\s*=", args):
            return match.group(0)
        trimmed = args.rstrip()
        suffix = "" if trimmed and trimmed.endswith(",") else ","
        return f"sort_values({trimmed}{suffix} kind='mergesort')"

    return pattern.sub(_replace, code)

def _patch_leading_stable_sort_before_preserved_prior_sort(code: str) -> str:
    pattern = re.compile(r"sort_values\((?P<args>[^)]*?)\)", flags=re.DOTALL)
    patched_first = False

    def _strip_stable_kind(args: str) -> str:
        updated = re.sub(
            r",\s*kind\s*=\s*['\"](?:mergesort|stable)['\"]",
            "",
            args,
            count=1,
            flags=re.IGNORECASE,
        )
        if updated == args:
            updated = re.sub(
                r"kind\s*=\s*['\"](?:mergesort|stable)['\"]\s*,\s*",
                "",
                args,
                count=1,
                flags=re.IGNORECASE,
            )
        if updated == args:
            updated = re.sub(
                r"\s*kind\s*=\s*['\"](?:mergesort|stable)['\"]\s*",
                "",
                args,
                count=1,
                flags=re.IGNORECASE,
            )
        updated = re.sub(r",\s*,", ",", updated)
        updated = re.sub(r"^\s*,\s*", "", updated)
        updated = re.sub(r",\s*$", "", updated.rstrip())
        return updated

    def _replace(match: re.Match[str]) -> str:
        nonlocal patched_first
        if patched_first:
            return match.group(0)
        patched_first = True
        args = match.group("args")
        if not re.search(r"\bkind\s*=\s*['\"](?:mergesort|stable)['\"]", args, flags=re.IGNORECASE):
            return match.group(0)
        return f"sort_values({_strip_stable_kind(args)})"

    return pattern.sub(_replace, code)

def _patch_strict_mapping_transform_passthrough(code: str) -> str:
    helper_pattern = re.compile(
        r"def\s+map_or_keep\s*\(\s*series\s*,\s*mapping\s*\)\s*:\s*\n"
        r"(?P<indent>[ \t]+)mapped\s*=\s*series\.map\(\s*mapping\s*\)\s*\n"
        r"(?P=indent)return\s+mapped\.where\(\s*~\s*mapped\.isna\(\)\s*,\s*series\s*\)",
        flags=re.MULTILINE,
    )
    patched = helper_pattern.sub(
        lambda match: f"def map_or_keep(series, mapping):\n{match.group('indent')}return series.map(mapping)",
        code,
    )
    patched = re.sub(
        r"(?P<mapped>[A-Za-z_]\w*)\.where\(\s*(?:~\s*(?P=mapped)\.isna\(\)|(?P=mapped)\.notna\(\))\s*,\s*(?P<series>[A-Za-z_]\w*(?:\[[^\n\]]+\])?)\s*\)",
        lambda match: match.group("mapped"),
        patched,
    )
    return patched

def _patch_mapping_payload_join_uses_source_key(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    replacements = payload.get("replacements")
    if not isinstance(replacements, list):
        return code

    patched = code
    for item in replacements:
        if not isinstance(item, dict):
            continue
        right = str(item.get("right") or "")
        source = str(item.get("source") or "")
        target = str(item.get("target") or "")
        if not right or not source or not target or source == target:
            continue

        projection_pattern = re.compile(
            rf"(?P<prefix>{re.escape(right)}\s*\[\[\s*)(?P<quote>['\"]){re.escape(source)}(?P=quote)(?P<rest>\s*,)",
            flags=re.DOTALL,
        )
        patched = projection_pattern.sub(
            lambda match, target=target: f"{match.group('prefix')}{match.group('quote')}{target}{match.group('quote')}{match.group('rest')}",
            patched,
            count=1,
        )
        patched = re.sub(
            rf"(?P<prefix>right_on\s*=\s*)(?P<quote>['\"]){re.escape(source)}(?P=quote)",
            lambda match, target=target: f"{match.group('prefix')}{match.group('quote')}{target}{match.group('quote')}",
            patched,
            count=1,
        )
        patched = re.sub(
            rf"(?P<prefix>\.drop\(\s*columns\s*=\s*\[\s*)(?P<quote>['\"]){re.escape(source)}(?P=quote)",
            lambda match, target=target: f"{match.group('prefix')}{match.group('quote')}{target}{match.group('quote')}",
            patched,
            count=1,
        )
    return patched
