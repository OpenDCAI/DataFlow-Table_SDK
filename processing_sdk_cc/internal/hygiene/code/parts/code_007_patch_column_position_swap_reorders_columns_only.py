def _patch_column_position_swap_reorders_columns_only(code: str) -> str:
    contextual_assignment_pattern = re.compile(
        r"(?P<prefix>cols\s*\[[^\]]+\]\s*,\s*cols\s*\[[^\]]+\]\s*=\s*cols\s*\[[^\]]+\]\s*,\s*cols\s*\[[^\]]+\][\s\S]{0,800}?)(?P<indent>[ \t]+)(?P<frame>[A-Za-z_]\w*)\s*=\s*(?P=frame)\s*\[\s*cols\s*\]",
        flags=re.IGNORECASE,
    )
    updated = contextual_assignment_pattern.sub(
        lambda match: f"{match.group('prefix')}{match.group('indent')}{match.group('frame')}.columns = cols",
        code,
        count=1,
    )
    if updated != code:
        return updated

    pattern = re.compile(
        r"(?P<indent>[ \t]+)return\s+df\s*(?:\[\s*cols\s*\]|\.loc\s*\[\s*:\s*,\s*cols\s*\])",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        return f"{indent}out = df.copy()\n{indent}out.columns = cols\n{indent}return out"

    return pattern.sub(_replace, code, count=1)


def _public_ordinal_column_swap_pairs(task_objective: str) -> list[tuple[int, int]]:
    pairs: list[tuple[int, int]] = []
    patterns = (
        r"swap\s+(?:the\s+)?positions?\s+of\s+(?:the\s+)?column\s+(?P<left>\d+)\s+and\s+"
        r"(?:the\s+)?column\s+(?P<right>\d+)",
        r"swap\s+(?:the\s+)?(?P<left>\d+)(?:st|nd|rd|th)\s+and\s+"
        r"(?P<right>\d+)(?:st|nd|rd|th)\s+columns?",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, task_objective or "", flags=re.IGNORECASE):
            pair = (int(match.group("left")), int(match.group("right")))
            if pair[0] > 0 and pair[1] > 0 and pair not in pairs:
                pairs.append(pair)
    return pairs


def _detect_zero_based_public_ordinal_column_swap(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    wrong_pairs: list[tuple[int, int]] = []
    for left, right in _public_ordinal_column_swap_pairs(task_objective):
        pattern = re.compile(
            rf"(?P<var>[A-Za-z_]\w*)\s*\[\s*{left}\s*\]\s*,\s*(?P=var)\s*\[\s*{right}\s*\]\s*=\s*"
            rf"(?P=var)\s*\[\s*{right}\s*\]\s*,\s*(?P=var)\s*\[\s*{left}\s*\]"
        )
        if pattern.search(code):
            wrong_pairs.append((left, right))
    if not wrong_pairs:
        return []
    return [
        CodeHygieneIssue(
            code="public_ordinal_column_swap_used_as_zero_based",
            severity="warning",
            message="Human-facing column positions are 1-based, but the script used those numbers directly as zero-based Python indexes.",
            evidence=json.dumps({"one_based_pairs": wrong_pairs}),
            recommendation="Subtract one from each public ordinal before indexing the Python column list.",
        )
    ]


def _patch_zero_based_public_ordinal_column_swap(code: str, evidence: str) -> str:
    try:
        pairs = json.loads(evidence).get("one_based_pairs") or []
    except Exception:
        return code
    updated = code
    for raw_left, raw_right in pairs:
        left, right = int(raw_left), int(raw_right)
        pattern = re.compile(
            rf"(?P<var>[A-Za-z_]\w*)\s*\[\s*{left}\s*\]\s*,\s*(?P=var)\s*\[\s*{right}\s*\]\s*=\s*"
            rf"(?P=var)\s*\[\s*{right}\s*\]\s*,\s*(?P=var)\s*\[\s*{left}\s*\]"
        )
        updated = pattern.sub(
            lambda match: (
                f"{match.group('var')}[{left - 1}], {match.group('var')}[{right - 1}] = "
                f"{match.group('var')}[{right - 1}], {match.group('var')}[{left - 1}]"
            ),
            updated,
        )
    return updated


def _detect_categorical_groupby_includes_unobserved_combinations(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if any(
        phrase in task_lower
        for phrase in ("all combinations", "zero-count groups", "zero count groups", "including empty groups")
    ):
        return []
    categorical_columns = {
        match.group("col")
        for match in re.finditer(
            r"\[['\"](?P<col>[A-Za-z_]\w*)['\"]\]\s*=\s*pd\.(?:cut|qcut)\s*\(",
            code,
        )
    }
    if not categorical_columns:
        return []
    affected: set[str] = set()
    for match in re.finditer(r"\.groupby\s*\((?P<body>[^)]*)\)", code, flags=re.DOTALL):
        body = match.group("body")
        if re.search(r"\bobserved\s*=", body):
            continue
        for column in categorical_columns:
            if re.search(rf"['\"]{re.escape(column)}['\"]", body):
                affected.add(column)
    if not affected:
        return []
    return [
        CodeHygieneIssue(
            code="categorical_groupby_includes_unobserved_combinations",
            severity="warning",
            message="A groupby uses a pd.cut/qcut categorical key without observed=True, which can materialize empty category combinations or fail with as_index=False.",
            evidence=json.dumps({"categorical_columns": sorted(affected)}),
            recommendation="Use observed=True for record-count/group-summary tasks unless the public task explicitly requests empty category combinations.",
        )
    ]


def _patch_categorical_groupby_observed_true(code: str, evidence: str) -> str:
    try:
        categorical_columns = set(json.loads(evidence).get("categorical_columns") or [])
    except Exception:
        return code

    def _replace(match: re.Match[str]) -> str:
        body = match.group("body")
        if re.search(r"\bobserved\s*=", body):
            return match.group(0)
        if not any(re.search(rf"['\"]{re.escape(column)}['\"]", body) for column in categorical_columns):
            return match.group(0)
        separator = "" if not body.strip() else ", "
        return f".groupby({body}{separator}observed=True)"

    return re.sub(r"\.groupby\s*\((?P<body>[^)]*)\)", _replace, code, flags=re.DOTALL)


def _public_named_payload_join_contracts(task_objective: str) -> list[dict[str, object]]:
    task = task_objective or ""
    markers = list(re.finditer(r"\brule\s+\d+\s*:", task, flags=re.IGNORECASE))
    sections: list[str] = []
    if markers:
        for index, marker in enumerate(markers):
            end = markers[index + 1].start() if index + 1 < len(markers) else len(task)
            sections.append(task[marker.start() : end])
    else:
        sections = [task]
    contracts: list[dict[str, object]] = []
    for section in sections:
        if not re.search(r"\b(?:join|merge)\b", section, re.IGNORECASE):
            continue
        key_matches = list(re.finditer(
            r"\b(?:on|through|based\s+on)\s+(?:the\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_.]*)"
            r"(?:\s+(?:field|column))?",
            section,
            re.IGNORECASE,
        ))
        key_match = key_matches[-1] if key_matches else None
        payload_match = re.search(
            r"\badd\s+(?P<cols>[A-Za-z_][A-Za-z0-9_.]*"
            r"(?:\s*,\s*[A-Za-z_][A-Za-z0-9_.]*)*(?:\s*,?\s*and\s+[A-Za-z_][A-Za-z0-9_.]*)?)"
            r"\s+(?:fields|columns)\b",
            section,
            re.IGNORECASE,
        )
        if key_match is None or payload_match is None:
            continue
        payloads = [
            value.strip()
            for value in re.split(r"\s*,\s*|\s+and\s+", payload_match.group("cols"), flags=re.IGNORECASE)
            if value.strip()
        ]
        if payloads:
            referenced_rules = [
                int(value)
                for value in re.findall(r"\b(?:result\s+of\s+)?rule\s+(\d+)\b", section, re.IGNORECASE)
            ]
            current_rule_match = re.match(r"\s*rule\s+(\d+)\s*:", section, re.IGNORECASE)
            if current_rule_match is not None:
                current_rule_number = int(current_rule_match.group(1))
                referenced_rules = [value for value in referenced_rules if value != current_rule_number]
            contracts.append(
                {
                    "key": key_match.group("key"),
                    "payload_columns": payloads,
                    "referenced_rules": list(dict.fromkeys(referenced_rules)),
                }
            )
    return contracts


def _detect_named_payload_join_uses_whole_right_frame(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    contracts = _public_named_payload_join_contracts(task_objective)
    if not contracts:
        return []
    merge_patterns = (
        re.compile(
            r"(?P<full>(?P<left>\b[A-Za-z_]\w*)\.merge\(\s*"
            r"(?P<right_expr>(?P<right>[A-Za-z_]\w*)(?:\s*\[\s*\[[^\]]*\]\s*\])?)\s*,"
            r"(?P<args>[^)]*)\))",
            re.DOTALL,
        ),
        re.compile(
            r"(?P<full>pd\.merge\(\s*(?P<left>[A-Za-z_]\w*)\s*,\s*"
            r"(?P<right_expr>(?P<right>[A-Za-z_]\w*)(?:\s*\[\s*\[[^\]]*\]\s*\])?)\s*,"
            r"(?P<args>[^)]*)\))",
            re.DOTALL,
        ),
    )
    matches: list[dict[str, object]] = []
    for contract in contracts:
        key = str(contract["key"])
        for pattern in merge_patterns:
            for match in pattern.finditer(code):
                if match.group("left").casefold() == "pd":
                    continue
                args = match.group("args")
                if not re.search(rf"\bon\s*=\s*['\"]{re.escape(key)}['\"]", args, re.IGNORECASE):
                    continue
                referenced_rules = [int(value) for value in contract.get("referenced_rules") or []]
                if len(referenced_rules) >= 2:
                    merge_symbols = [match.group("left"), match.group("right")]
                    if not all(
                        any(
                            re.search(
                                rf"(?:^|_)(?:r|rule|result)_?{rule_number}(?:$|_)",
                                symbol,
                                re.IGNORECASE,
                            )
                            for symbol in merge_symbols
                        )
                        for rule_number in referenced_rules
                    ):
                        continue
                expected_columns = [key, *list(contract["payload_columns"])]
                right_expression = match.group("right_expr")
                projected_columns = re.findall(r"['\"]([^'\"]+)['\"]", right_expression)
                if projected_columns and [value.casefold() for value in projected_columns] == [
                    value.casefold() for value in expected_columns
                ]:
                    continue
                matches.append(
                    {
                        "merge_text": match.group("full"),
                        "right": match.group("right"),
                        "right_expression": right_expression,
                        "key": key,
                        "payload_columns": list(contract["payload_columns"]),
                        "projected_columns": projected_columns,
                        "referenced_rules": referenced_rules,
                    }
                )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="named_payload_join_uses_whole_right_frame",
            severity="warning",
            message="A public join names the right-side payload columns to add, but the script merges the entire right intermediate.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Project the right intermediate to the public join key plus exactly the named payload columns before merging.",
        )
    ]


def _detect_named_payload_join_reads_payload_from_left_projection(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    contracts = _public_named_payload_join_contracts(task_objective)
    if not contracts:
        return []
    pattern = re.compile(
        r"pd\.merge\(\s*(?P<left_expr>(?P<left>[A-Za-z_]\w*)\s*\[\s*\[(?P<left_cols>[^\]]+)\]\s*\])\s*,"
        r"\s*(?P<right>[A-Za-z_]\w*)(?:\s*\[\s*\[[^\]]*\]\s*\])?\s*,(?P<args>[^)]*)\)",
        flags=re.DOTALL,
    )
    matches: list[dict[str, object]] = []
    for contract in contracts:
        key = str(contract["key"])
        payloads = [str(column) for column in contract["payload_columns"]]
        for match in pattern.finditer(code):
            if not re.search(rf"\bon\s*=\s*['\"]{re.escape(key)}['\"]", match.group("args"), re.IGNORECASE):
                continue
            left_columns = re.findall(r"['\"]([^'\"]+)['\"]", match.group("left_cols"))
            left_names = {value.casefold() for value in left_columns}
            leaked = [column for column in payloads if column.casefold() in left_names]
            if not leaked:
                continue
            matches.append(
                {
                    "left": match.group("left"),
                    "left_expression": match.group("left_expr"),
                    "right": match.group("right"),
                    "key": key,
                    "payload_columns": payloads,
                    "payload_columns_read_from_left": leaked,
                }
            )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="named_payload_join_reads_payload_from_left_projection",
            severity="warning",
            message="A join projects fields from the left frame that the public contract says must be added from the right frame.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Keep the current left result intact and project the named payload only from the right input before joining.",
        )
    ]


def _patch_named_payload_join_reads_payload_from_left_projection(code: str, evidence: str) -> str:
    try:
        matches = json.loads(evidence).get("matches", [])
    except Exception:
        return code
    patched = code
    for item in matches:
        left = str(item.get("left") or "")
        left_expression = str(item.get("left_expression") or "")
        right = str(item.get("right") or "")
        key = str(item.get("key") or "")
        payload_columns = [str(column) for column in item.get("payload_columns", []) if str(column)]
        if left and left_expression:
            patched = patched.replace(left_expression, left, 1)
        if left and right and key and payload_columns:
            projected = f"{right}[{[key, *payload_columns]!r}]"
            patched = re.sub(
                rf"(?P<prefix>pd\.merge\(\s*{re.escape(left)}\s*,\s*){re.escape(right)}\b",
                lambda match: f"{match.group('prefix')}{projected}",
                patched,
                count=1,
            )
    return patched


def _public_atomic_missing_field_pairs(task_objective: str) -> list[tuple[str, str]]:
    pattern = re.compile(
        r"rows?\s+with\s+missing\s+(?P<left>[A-Za-z_][A-Za-z0-9_.]*)\s+or\s+"
        r"(?P<right>[A-Za-z_][A-Za-z0-9_.]*)[^.\n]{0,500}?fill\s+"
        r"(?P=left)\s+as\b[^.\n]{0,200}?\band\s+(?P=right)\s+as\b",
        flags=re.IGNORECASE | re.DOTALL,
    )
    return [(match.group("left"), match.group("right")) for match in pattern.finditer(task_objective or "")]


def _detect_paired_default_fields_use_separate_missing_masks(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    matches: list[dict[str, str]] = []
    for left, right in _public_atomic_missing_field_pairs(task_objective):
        left_assignment = re.search(
            rf"(?m)^\s*(?P<mask>[A-Za-z_]\w*)\s*=\s*(?P<frame>[A-Za-z_]\w*)"
            rf"\[['\"]{re.escape(left)}['\"]\]\.isna\(\)\s*$",
            code,
            re.IGNORECASE,
        )
        right_assignment = re.search(
            rf"(?m)^\s*(?P<mask>[A-Za-z_]\w*)\s*=\s*(?P<frame>[A-Za-z_]\w*)"
            rf"\[['\"]{re.escape(right)}['\"]\]\.isna\(\)\s*$",
            code,
            re.IGNORECASE,
        )
        if left_assignment is None or right_assignment is None:
            continue
        if left_assignment.group("frame") != right_assignment.group("frame"):
            continue
        if left_assignment.group("mask") == right_assignment.group("mask"):
            continue
        matches.append(
            {
                "frame": left_assignment.group("frame"),
                "left_field": left,
                "right_field": right,
                "left_mask": left_assignment.group("mask"),
                "right_mask": right_assignment.group("mask"),
            }
        )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="paired_default_fields_use_separate_missing_masks",
            severity="warning",
            message="A public paired-field fill triggers when either field is missing, but the script builds separate per-field masks.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Use the same combined OR-missing mask for both field assignments.",
        )
    ]


