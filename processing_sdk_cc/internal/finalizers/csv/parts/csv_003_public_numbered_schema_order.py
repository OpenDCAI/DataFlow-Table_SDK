def _public_numbered_schema_order(
    current_columns: list[str],
    task_objective: str,
    raw_paths: list[Path],
) -> list[str] | None:
    raw_inputs = _read_numbered_raw_inputs(raw_paths)
    input1 = raw_inputs.get("input1")
    if input1 is None:
        return None
    schema = [str(column) for column in input1.columns]
    for rule in _numbered_rule_segments(task_objective):
        input_mentions = [int(number) for number in re.findall(r"\binput(\d+)\b", rule, flags=re.IGNORECASE)]
        if "merge" in rule.lower() and input_mentions:
            candidate_numbers = [number for number in input_mentions if number != 1] or input_mentions
            number = str(candidate_numbers[-1])
            frame = raw_inputs.get(f"input{number}")
            if frame is not None:
                for column in [str(column) for column in frame.columns]:
                    if column not in schema:
                        schema.append(column)
        for split in _public_split_specs(rule):
            source = split["source"]
            if source in schema:
                schema.remove(source)
            for column in [split["left"], split["right"]]:
                if column not in schema:
                    schema.append(column)
        for left, right in _public_named_column_swaps(rule):
            if left in schema and right in schema:
                li, ri = schema.index(left), schema.index(right)
                schema[li], schema[ri] = schema[ri], schema[li]
    if set(schema) != set(current_columns):
        return None
    return [column for column in schema if column in current_columns]

def _numbered_rule_segments(task_objective: str) -> list[str]:
    matches = list(re.finditer(r"(?:^|\n|\s)\s*(?:Rule\s*)?\d+\s*[:.]\s*", task_objective or "", flags=re.IGNORECASE))
    if not matches:
        return []
    segments: list[str] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(task_objective)
        segments.append(task_objective[start:end].strip())
    return segments

def _public_split_specs(task_objective: str) -> list[dict[str, str]]:
    specs: list[dict[str, str]] = []
    pattern = re.compile(
        r"split\s+(?:the\s+)?(?P<source>[A-Za-z_][\w.]*)\s+column[^.]{0,180}?"
        r"(?:by|using)\s+(?P<delimiter>comma|space|['\"][^'\"]+['\"])[^.]{0,180}?"
        r"into\s+(?P<left>[A-Za-z_][\w.]*)\s+and\s+(?P<right>[A-Za-z_][\w.]*)\s+columns?",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective or ""):
        delimiter = match.group("delimiter").strip().strip("'\"").lower()
        specs.append(
            {
                "source": _clean_extracted_column_name(match.group("source")),
                "delimiter": "," if delimiter == "comma" else delimiter,
                "left": _clean_extracted_column_name(match.group("left")),
                "right": _clean_extracted_column_name(match.group("right")),
            }
        )
    return specs

def _public_named_column_swaps(task_objective: str) -> list[tuple[str, str]]:
    swaps: list[tuple[str, str]] = []
    pattern = re.compile(
        r"swap\s+(?:the\s+)?positions?\s+of\s+(?:the\s+)?(?P<left>[A-Za-z_][\w.]*)\s+column\s+and\s+"
        r"(?:the\s+)?(?P<right>[A-Za-z_][\w.]*)\s+column",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective or ""):
        swaps.append((_clean_extracted_column_name(match.group("left")), _clean_extracted_column_name(match.group("right"))))
    return swaps

def _public_replace_mapping_specs(task_objective: str) -> list[dict[str, str]]:
    specs: list[dict[str, str]] = []
    patterns = [
        re.compile(
            r"(?:map|convert)\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column\s+values"
            r"(?P<middle>[^.]{0,260}?)\bmatching\s+(?:via|by)\s+(?P<key>[A-Za-z_][\w.]*)",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"replace\s+(?:the\s+)?values\s+in\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column"
            r"(?P<middle>[^.]{0,220}?)\bmatching\s+by\s+(?P<key>[A-Za-z_][\w.]*)",
            flags=re.IGNORECASE,
        ),
        re.compile(
            r"replace\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+column\s+values"
            r"(?P<middle>[^.]{0,220}?)\bmatching\s+by\s+(?P<key>[A-Za-z_][\w.]*)",
            flags=re.IGNORECASE,
        ),
    ]
    for pattern in patterns:
        for match in pattern.finditer(task_objective):
            middle = match.group("middle") or ""
            if not re.search(r"corresponding|mapping|standard|code", middle, flags=re.IGNORECASE):
                continue
            specs.append(
                {
                    "output_column": _clean_extracted_column_name(match.group("column")),
                    "key_hint": _clean_extracted_column_name(match.group("key")),
                    "target_hint": _replace_target_hint(middle),
                }
            )
    return specs