def _excel_column_number(column_letters: str) -> int:
    value = 0
    for char in column_letters.upper():
        if not ("A" <= char <= "Z"):
            return 0
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def _excel_column_letters_between(start: str, end: str) -> list[str]:
    start_number = _excel_column_number(start)
    end_number = _excel_column_number(end)
    if start_number <= 0 or end_number < start_number or end_number - start_number > 50:
        return []

    def _letters(number: int) -> str:
        result = ""
        while number:
            number, remainder = divmod(number - 1, 26)
            result = chr(ord("A") + remainder) + result
        return result

    return [_letters(number) for number in range(start_number, end_number + 1)]


def _public_ordered_excel_columns(task_objective: str) -> list[str]:
    candidates: list[list[str]] = []
    for match in re.finditer(r"\bcolumns?\s+([^\.\n]{1,100})", task_objective or "", flags=re.IGNORECASE):
        clause = match.group(1)
        range_match = re.search(r"\b([A-Z]{1,3})\s*:\s*([A-Z]{1,3})\b", clause)
        if range_match:
            expanded = _excel_column_letters_between(range_match.group(1), range_match.group(2))
            if expanded:
                candidates.append(expanded)
                continue
        letters = re.findall(r"(?<![A-Za-z])([A-Z]{1,3})(?![A-Za-z])", clause)
        if len(letters) >= 2:
            candidates.append(letters)
    return max(candidates, key=len) if candidates else []


def _detect_workbook_excel_letters_accessed_as_ordinal_headers(
    code: str,
    task_objective: str,
) -> list[CodeHygieneIssue]:
    letters = _public_ordered_excel_columns(task_objective)
    if len(letters) < 2:
        return []
    row_variables = set(
        re.findall(
            r"\bfor\s+[^,\n]+,\s*([A-Za-z_]\w*)\s+in\s+[A-Za-z_]\w*\.iterrows\(\)",
            code,
        )
    )
    ordinal_labels = {str(index) for index in range(1, len(letters) + 1)}
    evidence_matches: list[str] = []
    for variable in row_variables:
        pattern = re.compile(
            rf"\b{re.escape(variable)}(?:\[\s*['\"](?P<sub>\d+)['\"]\s*\]|\.get\(\s*['\"](?P<get>\d+)['\"])",
        )
        for match in pattern.finditer(code):
            label = match.group("sub") or match.group("get")
            if label in ordinal_labels:
                evidence_matches.append(match.group(0))
    at_pattern = re.compile(
        r"\b[A-Za-z_]\w*\.at\[[^,\]\n]+,\s*['\"](?P<label>\d+)['\"]\s*\]"
    )
    for match in at_pattern.finditer(code):
        if match.group("label") in ordinal_labels:
            evidence_matches.append(match.group(0))
    if not evidence_matches:
        return []
    return [
        CodeHygieneIssue(
            code="workbook_excel_letters_accessed_as_ordinal_headers",
            severity="error",
            message="Generated workbook code treats public Excel column letters as invented ordinal pandas headers.",
            evidence=json.dumps(
                {
                    "letters": letters,
                    "zero_based_positions": [_excel_column_number(letter) - 1 for letter in letters],
                    "row_variables": sorted(row_variables),
                    "matches": evidence_matches[:12],
                },
                ensure_ascii=False,
            ),
            recommendation="Access the public Excel columns by their zero-based positions (or openpyxl coordinates), not guessed labels such as '1' and '2'.",
        )
    ]


def _patch_workbook_excel_letters_accessed_as_ordinal_headers(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    positions = [int(value) for value in payload.get("zero_based_positions") or []]
    row_variables = {str(value) for value in payload.get("row_variables") or []}
    if not positions:
        return code

    def _position(label: str) -> int | None:
        index = int(label) - 1
        return positions[index] if 0 <= index < len(positions) else None

    updated = code
    for variable in sorted(row_variables):
        subscript_pattern = re.compile(
            rf"\b{re.escape(variable)}\[\s*['\"](?P<label>\d+)['\"]\s*\]"
        )
        updated = subscript_pattern.sub(
            lambda match: (
                f"{variable}.iloc[{_position(match.group('label'))}]"
                if _position(match.group("label")) is not None
                else match.group(0)
            ),
            updated,
        )
        get_pattern = re.compile(
            rf"\b{re.escape(variable)}\.get\(\s*['\"](?P<label>\d+)['\"]\s*,\s*[^\)]+\)"
        )
        updated = get_pattern.sub(
            lambda match: (
                f"{variable}.iloc[{_position(match.group('label'))}]"
                if _position(match.group("label")) is not None
                else match.group(0)
            ),
            updated,
        )

    at_pattern = re.compile(
        r"\b(?P<frame>[A-Za-z_]\w*)\.at\[(?P<index>[^,\]\n]+),\s*['\"](?P<label>\d+)['\"]\s*\]"
    )
    updated = at_pattern.sub(
        lambda match: (
            f"{match.group('frame')}.iloc[{match.group('frame')}.index.get_loc({match.group('index').strip()}), "
            f"{_position(match.group('label'))}]"
            if _position(match.group("label")) is not None
            else match.group(0)
        ),
        updated,
    )
    return updated


def _literal_empty_only_columns(task_objective: str) -> set[str]:
    columns: set[str] = set()
    for clause in re.split(r"[\n;]", task_objective or ""):
        if "empty string" not in clause.lower():
            continue
        if re.search(r"\b(?:missing|null|nan|blank)\b", clause, re.IGNORECASE):
            continue
        for match in re.finditer(
            r"(?:the\s+)?(?:['\"](?P<quoted>[^'\"]+)['\"]|(?P<bare>[A-Za-z_][\w.]*))\s+(?:field|column)\b",
            clause,
            re.IGNORECASE,
        ):
            columns.add(match.group("quoted") or match.group("bare"))
        for match in re.finditer(
            r"\b(?:field|column)\s+['\"]?(?P<name>[A-Za-z_][\w.]*)['\"]?",
            clause,
            re.IGNORECASE,
        ):
            columns.add(match.group("name"))
    for column in list(columns):
        for clause in re.split(r"[\n;]", task_objective or ""):
            if column.lower() not in clause.lower():
                continue
            if "empty string" in clause.lower():
                continue
            if re.search(r"\b(?:missing|null|nan|blank)\b", clause, re.IGNORECASE):
                columns.discard(column)
                break
    return columns


def _detect_literal_empty_string_fillna_conflation(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    columns = _literal_empty_only_columns(task_objective)
    if not columns:
        return []
    matches: list[dict[str, str]] = []
    for column in columns:
        pattern = re.compile(
            rf"^(?P<full>(?P<indent>[ \t]*)(?P<frame>[A-Za-z_]\w*)"
            rf"\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*=\s*(?P=frame)"
            rf"\[\s*['\"]{re.escape(column)}['\"]\s*\]\.fillna\(\s*['\"]['\"]\s*\)"
            rf"(?:[ \t]*#[^\r\n]*)?)$",
            re.MULTILINE,
        )
        for match in pattern.finditer(code):
            following = code[match.end() : match.end() + 700]
            if not re.search(
                rf"(?:{re.escape(column)}[^\n]*(?:==|replace\()[^\n]*['\"]['\"]|"
                rf"['\"]['\"][^\n]*(?:==|replace\()[^\n]*{re.escape(column)})",
                following,
                re.IGNORECASE,
            ):
                continue
            matches.append({"full": match.group("full"), "column": column})
        missing_assignment = re.compile(
            rf"^(?P<full>[ \t]*(?P<frame>[A-Za-z_]\w*)\.loc\["
            rf"(?P=frame)\[\s*['\"]{re.escape(column)}['\"]\s*\]\.isna\(\)\s*,\s*"
            rf"['\"]{re.escape(column)}['\"]\s*\]\s*=\s*[^\r\n#]+"
            rf"(?:[ \t]*#[^\r\n]*)?)$",
            re.MULTILINE,
        )
        for match in missing_assignment.finditer(code):
            matches.append({"full": match.group("full"), "column": column})
        chained_fill = re.compile(
            rf"^(?P<full>(?P<indent>[ \t]*)(?P<target>(?P<frame>[A-Za-z_]\w*)"
            rf"\[\s*['\"]{re.escape(column)}['\"]\s*\])\s*=\s*(?P=target)"
            rf"(?P<fill>\.fillna\(\s*['\"]['\"]\s*\))(?P<tail>[^\n]*\.replace\([^\n]*['\"]['\"][^\n]*))$",
            re.MULTILINE,
        )
        for match in chained_fill.finditer(code):
            matches.append(
                {
                    "full": match.group("full"),
                    "column": column,
                    "replacement": (
                        f"{match.group('indent')}{match.group('target')} = "
                        f"{match.group('target')}{match.group('tail')}"
                    ),
                }
            )
        inline_fill_condition = re.compile(
            rf"^(?P<full>(?P<indent>[ \t]*)(?P<frame>[A-Za-z_]\w*)\.loc\["
            rf"(?P<source>(?P=frame)\[\s*['\"]{re.escape(column)}['\"]\s*\])"
            rf"\.fillna\(\s*['\"]['\"]\s*\)\s*==\s*['\"]['\"]\s*,\s*"
            rf"['\"]{re.escape(column)}['\"]\s*\]\s*=\s*(?P<value>[^\r\n]+))$",
            re.MULTILINE,
        )
        for match in inline_fill_condition.finditer(code):
            matches.append(
                {
                    "full": match.group("full"),
                    "column": column,
                    "replacement": (
                        f"{match.group('indent')}{match.group('frame')}.loc["
                        f"{match.group('source')} == '', {column!r}] = {match.group('value')}"
                    ),
                }
            )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="literal_empty_string_rule_conflates_missing_values",
            severity="warning",
            message="A literal-empty-string rule also rewrites missing values, changing rows outside the public condition.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Apply the replacement only to literal empty strings and preserve null values unless the public rule also names missing/null values.",
        )
    ]