def _replace_target_hint(text: str) -> str:
    lowered = text.lower()
    for hint in ("full_name", "full name", "standard", "type", "code", "name"):
        if hint in lowered:
            return hint.replace(" ", "_")
    return ""

def _mapped_target_values(
    *,
    raw_paths: list[Path],
    key_hint: str,
    output_column: str,
    target_hint: str,
) -> set[Any]:
    key_norms = {
        _normalize_column_token(output_column),
        _normalize_column_token(key_hint),
        _normalize_column_token(key_hint.replace("_code", "")),
    }
    key_norms.discard("")
    target_hint_norm = _normalize_column_token(target_hint)
    for path in sorted(raw_paths, key=lambda item: item.name):
        if path.suffix.lower() != ".csv" or not path.is_file():
            continue
        try:
            frame = pd.read_csv(path)
        except Exception:
            continue
        columns = [str(column) for column in frame.columns]
        if len(columns) < 2 or len(frame) > 1000:
            continue
        normalized = {_normalize_column_token(column): column for column in columns}
        if not any(norm in normalized for norm in key_norms):
            continue
        target_column = ""
        if target_hint_norm:
            for norm, column in normalized.items():
                if norm != _normalize_column_token(output_column) and target_hint_norm in norm:
                    target_column = column
                    break
        if not target_column:
            candidates = [
                column
                for column in columns
                if _normalize_column_token(column) not in key_norms
                and re.search(r"(full|standard|name|code|type)", str(column), re.IGNORECASE)
            ]
            if len(candidates) == 1:
                target_column = candidates[0]
        if not target_column:
            continue
        return set(frame[target_column].dropna().tolist())
    return set()

def _normalize_column_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())

def _mentions_average(task_lower: str, source: str) -> bool:
    source_l = source.lower().replace("_", "[ _]")
    return re.search(rf"\b(?:average|avg|mean)\s+(?:of\s+)?{source_l}\b", task_lower) is not None

def _mentions_sum(task_lower: str, source: str) -> bool:
    source_l = source.lower().replace("_", "[ _]")
    return re.search(rf"\b(?:sum|total)\s+(?:of\s+)?{source_l}\b", task_lower) is not None

def _boolean_pivot_renames(columns: Any, task_lower: str) -> dict[str, str]:
    pivot_column = _pivot_column_index(task_lower)
    if not pivot_column:
        return {}
    renames: dict[str, str] = {}
    prefix = pivot_column[:-5] if pivot_column.endswith("_type") else pivot_column
    for column in [str(item) for item in columns]:
        value = column.strip()
        if value in {"True", "False", "true", "false"}:
            renames[column] = f"{prefix}_{value[:1].upper()}{value[1:].lower()}"
    return renames

def _pivot_column_index(task_lower: str) -> str:
    patterns = [
        r"pivot\s+using\s+[^.]*?\band\s+(?P<column>[A-Za-z_][\w.]*)\s+as\s+column\s+index",
        r"pivot\s+with\s+[^.]*?\band\s+(?P<column>[A-Za-z_][\w.]*)\s+as\s+column",
        r"(?P<column>[A-Za-z_][\w.]*)\s+as\s+column\s+(?:index|labels?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, task_lower)
        if match:
            return match.group("column")
    return ""

def _pivot_index_first_order(columns: list[str], task_lower: str) -> list[str] | None:
    index_column = _pivot_row_index(task_lower)
    if not index_column:
        return None
    actual = next((column for column in columns if column.lower() == index_column.lower()), "")
    if not actual or columns.index(actual) == 0:
        return None
    if len(columns) > 3 and "overall" not in task_lower:
        return None
    return [actual] + [column for column in columns if column != actual]

def _pivot_row_index(task_lower: str) -> str:
    patterns = [
        r"pivot\s+using\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+row\s+index",
        r"pivot\s+with\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+(?:row\s+)?index",
        r"with\s+(?P<index>[A-Za-z_][\w.]*)\s+as\s+(?:row\s+)?index",
        r"(?P<index>[A-Za-z_][\w.]*)\s+as\s+row\s+index",
    ]
    for pattern in patterns:
        match = re.search(pattern, task_lower)
        if match:
            return match.group("index")
    return ""