_FIXED_DECIMAL_STRING_DOUBLE_ROUND_RE = re.compile(
    r"^(?P<full>(?P<indent>[ \t]*)(?P<target>(?P<frame>[A-Za-z_]\w*)"
    r"\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\])\s*=\s*(?P=frame)"
    r"\[\s*['\"](?P=column)['\"]\s*\]\.round\(\s*(?P<round_digits>\d+)\s*\)"
    r"\.map\(\s*lambda\s+(?P<variable>[A-Za-z_]\w*)\s*:\s*f(?P<quote>['\"])"
    r"\{(?P=variable):\.(?P<format_digits>\d+)f\}(?P=quote)\s*\)\s*)$",
    re.MULTILINE,
)

_FIXED_DECIMAL_STRING_DOUBLE_ROUND_METHOD_RE = re.compile(
    r"^(?P<full>(?P<indent>[ \t]*)(?P<target>(?P<frame>[A-Za-z_]\w*)"
    r"\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\])\s*=\s*(?P=frame)"
    r"\[\s*['\"](?P=column)['\"]\s*\]\.round\(\s*(?P<round_digits>\d+)\s*\)"
    r"\.map\(\s*['\"]\{:\.(?P<format_digits>\d+)f\}['\"]\.format\s*\)\s*)$",
    re.MULTILINE,
)


def _fixed_decimal_string_contracts(task_objective: str) -> dict[str, int]:
    contracts: dict[str, int] = {}
    pattern = re.compile(
        r"(?:format|convert)\s+(?:the\s+)?(?P<column>[A-Za-z_][\w.]*)\s+(?:field|column)?\s*values?"
        r"[^.\n]{0,100}?strings?\s+with\s+(?P<digits>\d+)\s+decimal\s+places?",
        re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective or ""):
        contracts[match.group("column").lower()] = int(match.group("digits"))
    return contracts


def _detect_fixed_decimal_string_double_rounding(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    contracts = _fixed_decimal_string_contracts(task_objective)
    if not contracts:
        return []
    matches: list[dict[str, str]] = []
    patterns = (_FIXED_DECIMAL_STRING_DOUBLE_ROUND_RE, _FIXED_DECIMAL_STRING_DOUBLE_ROUND_METHOD_RE)
    for pattern in patterns:
        for match in pattern.finditer(code):
            digits = int(match.group("round_digits"))
            if digits != int(match.group("format_digits")):
                continue
            if contracts.get(match.group("column").lower()) != digits:
                continue
            replacement = re.sub(r"\.round\(\s*\d+\s*\)(?=\.map)", "", match.group("full"), count=1)
            matches.append({"full": match.group("full"), "replacement": replacement})
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="fixed_decimal_string_uses_double_rounding",
            severity="warning",
            message="A fixed-decimal string conversion rounds numerically and then rounds again during formatting.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Format the original numeric value directly; the fixed-decimal formatter performs the requested rounding once.",
        )
    ]


_FORMATTED_SERIES_CONCAT_RE = re.compile(
    r"^(?P<full>(?P<indent>[ \t]*)(?P<target>(?P<target_frame>[A-Za-z_]\w*)"
    r"\[\s*['\"][^'\"]+['\"]\s*\])\s*=\s*"
    r"(?P<left>(?P<left_frame>[A-Za-z_]\w*)\[\s*['\"](?P<left_column>[^'\"]+)['\"]\s*\])"
    r"\.astype\(\s*str\s*\)\s*\+\s*['\"](?P<separator>[^'\"]*)['\"]\s*\+\s*"
    r"(?P<right>(?P<right_frame>[A-Za-z_]\w*)\[\s*['\"](?P<right_column>[^'\"]+)['\"]\s*\])"
    r"\.astype\(\s*str\s*\)\s*)$",
    re.MULTILINE,
)

_PRIOR_BLANK_FILL_RE = re.compile(
    r"^(?P<full>[ \t]*(?P<source>(?P<frame>[A-Za-z_]\w*)"
    r"\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\])\s*=\s*(?P=source)"
    r"\.fillna\(\s*['\"]['\"]\s*\)\s*(?:#.*)?)$",
    re.MULTILINE,
)

_PLAIN_SERIES_CONCAT_RE = re.compile(
    r"^(?P<full>(?P<indent>[ \t]*)(?P<target>(?P<target_frame>[A-Za-z_]\w*)"
    r"\[\s*['\"][^'\"]+['\"]\s*\])\s*=\s*"
    r"(?P<left>(?P<left_frame>[A-Za-z_]\w*)\[\s*['\"](?P<left_column>[^'\"]+)['\"]\s*\])"
    r"\s*\+\s*['\"](?P<separator>[^'\"]*)['\"]\s*\+\s*"
    r"(?P<right>(?P<right_frame>[A-Za-z_]\w*)\[\s*['\"](?P<right_column>[^'\"]+)['\"]\s*\])\s*)$",
    re.MULTILINE,
)

_REQUIRED_WRAPPED_SERIES_CONCAT_RE = re.compile(
    r"^(?P<full>(?P<indent>[ \t]*)(?P<target>(?P<target_frame>[A-Za-z_]\w*)"
    r"\[\s*['\"][^'\"]+['\"]\s*\])\s*=\s*(?P<expr>"
    r"(?P<left>(?P<left_frame>[A-Za-z_]\w*)\[\s*['\"](?P<left_column>[^'\"]+)['\"]\s*\])"
    r"(?:\.astype\(\s*str\s*\))?\s*\+\s*['\"](?P<prefix>[^'\"]+)['\"]\s*\+\s*"
    r"(?P<right>(?P<right_frame>[A-Za-z_]\w*)\[\s*['\"](?P<right_column>[^'\"]+)['\"]\s*\])"
    r"\.astype\(\s*str\s*\)\s*\+\s*['\"](?P<suffix>[^'\"]+)['\"]\s*))$",
    re.MULTILINE,
)


def _detect_formatted_series_concat_missing_literals(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    if not re.search(r"\b(?:merge|combine|concatenate|format)\b", task_objective or "", re.IGNORECASE):
        return []
    task_lower = (task_objective or "").lower()
    matches: list[dict[str, str]] = []
    for match in _FORMATTED_SERIES_CONCAT_RE.finditer(code):
        public_names = (
            match.group("left_column").lower(),
            match.group("right_column").lower(),
        )
        if not all(name in task_lower for name in public_names):
            continue
        matches.append(
            {
                "full": match.group("full"),
                "indent": match.group("indent"),
                "target": match.group("target"),
                "left": match.group("left"),
                "right": match.group("right"),
                "separator": match.group("separator"),
            }
        )
    prior_blank_fills = {match.group("source"): match.end() for match in _PRIOR_BLANK_FILL_RE.finditer(code)}
    for match in _PLAIN_SERIES_CONCAT_RE.finditer(code):
        left = match.group("left")
        right = match.group("right")
        fill_positions = [prior_blank_fills.get(left), prior_blank_fills.get(right)]
        if not all(position is not None and position < match.start() for position in fill_positions):
            continue
        if match.start() - max(int(position) for position in fill_positions if position is not None) > 1200:
            continue
        public_names = (
            match.group("left_column").lower(),
            match.group("right_column").lower(),
        )
        if not all(name in task_lower for name in public_names):
            continue
        matches.append(
            {
                "full": match.group("full"),
                "indent": match.group("indent"),
                "target": match.group("target"),
                "left": left,
                "right": right,
                "separator": match.group("separator"),
            }
        )
    for match in _REQUIRED_WRAPPED_SERIES_CONCAT_RE.finditer(code):
        public_names = (
            match.group("left_column").lower(),
            match.group("right_column").lower(),
        )
        if not all(name in task_lower for name in public_names):
            continue
        if not re.search(r"\bformat\b[^.\n]{0,180}[('\"].*[)'\"]", task_objective or "", re.IGNORECASE):
            continue
        replacement = (
            f"{match.group('indent')}{match.group('target')} = "
            f"({match.group('expr')}).mask("
            f"{match.group('left')}.isna() | {match.group('right')}.isna())"
        )
        matches.append(
            {
                "full": match.group("full"),
                "indent": match.group("indent"),
                "target": match.group("target"),
                "left": match.group("left"),
                "right": match.group("right"),
                "separator": match.group("prefix") + match.group("suffix"),
                "replacement": replacement,
            }
        )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="formatted_series_concat_emits_missing_literals",
            severity="warning",
            message="String conversion before concatenation can emit visible nan/None tokens for missing components.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Fill individual display components with empty text and restore null when every component is missing.",
        )
    ]


def _detect_vector_transform_scalar_apply_rounding(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    if not re.search(
        r"\b(?:min[- ]?max\s+normalization|normaliz(?:e|ation)|z[- ]?score\s+standardization|standardiz(?:e|ation))\b",
        task_objective or "",
        re.IGNORECASE,
    ):
        return []
    pattern = re.compile(
        r"(?P<full>(?P<indent>^[ \t]*)(?P<frame>[A-Za-z_]\w*)"
        r"\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]\s*=\s*"
        r"(?P=frame)\[\s*['\"](?P=column)['\"]\s*\]\.apply\(\s*"
        r"lambda\s+(?P<variable>[A-Za-z_]\w*)\s*:\s*round\("
        r"(?P<expression>.+?),\s*(?P<digits>\d+)\s*\)\s*\))",
        re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    matches: list[dict[str, str]] = []
    for match in pattern.finditer(code):
        variable = match.group("variable")
        expression = match.group("expression").strip()
        if not re.search(rf"\b{re.escape(variable)}\b", expression):
            continue
        if re.search(rf"\b(?:float|int|str)\s*\(\s*{re.escape(variable)}\b", expression):
            continue
        matches.append(
            {
                "full": match.group("full"),
                "indent": match.group("indent"),
                "frame": match.group("frame"),
                "column": match.group("column"),
                "variable": variable,
                "expression": expression,
                "digits": match.group("digits"),
            }
        )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="vector_transform_uses_scalar_apply_rounding",
            severity="warning",
            message="A vector normalization/standardization uses per-row scalar round, which can drift at binary half-step boundaries.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Evaluate the formula as a pandas Series and apply Series.round at the public rounding step.",
        )
    ]


def _public_pivot_row_index(task_objective: str) -> str:
    match = re.search(
        r"\b(?:using|use)\s+(?P<column>[A-Za-z_][\w.]*)\s+as\s+(?:the\s+)?row\s+index\b",
        task_objective or "",
        flags=re.IGNORECASE,
    )
    return match.group("column") if match else ""


def _detect_pivot_alphabetical_sort_moves_row_index(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    row_index = _public_pivot_row_index(task_objective)
    if not row_index or not re.search(
        r"\bcolumns?\b[^.\n]{0,80}\b(?:sorted|sort)\b[^.\n]{0,40}\balphabetically\b"
        r"|\bcolumns?\s+sorted\s+alphabetically\b",
        task_objective or "",
        flags=re.IGNORECASE,
    ):
        return []
    if not re.search(
        rf"pivot(?:_table)?\s*\([^)]*\bindex\s*=\s*['\"]{re.escape(row_index)}['\"]",
        code,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    replacements: list[dict[str, object]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        value = node.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "sorted"
            and value.args
            and isinstance(value.args[0], ast.Attribute)
            and value.args[0].attr == "columns"
            and isinstance(value.args[0].value, ast.Name)
        ):
            continue
        replacements.append(
            {
                "line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "list_var": node.targets[0].id,
                "frame": value.args[0].value.id,
                "row_index": row_index,
            }
        )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="pivot_alphabetical_sort_moves_row_index",
            severity="warning",
            message="The script alphabetizes every pivot column and moves the declared row-index field out of the leading position.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Keep declared pivot row-index fields first and alphabetize only dynamic pivot category columns.",
        )
    ]


def _patch_pivot_alphabetical_sort_moves_row_index(code: str, evidence: str) -> str:
    try:
        replacements = json.loads(evidence).get("replacements", [])
    except Exception:
        return code
    patched = code
    for item in replacements:
        list_var = str(item.get("list_var") or "")
        frame = str(item.get("frame") or "")
        row_index = str(item.get("row_index") or "")
        if not list_var or not frame or not row_index:
            continue
        try:
            tree = ast.parse(patched)
        except SyntaxError:
            continue
        target_node: ast.Assign | None = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            if not isinstance(node.targets[0], ast.Name) or node.targets[0].id != list_var:
                continue
            value = node.value
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "sorted"
                and value.args
                and isinstance(value.args[0], ast.Attribute)
                and value.args[0].attr == "columns"
                and isinstance(value.args[0].value, ast.Name)
                and value.args[0].value.id == frame
            ):
                target_node = node
                break
        if target_node is None:
            continue
        lines = patched.splitlines(keepends=True)
        line = target_node.lineno
        end_line = getattr(target_node, "end_lineno", line)
        indent = re.match(r"^[ \t]*", lines[line - 1]).group(0)
        replacement = (
            f"{indent}{list_var} = [{row_index!r}] + "
            f"sorted(c for c in {frame}.columns if c != {row_index!r})\n"
        )
        lines[line - 1 : end_line] = [replacement]
        patched = "".join(lines)
    return patched


def _public_split_replacement_contract(task_objective: str) -> dict[str, str]:
    pattern = re.compile(
        r"\bsplit\s+the\s+(?P<source>[A-Za-z_][\w.]*)\s+column\s+in\s+input(?P<input_index>\d+)"
        r"[^.\n]{0,180}?\binto\s+(?P<left>[A-Za-z_][\w.]*)\s+and\s+"
        r"(?P<right>[A-Za-z_][\w.]*)\s+columns?",
        flags=re.IGNORECASE,
    )
    match = pattern.search(task_objective or "")
    if not match:
        return {}
    source = match.group("source")
    if not re.search(
        rf"\b(?:delete|drop|remove)\s+(?:the\s+)?(?:original\s+)?{re.escape(source)}\s+column\b",
        task_objective or "",
        flags=re.IGNORECASE,
    ):
        return {}
    return {key: value for key, value in match.groupdict().items()}


def _public_column_renames(task_objective: str) -> dict[str, str]:
    renames: dict[str, str] = {}
    pattern = re.compile(
        r"\bfor\s+the\s+(?P<source>[A-Za-z_][\w.]*)\s+column\b[^.\n]{0,220}?"
        r"\brename\s+(?:the\s+)?column\s+to\s+(?P<target>[A-Za-z_][\w.]*)\b",
        flags=re.IGNORECASE,
    )
    for match in pattern.finditer(task_objective or ""):
        renames[match.group("source")] = match.group("target")
    return renames


def _detect_split_replacement_final_projection_order(
    code: str,
    task_objective: str = "",
    raw_paths: list[str | Path] | None = None,
) -> list[CodeHygieneIssue]:
    contract = _public_split_replacement_contract(task_objective)
    if not contract:
        return []
    input_name = f"input{contract['input_index']}.csv".casefold()
    header: list[str] = []
    for path_like in raw_paths or []:
        path = Path(path_like)
        if path.name.casefold() == input_name:
            header = _read_csv_header(path)
            break
    source = contract["source"]
    if source not in header:
        return []
    renames = _public_column_renames(task_objective)
    base_order: list[str] = []
    for column in header:
        if column == source:
            base_order.extend([contract["left"], contract["right"]])
        else:
            base_order.append(renames.get(column, column))
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    replacements: list[dict[str, object]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        if "final" not in node.targets[0].id.casefold():
            continue
        current = _literal_string_list(node.value)
        if not current or source in current or not all(column in current for column in base_order):
            continue
        desired = [column for column in base_order if column in current]
        desired.extend(column for column in current if column not in desired)
        if desired == current:
            continue
        replacements.append(
            {
                "line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "target": node.targets[0].id,
                "current": current,
                "desired": desired,
            }
        )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="split_replacement_final_projection_order",
            severity="warning",
            message="The final projection moves split replacement columns away from the deleted source column's original slot.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Replace the deleted source in place with the split columns and preserve surviving source-column order.",
        )
    ]


def _patch_split_replacement_final_projection_order(code: str, evidence: str) -> str:
    try:
        replacements = json.loads(evidence).get("replacements", [])
    except Exception:
        return code
    patched = code
    for item in replacements:
        target = str(item.get("target") or "")
        current = [str(column) for column in item.get("current", []) if str(column)]
        desired = [str(column) for column in item.get("desired", []) if str(column)]
        if not target or not current or not desired:
            continue
        try:
            tree = ast.parse(patched)
        except SyntaxError:
            continue
        target_node: ast.Assign | None = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            if not isinstance(node.targets[0], ast.Name) or node.targets[0].id != target:
                continue
            if _literal_string_list(node.value) == current:
                target_node = node
                break
        if target_node is None:
            continue
        lines = patched.splitlines(keepends=True)
        line = target_node.lineno
        end_line = getattr(target_node, "end_lineno", line)
        indent = re.match(r"^[ \t]*", lines[line - 1]).group(0)
        lines[line - 1 : end_line] = [f"{indent}{target} = {desired!r}\n"]
        patched = "".join(lines)
    return patched


def _public_inclusive_range_upper_bounds(task_objective: str) -> set[str]:
    task = task_objective or ""
    if not re.search(r"\b(?:below|less than)\s+-?\d", task, flags=re.IGNORECASE):
        return set()
    if not re.search(r"\b(?:above|greater than)\s+-?\d", task, flags=re.IGNORECASE):
        return set()
    return {
        match.group("upper")
        for match in re.finditer(
            r"(?<![\w.])[-+]?\d+(?:\.\d+)?\s*-\s*(?P<upper>[-+]?\d+(?:\.\d+)?)",
            task,
        )
    }


def _detect_categorical_range_upper_bound_excluded(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    upper_bounds = _public_inclusive_range_upper_bounds(task_objective)
    if not upper_bounds:
        return []
    replacements: list[dict[str, object]] = []
    pattern = re.compile(
        r"(?m)^(?P<indent>[ \t]*)(?P<prefix>(?:if|elif)\s+[^:\n]*?)\s*<\s*(?P<bound>[-+]?\d+(?:\.\d+)?)\s*:\s*$"
    )
    for match in pattern.finditer(code):
        if match.group("bound") not in upper_bounds:
            continue
        line = code.count("\n", 0, match.start()) + 1
        replacements.append(
            {
                "line": line,
                "end_line": line,
                "old": match.group(0),
                "new": f"{match.group('indent')}{match.group('prefix')} <= {match.group('bound')}:",
            }
        )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="categorical_range_upper_bound_excluded",
            severity="warning",
            message="A chained categorical range excludes an upper endpoint that the public interval partition includes.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Use an inclusive comparison for the upper endpoint and verify every threshold with a boundary truth table.",
        )
    ]


def _patch_categorical_range_upper_bound_excluded(code: str, evidence: str) -> str:
    try:
        replacements = json.loads(evidence).get("replacements", [])
    except Exception:
        return code
    patched = code
    for item in replacements:
        old = str(item.get("old") or "")
        new = str(item.get("new") or "")
        if old and new:
            patched = patched.replace(old, new, 1)
    return patched


def _detect_categorical_partition_pd_cut_mixed_closure(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task = task_objective or ""
    match = re.search(
        r"\bless than\s+(?P<lower>[-+]?\d+(?:\.\d+)?)\b[^.\n]{0,160}?"
        r"\bbetween\s+(?P=lower)\s+and\s+(?P<upper>[-+]?\d+(?:\.\d+)?)\b[^.\n]{0,160}?"
        r"\bgreater than\s+(?P=upper)\b",
        task,
        flags=re.IGNORECASE,
    )
    if not match or not re.search(r"\bpd\.cut\s*\(", code) or not re.search(r"\bright\s*=\s*False\b", code):
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    replacements: list[dict[str, object]] = []
    lower = float(match.group("lower"))
    upper = float(match.group("upper"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "cut"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "pd"
            and call.args
        ):
            continue
        right = _keyword(call, "right")
        if not isinstance(right, ast.Constant) or right.value is not False:
            continue
        bins_node = _keyword(call, "bins")
        labels_node = _keyword(call, "labels")
        if not isinstance(bins_node, (ast.List, ast.Tuple)) or not isinstance(labels_node, (ast.List, ast.Tuple)):
            continue
        numeric_bins = [
            float(item.value)
            for item in bins_node.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, (int, float))
        ]
        labels = [_literal_string(item) for item in labels_node.elts]
        if lower not in numeric_bins or upper not in numeric_bins or len(labels) != 3 or any(label is None for label in labels):
            continue
        source = ast.get_source_segment(code, call.args[0]) or ""
        target = ast.get_source_segment(code, node.targets[0]) or ""
        if not source or not target:
            continue
        replacements.append(
            {
                "line": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "target": target,
                "source": source,
                "lower": match.group("lower"),
                "upper": match.group("upper"),
                "labels": labels,
            }
        )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="categorical_partition_pd_cut_mixed_closure",
            severity="warning",
            message="A single right-open pd.cut partition assigns the inclusive upper boundary of the public middle band to the high band.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Replace pd.cut with ordered explicit masks: value < lower, lower <= value <= upper, and value > upper; test both boundary values.",
        )
    ]


def _patch_categorical_partition_pd_cut_mixed_closure(code: str, evidence: str) -> str:
    try:
        replacements = json.loads(evidence).get("replacements", [])
    except Exception:
        return code
    patched = code
    for item in replacements:
        target = str(item.get("target") or "")
        source = str(item.get("source") or "")
        lower = str(item.get("lower") or "")
        upper = str(item.get("upper") or "")
        labels = [str(label) for label in item.get("labels", [])]
        if not target or not source or not lower or not upper or len(labels) != 3:
            continue
        try:
            tree = ast.parse(patched)
        except SyntaxError:
            continue
        target_node: ast.Assign | None = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            if not (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == "cut"
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "pd"
            ):
                continue
            if (ast.get_source_segment(patched, node.targets[0]) or "") == target:
                target_node = node
                break
        if target_node is None:
            continue
        lines = patched.splitlines(keepends=True)
        line = target_node.lineno
        end_line = getattr(target_node, "end_lineno", line)
        indent = re.match(r"^[ \t]*", lines[line - 1]).group(0)
        block = [
            f"{indent}{target} = pd.Series(pd.NA, index=({source}).index, dtype='object')\n",
            f"{indent}{target} = {target}.mask(({source}) < {lower}, {labels[0]!r})\n",
            (
                f"{indent}{target} = {target}.mask("
                f"({source}).between({lower}, {upper}, inclusive='both'), {labels[1]!r})\n"
            ),
            f"{indent}{target} = {target}.mask(({source}) > {upper}, {labels[2]!r})\n",
        ]
        lines[line - 1 : end_line] = block
        patched = "".join(lines)
    return patched


def _find_unrequested_pivot_axis_filter_sites(code: str, task_objective: str) -> list[dict[str, object]]:
    pivot_specs: list[str] = []
    for sentence in re.split(r"(?=\bRule\s+\d+\s*:)", task_objective or "", flags=re.IGNORECASE):
        if "pivot" not in sentence.casefold():
            continue
        axis_match = re.search(
            r"\b(?P<axis>[A-Za-z_][A-Za-z0-9_.]*)\s+as\s+(?:the\s+)?column\s+index\b",
            sentence,
            flags=re.IGNORECASE,
        )
        if not axis_match:
            continue
        axis = axis_match.group("axis")
        if re.search(r"\b(?:filter|restrict|limit|keep\s+only|only\s+keep)\b", sentence, re.IGNORECASE):
            continue
        if re.search(
            rf"\b(?:filter|restrict|limit|keep\s+only|only\s+keep)\b[^.\n]{{0,160}}\b{re.escape(axis)}\b",
            task_objective or "",
            re.IGNORECASE,
        ):
            continue
        pivot_specs.append(axis)
    if not pivot_specs:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    filters: dict[str, dict[str, object]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        value = node.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "copy"
            and isinstance(value.func.value, ast.Subscript)
        ):
            value = value.func.value
        if not isinstance(value, ast.Subscript) or not isinstance(value.value, ast.Name):
            continue
        isin_calls = [
            candidate
            for candidate in ast.walk(value.slice)
            if isinstance(candidate, ast.Call)
            and isinstance(candidate.func, ast.Attribute)
            and candidate.func.attr == "isin"
            and isinstance(candidate.func.value, ast.Subscript)
            and isinstance(candidate.func.value.value, ast.Name)
            and candidate.func.value.value.id == value.value.id
        ]
        if len(isin_calls) != 1:
            continue
        axis = _literal_string(isin_calls[0].func.value.slice)
        if not axis or axis.casefold() not in {item.casefold() for item in pivot_specs}:
            continue
        filters[node.targets[0].id] = {
            "target": node.targets[0].id,
            "source": value.value.id,
            "axis": axis,
            "start_line": int(node.lineno),
            "end_line": int(getattr(node, "end_lineno", node.lineno)),
        }

    sites: list[dict[str, object]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "pivot_table":
            continue
        pivot_source = ""
        if isinstance(node.func.value, ast.Name) and node.func.value.id == "pd":
            if node.args and isinstance(node.args[0], ast.Name):
                pivot_source = node.args[0].id
        elif isinstance(node.func.value, ast.Name):
            pivot_source = node.func.value.id
        if pivot_source not in filters:
            continue
        axis = next((_literal_string(item.value) for item in node.keywords if item.arg == "columns"), None)
        site = filters[pivot_source]
        if axis and axis.casefold() == str(site["axis"]).casefold():
            sites.append(site)
    return sites


def _detect_unrequested_pivot_axis_whitelist_filter(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    sites = _find_unrequested_pivot_axis_filter_sites(code, task_objective)
    if not sites:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_pivot_axis_whitelist_filter",
            severity="warning",
            message="The script filters the pivot axis through a reference-list whitelist that the public pivot rule never requests.",
            evidence=json.dumps({"sites": sites}, ensure_ascii=False),
            recommendation="Pivot all observed categories from the current result. Apply a whitelist only when the public task explicitly limits the pivot categories.",
        )
    ]


def _patch_unrequested_pivot_axis_whitelist_filter(code: str, evidence: str) -> str:
    try:
        sites = json.loads(evidence).get("sites", [])
    except Exception:
        return code
    lines = code.splitlines(keepends=True)
    for site in sorted(sites, key=lambda item: int(item.get("start_line", 0)), reverse=True):
        start = int(site.get("start_line", 0))
        end = int(site.get("end_line", start))
        target = str(site.get("target") or "")
        source = str(site.get("source") or "")
        if start <= 0 or end < start or end > len(lines) or not target or not source:
            continue
        indent = re.match(r"^[ \t]*", lines[start - 1]).group(0)
        lines[start - 1 : end] = [f"{indent}{target} = {source}.copy()\n"]
    return "".join(lines)


def _public_preserved_sequential_sort_specs(task_objective: str) -> list[dict[str, object]]:
    specs: list[dict[str, object]] = []
    previous: dict[str, object] | None = None
    for sentence in re.split(r"[\n;]+", task_objective or ""):
        match = re.search(
            r"\bsort\b[^.\n]{0,180}?\bby\s+(?:the\s+)?"
            r"(?P<field>[A-Za-z_][A-Za-z0-9_.]*)(?:\s+field)?\s+"
            r"(?:in\s+)?(?P<direction>ascending|descending)",
            sentence,
            flags=re.IGNORECASE,
        )
        if not match:
            continue
        current = {
            "field": match.group("field"),
            "ascending": match.group("direction").casefold() == "ascending",
        }
        if previous and re.search(r"\b(?:maintain|maintaining|preserve|preserving|keeping)\b", sentence, re.IGNORECASE):
            specs.append(
                {
                    "prior_field": previous["field"],
                    "prior_ascending": previous["ascending"],
                    "current_field": current["field"],
                    "current_ascending": current["ascending"],
                }
            )
        previous = current
    return specs


def _find_reversed_preserved_sequential_sort_calls(code: str, task_objective: str) -> list[dict[str, str]]:
    specs = _public_preserved_sequential_sort_specs(task_objective)
    if not specs:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    matches: list[dict[str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "sort_values":
            continue
        by_node = next((item.value for item in node.keywords if item.arg == "by"), None)
        ascending_node = next((item.value for item in node.keywords if item.arg == "ascending"), None)
        if any(item.arg not in {"by", "ascending", "kind"} for item in node.keywords if item.arg is not None):
            continue
        if not isinstance(by_node, (ast.List, ast.Tuple)) or not isinstance(ascending_node, (ast.List, ast.Tuple)):
            continue
        keys = [_literal_string(item) for item in by_node.elts]
        directions = [item.value if isinstance(item, ast.Constant) and isinstance(item.value, bool) else None for item in ascending_node.elts]
        if len(keys) < 2 or len(directions) < 2:
            continue
        for spec in specs:
            if [str(item).casefold() for item in keys[:2]] != [
                str(spec["prior_field"]).casefold(),
                str(spec["current_field"]).casefold(),
            ]:
                continue
            if directions[:2] != [bool(spec["prior_ascending"]), bool(spec["current_ascending"])]:
                continue
            old_call = ast.get_source_segment(code, node)
            receiver = ast.get_source_segment(code, node.func.value)
            if not old_call or not receiver:
                continue
            new_call = (
                f"{receiver}.sort_values("
                f"by={[spec['prior_field']]!r}, ascending={[bool(spec['prior_ascending'])]!r})"
                f".sort_values("
                f"by={[spec['current_field']]!r}, ascending={[bool(spec['current_ascending'])]!r}, "
                "kind='stable')"
            )
            if new_call != old_call:
                matches.append({"old_call": old_call, "new_call": new_call})
            break
    return matches


def _detect_preserved_sequential_sort_keys_reversed(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    matches = _find_reversed_preserved_sequential_sort_calls(code, task_objective)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="preserved_sequential_sort_keys_reversed",
            severity="warning",
            message="A later public sort that preserves a previous sort is encoded with the old key as the primary key.",
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Make the later sort field primary and retain the earlier field as the tie-order key, using a stable sort.",
        )
    ]


def _detect_count_pivot_missing_zero_fill(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task = task_objective or ""
    pivot_requested = bool(
        re.search(r"\bpivot\b", task, re.IGNORECASE)
        or re.search(
            r"\brow\s+dimension\b[^.\n]{0,160}\bcolumn\s+dimension\b",
            task,
            re.IGNORECASE,
        )
    )
    if not pivot_requested or not re.search(r"\b(?:count|record\s+count)\b", task, re.IGNORECASE):
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    literal_names: dict[str, str] = {}
    for assignment in ast.walk(tree):
        if not isinstance(assignment, ast.Assign) or len(assignment.targets) != 1:
            continue
        target = assignment.targets[0]
        value = _literal_string(assignment.value)
        if isinstance(target, ast.Name) and value:
            literal_names[target.id] = value
    replacements: list[dict[str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "pivot_table":
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        if "fill_value" in keywords:
            continue
        value_node = keywords.get("values")
        value_name = _literal_string(value_node)
        if not value_name and isinstance(value_node, ast.Name):
            value_name = literal_names.get(value_node.id)
        if not value_name or not re.search(
            r"(?:^|_)(?:count|record)(?:_|$)", value_name, re.IGNORECASE
        ):
            continue
        old_call = ast.get_source_segment(code, node)
        if not old_call or not old_call.rstrip().endswith(")"):
            continue
        stripped = old_call.rstrip()
        new_call = stripped[:-1] + ", fill_value=0)" + old_call[len(stripped) :]
        replacements.append({"old_call": old_call, "new_call": new_call, "value": value_name})
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="count_pivot_missing_zero_fill",
            severity="warning",
            message="A count-valued pivot leaves absent category combinations as missing values.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Use fill_value=0 inside a count-valued pivot so absent combinations represent zero records.",
        )
    ]


def _patch_count_pivot_missing_zero_fill(code: str, evidence: str) -> str:
    try:
        replacements = json.loads(evidence).get("replacements", [])
    except Exception:
        return code
    patched = code
    for item in replacements:
        old_call = str(item.get("old_call") or "")
        new_call = str(item.get("new_call") or "")
        if old_call and new_call:
            patched = patched.replace(old_call, new_call, 1)
    return patched


def _patch_preserved_sequential_sort_keys_reversed(code: str, evidence: str) -> str:
    try:
        matches = json.loads(evidence).get("matches", [])
    except Exception:
        return code
    patched = code
    for match in matches:
        old_call = str(match.get("old_call") or "")
        new_call = str(match.get("new_call") or "")
        if old_call and new_call:
            patched = patched.replace(old_call, new_call, 1)
    return patched


def review_generated_script(
    script_path: str | Path,
    *,
    raw_paths: list[str | Path] | None = None,
    task_objective: str = "",
    patched_script_path: str | Path | None = None,
) -> CodeHygieneReport:
    script_path = Path(script_path)
    original_code = script_path.read_text(encoding="utf-8")
    code = original_code
    report = CodeHygieneReport(original_sha256=_sha256_text(original_code), patched_sha256=_sha256_text(original_code))
    issues: list[CodeHygieneIssue] = []
    issues.extend(_detect_invalid_openpyxl_styles_copy_import(code))
    fenced_issues = _detect_markdown_fenced_python_script(code)
    issues.extend(fenced_issues)
    if fenced_issues:
        code = _patch_markdown_fenced_python_script(code)
    issues.extend(_detect_literal_escaped_newlines(code))
    issues.extend(_detect_escaped_quote_tokens_in_script(code))
    issues.extend(_detect_public_new_literal_case_mismatch(code, task_objective))
    issues.extend(_detect_workbook_interval_lookup_skips_blank_upper_bound(code, task_objective))
    issues.extend(_detect_malformed_rename_columns_missing_brace(code))
    issues.extend(_detect_malformed_pd_concat_list_missing_bracket(code))
    issues.extend(_detect_malformed_merge_keyword_self_alias(code))
    issues.extend(_detect_empty_string_path_split_or_replace(code))
    issues.extend(_detect_openpyxl_alignment_reading_order_keyword(code))
    issues.extend(_detect_forward_slash_basename_for_cli_input(code))
    issues.extend(_detect_generated_workbook_self_assertions(code))
    issues.extend(_detect_argparse_nargs_plus_missing_quotes(code))
    issues.extend(_detect_openpyxl_font_optional_attr_missing(code))
    issues.extend(_detect_openpyxl_style_proxy_self_assignment(code))
    issues.extend(_detect_excel_formula_format_row_brace_collision(code))
    issues.extend(_detect_workbook_excel_letters_accessed_as_ordinal_headers(code, task_objective))
    issues.extend(_detect_openpyxl_merged_cell_value_write(code))
    issues.extend(_detect_current_frame_set_none_before_later_use(code))
    issues.extend(_detect_invalid_merge_placeholder_before_rebuild(code))
    issues.extend(_detect_overwritten_invalid_merge_before_rebuild(code))
    issues.extend(_detect_pandas_method_missing_dot_after_subscript(code))
    issues.extend(_detect_duplicate_helper_key_in_payload_list(code))
    issues.extend(_detect_inline_right_payload_excludes_merge_keys(code))
    issues.extend(_detect_drop_before_rename_source_column(code))
    issues.extend(_detect_aggregation_output_columns_missing_stat_suffix(code, task_objective))
    issues.extend(_detect_unrequested_percent_strip_before_non_numeric_zero(code, task_objective))
    issues.extend(_detect_unrequested_groupby_sort_false_for_public_pivot_summary(code, task_objective))
    if is_hygiene_memory_rule_enabled("string_array_where_with_mapped_nonstring_fill"):
        issues.extend(_detect_string_array_where_with_mapped_nonstring_fill(code))
    issues.extend(_detect_escaped_regex_tokens(code))
    issues.extend(_detect_right_payload_missing_join_keys(code))
    issues.extend(_detect_right_payload_alias_drops_later_merge_key(code))
    issues.extend(_detect_generic_key_helper_on_missing_columns(code, raw_paths))
    issues.extend(_detect_anchor_key_overwrite_risk(code))
    issues.extend(_detect_outlier_stat_includes_anomalies(code, task_objective))
    issues.extend(_detect_nonpositive_anomaly_mean_includes_anomalies(code, task_objective))
    issues.extend(_detect_split_source_column_retained(code, task_objective))
    issues.extend(_detect_unrequested_stable_sort_kind(code, task_objective))
    issues.extend(_detect_leading_stable_sort_before_preserved_prior_sort(code, task_objective))
    issues.extend(_detect_missing_stable_sort_for_preserved_prior_sort(code, task_objective))
    issues.extend(_detect_preserved_sequential_sort_keys_reversed(code, task_objective))
    issues.extend(_detect_count_pivot_missing_zero_fill(code, task_objective))
    issues.extend(_detect_literal_mapping_helper_strips_unmatched_values(code, task_objective))
    issues.extend(_detect_unrequested_population_zscore_ddof(code, task_objective))
    issues.extend(_detect_pivot_index_name_dropped_before_downstream_key_use(code))
    issues.extend(_detect_groupby_first_representative_for_required_output_key(code, task_objective))
    issues.extend(_detect_overstrict_missing_threshold_lookup_assertion(code, task_objective))
    issues.extend(_detect_cross_dataframe_groupby_transform_assignment(code))
    issues.extend(_detect_dataframe_split_result_unpacked_as_series(code))
    issues.extend(_detect_split_expand_second_column_without_padding(code, task_objective))
    issues.extend(_detect_unrequested_statistic_integer_narrowing(code, task_objective))
    issues.extend(_detect_last_first_name_split_order_reversed(code, task_objective))
    issues.extend(_detect_split_identifier_numeric_cast_before_sort(code, task_objective))
    issues.extend(_detect_vector_transform_scalar_apply_rounding(code, task_objective))
    issues.extend(_detect_pivot_alphabetical_sort_moves_row_index(code, task_objective))
    issues.extend(_detect_unrequested_pivot_axis_whitelist_filter(code, task_objective))
    issues.extend(_detect_split_replacement_final_projection_order(code, task_objective, raw_paths))
    issues.extend(_detect_categorical_range_upper_bound_excluded(code, task_objective))
    issues.extend(_detect_categorical_partition_pd_cut_mixed_closure(code, task_objective))
    issues.extend(_detect_left_payload_merge_without_right_projection(code, task_objective))
    issues.extend(_detect_named_payload_join_uses_whole_right_frame(code, task_objective))
    issues.extend(_detect_named_payload_join_reads_payload_from_left_projection(code, task_objective))
    issues.extend(_detect_paired_default_fields_use_separate_missing_masks(code, task_objective))
    issues.extend(_detect_deprecated_to_datetime_infer_datetime_format(code))
    issues.extend(_detect_concat_readds_existing_columns(code))
    issues.extend(_detect_later_anchor_missing_earlier_source_columns(code, raw_paths))
    issues.extend(_detect_masked_float_assignment_requires_dtype_upcast(code))
    issues.extend(_detect_reversed_public_source_merge_order(code, raw_paths))
    issues.extend(_detect_mapping_merge_helper_column_leak(code))
    issues.extend(_detect_nonunique_duplicate_payload_merge(code, raw_paths))
    issues.extend(_detect_categorical_unknown_missing_values_not_filled(code, task_objective))
    issues.extend(_detect_custom_rank_sort_ascending_for_descending_task(code, task_objective))
    issues.extend(_detect_concat_without_unique_columns_guard(code))
    issues.extend(_detect_raw_input_merge_without_overlap_projection(code, raw_paths))
    issues.extend(_detect_merge_on_right_payload_key(code, raw_paths))
    if is_hygiene_memory_rule_enabled("mapping_merge_on_left_key_missing_from_right"):
        issues.extend(_detect_mapping_merge_on_left_key_missing_from_right(code, raw_paths))
    if is_hygiene_memory_rule_enabled("public_composite_entity_match_full_key"):
        issues.extend(_detect_public_composite_entity_match_single_key(code, task_objective, raw_paths))
    if is_hygiene_memory_rule_enabled("public_entity_match_inner_join_default"):
        issues.extend(_detect_public_entity_match_left_join(code, task_objective))
    if is_hygiene_memory_rule_enabled("groupby_count_preserve_later_columns"):
        issues.extend(_detect_groupby_count_drops_later_sort_columns(code, task_objective))
        issues.extend(_detect_groupby_transform_count_keeps_detail_rows(code, task_objective))
        issues.extend(_detect_append_groupby_agg_drops_payload_columns(code, task_objective))
    issues.extend(_detect_payload_column_add_inner_join(code, task_objective))
    issues.extend(_detect_inner_merge_loses_left_rows_under_left_retention_language(code, task_objective))
    issues.extend(_detect_strict_mapping_transform_passthrough(code, task_objective))
    if is_hygiene_memory_rule_enabled("mapping_payload_join_uses_source_key_after_transform"):
        issues.extend(_detect_mapping_payload_join_uses_source_key_after_transform(code))
    issues.extend(_detect_column_position_swap_reorders_columns_only(code, task_objective))
    issues.extend(_detect_zero_based_public_ordinal_column_swap(code, task_objective))
    issues.extend(_detect_categorical_groupby_includes_unobserved_combinations(code, task_objective))
    issues.extend(_detect_literal_empty_string_fillna_conflation(code, task_objective))
    issues.extend(_detect_formatted_series_concat_missing_literals(code, task_objective))
    issues.extend(_detect_fixed_decimal_string_double_rounding(code, task_objective))
    issues.extend(_detect_merge_suffix_reference_on_unsuffixed_columns(code, raw_paths))
    issues.extend(_detect_merge_overlap_base_reference_after_suffixing(code, raw_paths))
    if is_hygiene_memory_rule_enabled("merge_overlap_payload_used_as_unsuffixed_later_key"):
        issues.extend(_detect_merge_overlap_payload_used_as_unsuffixed_later_key(code, raw_paths))
    if is_hygiene_memory_rule_enabled("multi_metric_groupby_pivot_drops_non_pivot_metrics"):
        issues.extend(_detect_multi_metric_groupby_pivot_drops_non_pivot_metrics(code, task_objective, raw_paths))
    issues.extend(_detect_overstrict_entity_preserving_row_count_assertion(code, task_objective))
    issues.extend(_detect_left_join_right_dedup_without_public_contract(code, task_objective))
    issues.extend(_detect_pandas_index_aligned_sort_self_check(code))
    issues.extend(_detect_missing_sort_before_monotonic_assertion(code, task_objective))
    issues.extend(_detect_missing_isin_filter_parenthesis(code))
    issues.extend(_detect_pandas_chained_fillna_inplace(code))

    patched = _apply_safe_patches(original_code, issues)
    report.issues = issues
    if patched != original_code:
        target = Path(patched_script_path) if patched_script_path else script_path.with_name(script_path.stem + ".hygiene_patched.py")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(patched, encoding="utf-8", newline="\n")
        report.patched = True
        report.patched_script_path = str(target)
        report.patched_sha256 = _sha256_text(patched)
    report.valid = not report.unresolved_blocking_issues
    return report
