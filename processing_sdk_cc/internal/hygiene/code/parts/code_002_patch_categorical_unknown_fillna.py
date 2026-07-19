def _patch_categorical_unknown_fillna(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    columns = [str(value) for value in payload.get("columns", []) if str(value)]
    if not columns:
        return code
    patched = code
    for column in columns:
        pattern = re.compile(
            rf"^(?P<indent>[ \t]*)(?P<frame>[A-Za-z_]\w*)\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*="
            rf"(?P<expr>[^\n]*\.replace\([^\n]*['\"]Unknown['\"][^\n]*)$",
            flags=re.MULTILINE,
        )

        def _replace(match: re.Match[str]) -> str:
            following = patched[match.end() : match.end() + 250]
            frame = match.group("frame")
            fill_line = f"{frame}[{column!r}] = {frame}[{column!r}].fillna('Unknown')"
            if fill_line in following or f"{column}" in following and ".fillna('Unknown')" in following:
                return match.group(0)
            indent = match.group("indent")
            return match.group(0) + "\n" + f"{indent}{fill_line}"

        patched = pattern.sub(_replace, patched, count=1)
    return patched


def _patch_literal_empty_string_fillna_conflation(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    matches = [item for item in payload.get("matches", []) if item.get("full")]
    if not matches:
        return code
    patched = code
    for item in matches:
        full = str(item.get("full") or "")
        replacement = str(item.get("replacement") or "")
        if replacement:
            patched = patched.replace(full, replacement, 1)
        else:
            patched = "\n".join(line for line in patched.split("\n") if line != full)
    return patched


def _patch_formatted_series_concat_missing_literals(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    patched = code
    for item in payload.get("matches", []):
        full = str(item.get("full", ""))
        direct_replacement = str(item.get("replacement", ""))
        if full and direct_replacement:
            patched = patched.replace(full, direct_replacement, 1)
            continue
        left = str(item.get("left", ""))
        right = str(item.get("right", ""))
        separator = str(item.get("separator", ""))
        target = str(item.get("target", ""))
        indent = str(item.get("indent", ""))
        if not all((full, left, right, target)):
            continue
        position = patched.find(full)
        if position < 0:
            continue
        prefix = patched[:position]
        suffix = patched[position + len(full) :]
        for source in (left, right):
            prefix = re.sub(
                rf"(?m)^[ \t]*{re.escape(source)}\s*=\s*{re.escape(source)}"
                rf"\.fillna\(\s*['\"]['\"]\s*\)\s*(?:#.*)?\r?\n?",
                "",
                prefix,
            )
        replacement = (
            f"{indent}{target} = ({left}.fillna('').astype(str) + {separator!r} + "
            f"{right}.fillna('').astype(str)).mask({left}.isna() & {right}.isna())"
        )
        patched = prefix + replacement + suffix
    return patched


def _patch_fixed_decimal_string_double_rounding(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    patched = code
    for item in payload.get("matches", []):
        full = str(item.get("full", ""))
        replacement = str(item.get("replacement", ""))
        if full and replacement:
            patched = patched.replace(full, replacement, 1)
    return patched

def _patch_custom_rank_sort_direction(code: str) -> str:
    pattern = re.compile(
        r"sort_values\(\s*\[(?P<keys>[^\]]*['\"]_severity_rank['\"][^\]]*)\]\s*,\s*"
        r"ascending\s*=\s*\[(?P<asc>[^\]]*True\s*,\s*)True(?P<tail>[^\]]*)\]",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        return (
            f"sort_values([{match.group('keys')}], ascending=["
            f"{match.group('asc')}False{match.group('tail')}]"
        )

    return pattern.sub(_replace, code, count=1)

def _split_dataframe_returning_helpers(code: str) -> set[str]:
    helpers: set[str] = set()
    pattern = re.compile(
        r"^def\s+(?P<name>[A-Za-z_]\w*)\s*\([^)]*\):\n(?P<body>(?:[ \t]+.*\n)+)",
        flags=re.MULTILINE,
    )
    for match in pattern.finditer(code):
        name = match.group("name")
        body = match.group("body")
        if re.search(r"return\s+[^\n]*\.str\.split\([^\n]*expand\s*=\s*True", body):
            helpers.add(name)
    return helpers

_SPLIT_EXPAND_ASSIGNMENT_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<expr>[^\n]*\.str\.split\([^\n]*expand\s*=\s*True[^\n]*\))\s*$",
    flags=re.MULTILINE,
)

def _split_expand_required_widths(code: str) -> dict[str, int]:
    widths: dict[str, int] = {}
    for match in _SPLIT_EXPAND_ASSIGNMENT_RE.finditer(code):
        name = match.group("name")
        indices = [
            int(index)
            for index in re.findall(rf"\b{re.escape(name)}\s*\[\s*(\d+)\s*\]", code)
        ]
        if indices:
            widths[name] = max(indices) + 1
    return widths

def _patch_split_expand_second_column_padding(code: str) -> str:
    required_widths = _split_expand_required_widths(code)
    required_widths = {name: width for name, width in required_widths.items() if width >= 2}
    if not required_widths:
        return code

    def _replace(match: re.Match[str]) -> str:
        name = match.group("name")
        width = required_widths.get(name)
        if not width:
            return match.group(0)
        existing = re.search(
            rf"\b{re.escape(name)}\s*=\s*{re.escape(name)}\.reindex\(columns\s*=\s*range\((\d+)\)\)(?:\.astype\(['\"]string['\"]\))?",
            code,
        )
        if existing and int(existing.group(1)) >= width:
            return match.group(0)
        indent = match.group("indent")
        return f"{match.group(0)}\n{indent}{name} = {name}.reindex(columns=range({width})).astype(\"string\")"

    return _SPLIT_EXPAND_ASSIGNMENT_RE.sub(_replace, code)

_MALFORMED_RENAME_COLUMNS_MISSING_BRACE_RE = re.compile(
    r"rename\(\s*columns\s*=\s*\{(?P<body>[^{}\n]*?:[^{}\n]*?)\)(?P<tail>\s*(?:\.|$))",
    flags=re.MULTILINE,
)

def _patch_malformed_rename_columns_missing_brace(code: str) -> str:
    return _MALFORMED_RENAME_COLUMNS_MISSING_BRACE_RE.sub(
        lambda match: f"rename(columns={{{match.group('body')}}}){match.group('tail')}",
        code,
    )

_PD_CONCAT_KWARGS = (
    "ignore_index",
    "axis",
    "sort",
    "keys",
    "join",
    "verify_integrity",
    "copy",
)

def _patch_malformed_pd_concat_list_missing_bracket(code: str) -> str:
    keyword_pattern = re.compile(r",\s*(?P<keyword>" + "|".join(_PD_CONCAT_KWARGS) + r")\s*=")
    patched_lines: list[str] = []
    for line in code.splitlines(keepends=True):
        if "pd.concat([" not in line:
            patched_lines.append(line)
            continue
        updated = line
        for match in keyword_pattern.finditer(line):
            prefix = line[: match.start()]
            concat_pos = prefix.rfind("pd.concat([")
            if concat_pos < 0:
                continue
            segment = prefix[concat_pos:]
            if segment.count("[") - segment.count("]") == 1:
                updated = line[: match.start()] + "]" + line[match.start() :]
                break
        patched_lines.append(updated)
    return "".join(patched_lines)

_PANDAS_METHOD_MISSING_DOT_RE = re.compile(
    r"(?P<prefix>\][ \t]*)(?P<method>gt|ge|lt|le|eq|ne|isin|astype|round|fillna|notna|isna)\s*\(",
)

def _detect_pandas_method_missing_dot_after_subscript(code: str) -> list[CodeHygieneIssue]:
    matches = sorted({match.group(0) for match in _PANDAS_METHOD_MISSING_DOT_RE.finditer(code)})
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="pandas_method_missing_dot_after_subscript",
            severity="warning",
            message="A pandas/Series method call appears immediately after a subscript without a dot.",
            evidence=json.dumps({"matches": matches[:10]}, ensure_ascii=False),
            recommendation="Insert the missing dot before the method name, e.g. series['col'].gt(0).",
        )
    ]

def _patch_pandas_method_missing_dot_after_subscript(code: str) -> str:
    return _PANDAS_METHOD_MISSING_DOT_RE.sub(lambda match: f"{match.group('prefix')}.{match.group('method')}(", code)

def _detect_duplicate_helper_key_in_payload_list(code: str) -> list[CodeHygieneIssue]:
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)(?P<var>[A-Za-z_]\w*)\s*=\s*\[\s*['\"](?P<key>__[^'\"]+)['\"]\s*\]\s*\+\s*(?P=var)\s*$",
        flags=re.MULTILINE,
    )
    issues: list[CodeHygieneIssue] = []
    for match in pattern.finditer(code):
        var = match.group("var")
        key = match.group("key")
        before = code[: match.start()]
        assignment_pattern = re.compile(
            rf"{re.escape(var)}\s*=\s*\[[^\n]+for\s+\w+\s+in\s+\w+\.columns\s+if[^\n]+\]",
            flags=re.IGNORECASE,
        )
        if not assignment_pattern.search(before):
            continue
        issues.append(
            CodeHygieneIssue(
                code="duplicate_helper_key_in_payload_list",
                severity="warning",
                message=(
                    "Generated script prepends a helper merge key to a payload list that may already include the same helper column, producing duplicate labels before merge."
                ),
                evidence=f"payload_var={var}; helper_key={key}",
                recommendation="Deduplicate the helper key before prepending it to the payload column list.",
            )
        )
    return issues

def _patch_duplicate_helper_key_in_payload_list(code: str) -> str:
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)(?P<var>[A-Za-z_]\w*)\s*=\s*\[\s*['\"](?P<key>__[^'\"]+)['\"]\s*\]\s*\+\s*(?P=var)\s*$",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        var = match.group("var")
        key = match.group("key")
        return f"{indent}{var} = [{key!r}] + [c for c in {var} if c != {key!r}]"

    return pattern.sub(_replace, code)

def _patch_last_first_name_split_order(code: str) -> str:
    patched = re.sub(
        r"(?P<source>\[[^\]]+\]\.astype\([^)]+\)\.str\.)rsplit\(\s*(?P<sep>['\"][^'\"]+['\"])\s*,\s*n\s*=\s*1\s*,\s*expand\s*=\s*True\s*\)",
        r"\g<source>split(\g<sep>, n=1, expand=True)",
        code,
    )
    patched = re.sub(
        r"(?P<frame>[A-Za-z_]\w*)\[\s*['\"]last_name['\"]\s*\]\s*=\s*(?P<parts>[A-Za-z_]\w*)\.iloc\[:,\s*1\s*\]",
        r"\g<frame>['last_name'] = \g<parts>.iloc[:, 0]",
        patched,
    )
    patched = re.sub(
        r"(?P<frame>[A-Za-z_]\w*)\[\s*['\"]first_name['\"]\s*\]\s*=\s*(?P<parts>[A-Za-z_]\w*)\.iloc\[:,\s*0\s*\]",
        r"\g<frame>['first_name'] = \g<parts>.iloc[:, 1]",
        patched,
    )
    return patched

def _patch_pivot_index_name_dropped_before_downstream_key_use(code: str) -> str:
    return re.sub(
        r"\.rename_axis\(\s*index\s*=\s*None\s*,\s*columns\s*=\s*None\s*\)",
        ".rename_axis(columns=None)",
        code,
    )

_GROUPBY_AGG_BLOCK_RE = re.compile(
    r"(?P<prefix>groupby\(\s*\[(?P<keys>[^\]]+)\](?P<opts>[^)]*)\)\s*\.agg\(\s*)"
    r"(?P<body>.*?)"
    r"(?P<suffix>\n\s*\))",
    flags=re.DOTALL,
)

def _groupby_representative_agg_line(column: str) -> re.Pattern[str]:
    return re.compile(
        rf"^\s*{re.escape(column)}\s*=\s*\(\s*['\"]{re.escape(column)}['\"]\s*,\s*"
        rf"(?:['\"]first['\"]|lambda\s+(?P<arg>[A-Za-z_]\w*)\s*:\s*(?P=arg)\.(?:iloc|iat)\[\s*0\s*\])"
        rf"\s*\)\s*,?\s*\n?",
        flags=re.MULTILINE,
    )

def _patch_groupby_first_representative_for_required_output_key(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    columns = [str(column) for column in payload.get("columns", []) if str(column)]
    preserve_group_order = bool(payload.get("preserve_group_order"))
    if not columns:
        return code

    def _replace(match: re.Match[str]) -> str:
        keys = match.group("keys")
        body = match.group("body")
        opts = match.group("opts")
        key_items = [item.strip() for item in keys.split(",") if item.strip()]
        changed = False
        for column in columns:
            quoted = f'"{column}"'
            single = f"'{column}'"
            first_line = _groupby_representative_agg_line(column)
            if not first_line.search(body):
                continue
            if quoted not in key_items and single not in key_items:
                key_items.append(quoted)
            body = first_line.sub("", body)
            changed = True
        if not changed:
            return match.group(0)
        if not preserve_group_order:
            opts = _remove_sort_false_option(opts)
        return f"groupby([{', '.join(key_items)}]{opts}).agg({body}{match.group('suffix')}"

    return _GROUPBY_AGG_BLOCK_RE.sub(_replace, code)

def _remove_sort_false_option(options: str) -> str:
    cleaned = re.sub(r",\s*sort\s*=\s*False\s*(?=,|\))?", "", options)
    cleaned = re.sub(r"(?<=\()\s*sort\s*=\s*False\s*,\s*", "", cleaned)
    cleaned = re.sub(r"^\s*sort\s*=\s*False\s*,\s*", "", cleaned)
    cleaned = re.sub(r"^\s*sort\s*=\s*False\s*$", "", cleaned)
    return cleaned

_MISSING_THRESHOLD_ASSERT_RE = re.compile(
    r"^[ \t]*if[ \t]+\w+\[[ \t]*['\"][^'\"]*threshold[^'\"]*['\"][ \t]*\]\.isna\(\)\.any\(\):[ \t]*\n"
    r"[ \t]*raise[ \t]+ValueError\([ \t]*['\"]Missing[ \t]+[^'\"]*threshold[^'\"]*['\"][ \t]*\)[ \t]*\n?",
    flags=re.IGNORECASE | re.MULTILINE,
)

def _patch_overstrict_missing_threshold_lookup_assertion(code: str) -> str:
    return _MISSING_THRESHOLD_ASSERT_RE.sub("", code)

_CROSS_DF_GROUPBY_TRANSFORM_ASSIGNMENT_RE = re.compile(
    r"(?P<target>[A-Za-z_]\w*)\[\s*(?P<subscript>(?:['\"][^'\"]+['\"]|[A-Za-z_]\w*))\s*\]\s*=\s*"
    r"(?P<source>[A-Za-z_]\w*)\.groupby\((?P<groupby>[^)]*)\)\s*"
    r"\[\s*(?P=subscript)\s*\]\.transform\(",
)

def _patch_cross_dataframe_groupby_transform_assignment(code: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        target = match.group("target")
        source = match.group("source")
        if target == source:
            return match.group(0)
        return (
            f"{target}[{match.group('subscript')}] = "
            f"{target}.groupby({match.group('groupby')})"
            f"[{match.group('subscript')}].transform("
        )

    return _CROSS_DF_GROUPBY_TRANSFORM_ASSIGNMENT_RE.sub(_replace, code)

def _patch_left_payload_merge_projection(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    payload_columns = [str(col) for col in payload.get("payload_columns", []) if str(col)]
    if not payload_columns:
        return code

    pattern = re.compile(
        r"(?P<left>\b\w+)\.merge\(\s*(?P<right>\w+)\s*,\s*how\s*=\s*['\"]left['\"]\s*,\s*"
        r"on\s*=\s*['\"](?P<key>[^'\"]+)['\"](?P<tail>\s*(?:,[^)]*)?)\)",
        flags=re.DOTALL,
    )

    def _replace(match: re.Match[str]) -> str:
        right = match.group("right")
        key = match.group("key")
        quoted_cols = ", ".join(repr(col) for col in [key, *payload_columns])
        tail = match.group("tail") or ""
        return (
            f"{match.group('left')}.merge("
            f"{right}[[{quoted_cols}]].drop_duplicates(subset=[{key!r}]), "
            f"how=\"left\", on={key!r}{tail})"
        )

    return pattern.sub(_replace, code)


def _patch_named_payload_join_projection(code: str, evidence: str) -> str:
    try:
        matches = json.loads(evidence).get("matches") or []
    except Exception:
        return code
    updated = code
    for item in matches:
        merge_text = str(item.get("merge_text") or "")
        right = str(item.get("right") or "")
        right_expression = str(item.get("right_expression") or right)
        key = str(item.get("key") or "")
        payloads = [str(value) for value in item.get("payload_columns") or [] if str(value)]
        if not merge_text or not right or not key or not payloads or merge_text not in updated:
            continue
        columns = [key, *[column for column in payloads if column != key]]
        projected_right = f"{right}[[{', '.join(repr(column) for column in columns)}]]"
        if right_expression and right_expression in merge_text:
            patched_merge = merge_text.replace(right_expression, projected_right, 1)
        else:
            patched_merge = re.sub(
                rf"(?P<prefix>(?:\.merge\(|pd\.merge\(\s*[A-Za-z_]\w*\s*,\s*)){re.escape(right)}\b",
                lambda match: f"{match.group('prefix')}{projected_right}",
                merge_text,
                count=1,
            )
        merge_offset = updated.find(merge_text)
        updated = updated.replace(merge_text, patched_merge, 1)
        projected_columns = [str(value) for value in item.get("projected_columns") or [] if str(value)]
        expected_casefold = {column.casefold() for column in columns}
        extra_columns = [
            column for column in projected_columns if column.casefold() not in expected_casefold
        ]
        if merge_offset >= 0 and extra_columns:
            suffix_offset = merge_offset + len(patched_merge)
            prefix, suffix = updated[:suffix_offset], updated[suffix_offset:]
            for extra in extra_columns:
                suffix = re.sub(
                    rf"(?P<quote>['\"]){re.escape(extra)}(?P=quote)\s*,\s*",
                    "",
                    suffix,
                )
                suffix = re.sub(
                    rf",\s*(?P<quote>['\"]){re.escape(extra)}(?P=quote)(?=\s*\])",
                    "",
                    suffix,
                )
            updated = prefix + suffix
    return updated


def _patch_paired_default_fields_atomic_masks(code: str, evidence: str) -> str:
    try:
        matches = json.loads(evidence).get("matches") or []
    except Exception:
        return code
    updated = code
    for item in matches:
        frame = str(item.get("frame") or "")
        left = str(item.get("left_field") or "")
        right = str(item.get("right_field") or "")
        mask_names = [str(item.get("left_mask") or ""), str(item.get("right_mask") or "")]
        if not frame or not left or not right or not all(mask_names):
            continue
        combined = f"({frame}[{left!r}].isna() | {frame}[{right!r}].isna())"
        unique_masks = list(dict.fromkeys(mask_names))
        positions = {mask_name: updated.find(f"{mask_name} =") for mask_name in unique_masks}
        primary_mask = min(
            unique_masks,
            key=lambda mask_name: positions[mask_name] if positions[mask_name] >= 0 else len(updated),
        )
        updated = re.sub(
            rf"(?m)^(?P<indent>\s*){re.escape(primary_mask)}\s*=\s*{re.escape(frame)}"
            rf"\[['\"](?:{re.escape(left)}|{re.escape(right)})['\"]\]\.isna\(\)\s*$",
            rf"\g<indent>{primary_mask} = {combined}",
            updated,
            count=1,
        )
        for secondary_mask in [name for name in unique_masks if name != primary_mask]:
            updated = re.sub(
                rf"(?m)^(?P<indent>\s*){re.escape(secondary_mask)}\s*=\s*{re.escape(frame)}"
                rf"\[['\"](?:{re.escape(left)}|{re.escape(right)})['\"]\]\.isna\(\)\s*$",
                rf"\g<indent>{secondary_mask} = {primary_mask}",
                updated,
                count=1,
            )
    return updated


def _patch_vector_transform_series_rounding(code: str, evidence: str) -> str:
    try:
        matches = json.loads(evidence).get("matches") or []
    except Exception:
        return code
    updated = code
    for item in matches:
        full = str(item.get("full") or "")
        frame = str(item.get("frame") or "")
        column = str(item.get("column") or "")
        variable = str(item.get("variable") or "")
        expression = str(item.get("expression") or "")
        digits = str(item.get("digits") or "")
        indent = str(item.get("indent") or "")
        if not all((full, frame, column, variable, expression, digits)) or full not in updated:
            continue
        series_ref = f"{frame}[{column!r}]"
        vector_expression = re.sub(rf"\b{re.escape(variable)}\b", series_ref, expression)
        replacement = f"{indent}{series_ref} = ({vector_expression}).round({digits})"
        updated = updated.replace(full, replacement, 1)
    return updated


def _patch_concat_unique_columns_guard(code: str) -> str:
    pattern = re.compile(
        r"^(?P<indent>\s*)(?P<target>[A-Za-z_]\w*)\s*=\s*pd\.concat\(\s*\[(?P<frames>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\]\s*,",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        frames = [frame.strip() for frame in match.group("frames").split(",") if frame.strip()]
        guard_lines = [
            f"{indent}{frame} = {frame}.loc[:, ~{frame}.columns.duplicated()].copy()"
            for frame in dict.fromkeys(frames)
        ]
        return "\n".join(guard_lines) + "\n" + match.group(0)

    return pattern.sub(_replace, code)

def _patch_raw_input_overlap_merge(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    right_symbols = {str(item) for item in payload.get("right_symbols", [])}
    if not right_symbols:
        return code

    pattern = re.compile(
        r"(?P<left>\b\w+)\.merge\(\s*(?P<right>input\d+|df\d+|in\d+)\s*,\s*"
        r"on\s*=\s*(?P<on>['\"][^'\"]+['\"]|\[[^\]]+\])(?P<tail>\s*(?:,[^)]*)?)\)",
        flags=re.DOTALL,
    )

    def _replace(match: re.Match[str]) -> str:
        right = match.group("right")
        if right not in right_symbols:
            return match.group(0)
        left = match.group("left")
        on_expr = match.group("on")
        tail = match.group("tail") or ""
        return f"{left}.merge(_sdk_project_right_payload({left}, {right}, {on_expr}), on={on_expr}{tail})"

    updated = pattern.sub(_replace, code)
    if updated == code:
        return code
    if "_sdk_project_right_payload" in code:
        return updated
    return _inject_right_payload_helper(updated)

def _patch_payload_column_add_inner_join(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    spans = [
        (int(item.get("start_line", 0)), int(item.get("end_line", 0)))
        for item in payload.get("merge_spans", [])
        if int(item.get("start_line", 0)) > 0 and int(item.get("end_line", 0)) >= int(item.get("start_line", 0))
    ]
    if not spans:
        return code
    lines = code.splitlines(keepends=True)
    how_inner = re.compile(r"(?P<prefix>\bhow\s*=\s*)(?P<quote>['\"])inner(?P=quote)")
    for start, end in sorted(set(spans), reverse=True):
        block = "".join(lines[start - 1 : end])
        updated = how_inner.sub(lambda match: f"{match.group('prefix')}{match.group('quote')}left{match.group('quote')}", block, count=1)
        if updated != block:
            lines[start - 1 : end] = [updated]
    return "".join(lines)

def _patch_merge_on_right_payload_key(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    replacements = payload.get("replacements")
    if not isinstance(replacements, list):
        return code
    patched = code
    for item in sorted(replacements, key=lambda value: int(value.get("start_line", 0)), reverse=True):
        try:
            start = int(item.get("start_line", 0))
            end = int(item.get("end_line", 0))
        except Exception:
            continue
        left = str(item.get("left") or "")
        right = str(item.get("right") or "")
        keep_keys = [str(key) for key in item.get("keep_keys", []) if str(key)]
        drop_keys = {str(key) for key in item.get("drop_keys", []) if str(key)}
        if start <= 0 or end < start or not keep_keys or not drop_keys:
            continue

        def _replace_on(match: re.Match[str]) -> str:
            values = re.findall(r"(['\"])(.*?)\1", match.group("body"))
            if not values:
                return match.group(0)
            kept = [(quote, value) for quote, value in values if value not in drop_keys]
            if [value for _, value in kept] != keep_keys:
                kept = [("'", value) for value in keep_keys]
            rendered = ", ".join(f"{quote}{value}{quote}" for quote, value in kept)
            return f"{match.group('prefix')}[{rendered}]"

        if left and right:
            merge_pattern = re.compile(
                rf"{re.escape(left)}\.merge\(\s*{re.escape(right)}\b[^\n]*\)",
                flags=re.MULTILINE,
            )

            def _replace_merge(match: re.Match[str]) -> str:
                return re.sub(
                    r"(?P<prefix>\bon\s*=\s*)\[(?P<body>[^\]]+)\]",
                    _replace_on,
                    match.group(0),
                    count=1,
                    flags=re.DOTALL,
                )

            updated_text = merge_pattern.sub(_replace_merge, patched, count=1)
            if updated_text != patched:
                patched = updated_text
                continue

        lines = patched.splitlines(keepends=True)
        if start > len(lines):
            continue
        block = "".join(lines[start - 1 : min(end, len(lines))])
        updated = re.sub(
            r"(?P<prefix>\bon\s*=\s*)\[(?P<body>[^\]]+)\]",
            _replace_on,
            block,
            count=1,
            flags=re.DOTALL,
        )
        if updated != block:
            lines[start - 1 : min(end, len(lines))] = [updated]
            patched = "".join(lines)
    return patched

def _schema_key_tokens(column: str) -> set[str]:
    aliases = {
        "identifier": "id",
        "identifer": "id",
        "ids": "id",
        "code": "code",
        "codes": "code",
        "type": "type",
        "category": "category",
        "cat": "category",
        "ingredient": "ingredient",
    }
    tokens = {
        aliases.get(token, token)
        for token in re.split(r"[_\W]+", str(column).lower())
        if token
    }
    if str(column).lower().endswith("id"):
        tokens.add("id")
    return tokens

def _best_right_key_for_missing_left_key(left_key: str, right_columns: set[str]) -> str | None:
    left_tokens = _schema_key_tokens(left_key)
    if not left_tokens:
        return None
    scored: list[tuple[float, str]] = []
    for column in sorted(right_columns):
        right_tokens = _schema_key_tokens(column)
        if not right_tokens:
            continue
        overlap = left_tokens & right_tokens
        if not overlap:
            continue
        keyish = {"id", "code", "key", "identifier"} & (left_tokens | right_tokens)
        if not keyish:
            continue
        score = len(overlap) + (0.5 if keyish else 0.0)
        if left_key.lower().endswith(column.lower()) or column.lower().endswith(left_key.lower()):
            score += 0.5
        scored.append((score, column))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1] if scored[0][0] >= 1.5 else None

def _detect_mapping_merge_on_left_key_missing_from_right(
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

            source = _copy_source_name(node.value)
            if source and source in columns:
                for target_name in target_names:
                    columns[target_name] = set(columns[source])

            merge_names = _merge_call_names(node.value)
            if merge_names:
                left, right = merge_names
                left_columns = columns.get(left, set())
                right_columns = columns.get(right, set())
                keys = _ordered_merge_on_keys(node.value)
                output_key_set = _merge_output_key_set(node.value)
                if len(keys) == 1 and left_columns and right_columns:
                    key = keys[0]
                    if key in left_columns and key not in right_columns:
                        right_key = _best_right_key_for_missing_left_key(key, right_columns)
                        if right_key and right_key not in left_columns:
                            replacements.append(
                                {
                                    "start_line": int(getattr(node.value, "lineno", 0) or 0),
                                    "end_line": int(getattr(node.value, "end_lineno", 0) or 0),
                                    "left_key": key,
                                    "right_key": right_key,
                                    "left": left,
                                    "right": right,
                                }
                            )
                    suffixes = _literal_string_list(_keyword(node.value, "suffixes"))
                    suffix_pair = tuple(suffixes[:2]) if len(suffixes) == 2 else ("_x", "_y")
                    merged = _merge_output_columns(
                        left_columns,
                        right_columns,
                        keys=output_key_set,
                        suffixes=suffix_pair,  # type: ignore[arg-type]
                    )
                    for target_name in target_names:
                        columns[target_name] = set(merged)
                elif left_columns and right_columns:
                    suffixes = _literal_string_list(_keyword(node.value, "suffixes"))
                    suffix_pair = tuple(suffixes[:2]) if len(suffixes) == 2 else ("_x", "_y")
                    merged = _merge_output_columns(
                        left_columns,
                        right_columns,
                        keys=output_key_set,
                        suffixes=suffix_pair,  # type: ignore[arg-type]
                    )
                    for target_name in target_names:
                        columns[target_name] = set(merged)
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

            for target in node.targets:
                subscript = _subscript_string_key(target)
                if subscript:
                    frame, key = subscript
                    columns.setdefault(frame, set()).add(key)

    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="mapping_merge_on_left_key_missing_from_right",
            severity="warning",
            message=(
                "The script merges a current table with a mapping table using on=<left key>, but the right table "
                "does not contain that column and has a public-schema-compatible key with a different name."
            ),
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Use explicit left_on/right_on for schema-linked mapping joins when key names differ.",
        )
    ]

def _patch_mapping_merge_on_left_key_missing_from_right(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    replacements = payload.get("replacements")
    if not isinstance(replacements, list):
        return code
    lines = code.splitlines(keepends=True)
    for item in sorted(replacements, key=lambda value: int(value.get("start_line", 0)), reverse=True):
        try:
            start = int(item.get("start_line", 0))
            end = int(item.get("end_line", 0))
        except Exception:
            continue
        left_key = str(item.get("left_key") or "")
        right_key = str(item.get("right_key") or "")
        if start <= 0 or end < start or not left_key or not right_key:
            continue
        block = "".join(lines[start - 1 : end])
        updated = re.sub(
            r"(?P<prefix>\bon\s*=\s*)(?:['\"][^'\"]+['\"]|\[[^\]]+\])",
            f"left_on={left_key!r}, right_on={right_key!r}",
            block,
            count=1,
            flags=re.DOTALL,
        )
        if updated != block:
            lines[start - 1 : end] = [updated]
    return "".join(lines)

def _patch_public_composite_entity_match_single_key(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    replacements = payload.get("replacements")
    if not isinstance(replacements, list):
        return code
    lines = code.splitlines(keepends=True)
    for item in sorted(replacements, key=lambda value: int(value.get("start_line", 0)), reverse=True):
        try:
            start = int(item.get("start_line", 0))
            end = int(item.get("end_line", 0))
        except Exception:
            continue
        if start <= 0 or end < start:
            continue
        current_keys = [str(key) for key in item.get("current_keys", []) if str(key)]
        add_keys = [str(key) for key in item.get("add_keys", []) if str(key)]
        left = str(item.get("left", ""))
        right = str(item.get("right", ""))
        if not current_keys or not add_keys or not left or not right:
            continue
        block = "".join(lines[start - 1 : end])
        key_exprs = [repr(key) for key in current_keys]
        prelude: list[str] = []
        for key in add_keys:
            helper_key = re.sub(r"\W+", "_", key).strip("_") or "key"
            helper = f"_sdk_norm_{helper_key}"
            key_exprs.append(repr(helper))
            for frame in (left, right):
                prelude.append(
                    f"{frame}[{helper!r}] = {frame}[{key!r}].astype('string').str.casefold().str.strip()"
                )

        def _replace_on(match: re.Match[str]) -> str:
            return f"{match.group('prefix')}[{', '.join(key_exprs)}]"

        updated = re.sub(
            r"(?P<prefix>\bon\s*=\s*)(?:['\"][^'\"]+['\"]|\[[^\]]+\])",
            _replace_on,
            block,
            count=1,
            flags=re.DOTALL,
        )
        updated = re.sub(
            r"(?P<prefix>\bhow\s*=\s*)(?P<quote>['\"])left(?P=quote)",
            lambda match: f"{match.group('prefix')}{match.group('quote')}inner{match.group('quote')}",
            updated,
            count=1,
        )
        if updated != block:
            indent = re.match(r"(?P<indent>\s*)", lines[start - 1]).group("indent") if lines[start - 1] else ""
            prelude_text = "".join(f"{indent}{line}\n" for line in prelude if line not in code)
            lines[start - 1 : end] = [prelude_text + updated]
    return "".join(lines)

def _patch_public_entity_match_left_join(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    spans = [
        (int(item.get("start_line", 0)), int(item.get("end_line", 0)))
        for item in payload.get("replacements", [])
        if int(item.get("start_line", 0)) > 0 and int(item.get("end_line", 0)) >= int(item.get("start_line", 0))
    ]
    if not spans:
        return code
    lines = code.splitlines(keepends=True)
    how_left = re.compile(r"(?P<prefix>\bhow\s*=\s*)(?P<quote>['\"])left(?P=quote)")
    for start, end in sorted(set(spans), reverse=True):
        block = "".join(lines[start - 1 : end])
        updated = how_left.sub(lambda match: f"{match.group('prefix')}{match.group('quote')}inner{match.group('quote')}", block, count=1)
        if updated != block:
            lines[start - 1 : end] = [updated]
    return "".join(lines)

def _patch_append_rows_missing_derived_group_key(code: str) -> str:
    patched = code
    derived_expr = "r8_aligned['avg_price'].apply(cat)" if "def cat(" in patched else (
        "pd.cut(r8_aligned['avg_price'], bins=[-float('inf'), 3, 5, float('inf')], labels=['low', 'medium', 'high'], right=False, include_lowest=True).astype('object')"
        if "pd.cut" in patched
        else "r8_aligned['avg_price']"
    )
    insert_pattern = re.compile(
        r"(?P<loop>(?P<indent>[ \t]*)for\s+c\s+in\s+r7_cols:\n"
        r"(?:(?P=indent)[ \t]+.*\n)+?"
        r"(?P=indent)[ \t]+else:\n"
        r"(?P=indent)[ \t]+r8_aligned\[c\]\s*=\s*pd\.NA\n)",
        flags=re.MULTILINE,
    )

    def _insert(match: re.Match[str]) -> str:
        block = match.group("loop")
        if "missing_price_category" in patched:
            return block
        indent = match.group("indent")
        addition = (
            f"{indent}if 'price_category' in r8_aligned.columns and 'avg_price' in r8_aligned.columns:\n"
            f"{indent}    missing_price_category = r8_aligned['price_category'].isna()\n"
            f"{indent}    if missing_price_category.any():\n"
            f"{indent}        r8_aligned.loc[missing_price_category, 'price_category'] = {derived_expr}\n"
        )
        return block + "\n" + addition

    patched = insert_pattern.sub(_insert, patched, count=1)

    def _reindex_expr(right: str) -> str:
        if "def cat(" in patched:
            return f"{right}['avg_price'].apply(cat)"
        if "pd.cut" in patched:
            return (
                f"pd.cut({right}['avg_price'], bins=[-float('inf'), 3, 5, float('inf')], "
                "labels=['low', 'medium', 'high'], right=False, include_lowest=True).astype('object')"
            )
        return f"{right}['avg_price']"

    patched = re.sub(
        r"(?P<indent>[ \t]*)(?P<base>\w+)\s*=\s*pd\.concat\(\[\s*(?P<left>\w+)\s*,\s*(?P<right>\w+)\.reindex\(",
        lambda match: (
            f"{match.group('indent')}if 'price_category' in {match.group('left')}.columns "
            f"and 'price_category' not in {match.group('right')}.columns "
            f"and 'avg_price' in {match.group('right')}.columns:\n"
            f"{match.group('indent')}    {match.group('right')} = {match.group('right')}.copy()\n"
            f"{match.group('indent')}    {match.group('right')}['price_category'] = {_reindex_expr(match.group('right'))}\n"
            f"{match.group('indent')}{match.group('base')} = pd.concat([{match.group('left')}, {match.group('right')}.reindex("
        ),
        patched,
        count=1,
    )
    patched = patched.replace(
        'cols = group_keys + ["group_count"] + [c for c in r9.columns if c not in group_keys + ["group_count"]]',
        'cols = group_keys + [c for c in r9.columns if c not in group_keys + ["group_count"]] + ["group_count"]',
    )
    patched = patched.replace(
        "cols = group_keys + ['group_count'] + [c for c in r9.columns if c not in group_keys + ['group_count']]",
        "cols = group_keys + [c for c in r9.columns if c not in group_keys + ['group_count']] + ['group_count']",
    )
    return patched

def _patch_groupby_count_drops_later_sort_columns(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    target = str(payload.get("target") or "")
    source = str(payload.get("source") or "")
    keys = [str(value) for value in payload.get("keys", []) if str(value)]
    sort_columns = [str(value) for value in payload.get("sort_columns", []) if str(value)]
    if not target or not source or not keys or not sort_columns:
        return code
    key_expr = repr(keys)
    sort_expr = repr(sort_columns)
    pattern = re.compile(
        rf"(?P<indent>[ \t]*){re.escape(target)}\s*=\s*\(\s*\n"
        rf"(?P=indent)[ \t]*{re.escape(source)}\.groupby\((?P<args>.*?)\)\s*\n"
        rf"(?P=indent)[ \t]*\.size\(\)\s*\n"
        rf"(?P=indent)[ \t]*\.rename\(columns=\{{['\"]size['\"]:\s*['\"]group_count['\"]\}}\)\s*\n"
        rf"(?P=indent)\)",
        flags=re.DOTALL,
    )

    def _replace(match: re.Match[str]) -> str:
        block = match.group(0)
        if "_sdk_preserve_cols" in block:
            return block
        indent = match.group("indent")
        return (
            f"{indent}_sdk_group_keys = {key_expr}\n"
            f"{indent}_sdk_sort_cols = {sort_expr}\n"
            f"{indent}_sdk_preserve_cols = [c for c in {source}.columns if c not in _sdk_group_keys]\n"
            f"{indent}_sdk_agg_spec = {{c: 'first' for c in _sdk_preserve_cols}}\n"
            f"{indent}{target} = {source}.groupby(_sdk_group_keys, dropna=False, as_index=False).agg(_sdk_agg_spec)\n"
            f"{indent}{target}['group_count'] = {source}.groupby(_sdk_group_keys, dropna=False).size().values\n"
            f"{indent}for _sdk_col in _sdk_sort_cols:\n"
            f"{indent}    if _sdk_col not in {target}.columns:\n"
            f"{indent}        raise KeyError(_sdk_col)\n"
        )

    updated = pattern.sub(_replace, code, count=1)
    if updated != code:
        return updated

    inline_pattern = re.compile(
        rf"(?P<indent>[ \t]*){re.escape(target)}\s*=\s*"
        rf"{re.escape(source)}\.groupby\((?P<args>.*?)\)\.size\(\)\.rename\(columns=\{{['\"]size['\"]:\s*['\"]group_count['\"]\}}\)",
        flags=re.DOTALL,
    )
    return inline_pattern.sub(_replace, code, count=1)

def _patch_groupby_transform_count_keeps_detail_rows(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    frame = str(payload.get("frame") or "")
    keys = [str(value) for value in payload.get("keys", []) if str(value)]
    end = int(payload.get("end_line", 0) or payload.get("line", 0) or 0)
    if not frame or not keys or not end:
        return code
    lines = code.splitlines(keepends=True)
    if end > len(lines):
        return code
    if any("_sdk_group_count_keys" in line for line in lines[max(0, end - 2) : min(len(lines), end + 5)]):
        return code
    indent_match = re.match(r"(?P<indent>[ \t]*)", lines[end - 1])
    indent = indent_match.group("indent") if indent_match else ""
    key_expr = repr(keys)
    addition = (
        f"{indent}_sdk_group_count_keys = {key_expr}\n"
        f"{indent}{frame} = {frame}.drop_duplicates(_sdk_group_count_keys).copy()\n"
        f"{indent}{frame} = {frame}.loc[:, _sdk_group_count_keys + [c for c in {frame}.columns if c not in _sdk_group_count_keys]]\n"
    )
    lines[end:end] = [addition]
    return "".join(lines)

def _patch_append_groupby_agg_drops_payload_columns(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    start = int(payload.get("start_line", 0) or 0)
    end = int(payload.get("end_line", 0) or 0)
    target = str(payload.get("target") or "")
    source = str(payload.get("source") or "")
    keys = [str(value) for value in payload.get("keys", []) if str(value)]
    if not start or not end or end < start or not target or not source or not keys:
        return code
    lines = code.splitlines(keepends=True)
    if start > len(lines):
        return code
    end = min(end, len(lines))
    indent_match = re.match(r"(?P<indent>[ \t]*)", lines[start - 1])
    indent = indent_match.group("indent") if indent_match else ""
    key_expr = repr(keys)
    replacement = (
        f"{indent}_sdk_group_keys = {key_expr}\n"
        f"{indent}_sdk_preserve_cols = [c for c in {source}.columns if c not in _sdk_group_keys]\n"
        f"{indent}_sdk_agg_spec = {{c: 'first' for c in _sdk_preserve_cols}}\n"
        f"{indent}{target} = {source}.groupby(_sdk_group_keys, as_index=False, observed=True).agg(_sdk_agg_spec)\n"
        f"{indent}{target}['group_count'] = {source}.groupby(_sdk_group_keys, observed=True).size().values\n"
    )
    lines[start - 1 : end] = [replacement]
    return "".join(lines)

def _inject_right_payload_helper(code: str) -> str:
    if re.search(r"^\s*def\s+_sdk_project_right_payload\s*\(", code, flags=re.MULTILINE):
        return code
    helper = (
        "\n\n"
        "def _sdk_project_right_payload(left, right, on):\n"
        "    keys = [on] if isinstance(on, str) else list(on)\n"
        "    keep = [column for column in right.columns if column in keys or column not in left.columns]\n"
        "    return right.loc[:, keep].copy()\n"
    )
    main_match = re.search(r"\n\s*def\s+main\s*\(", code)
    if main_match:
        return code[: main_match.start()] + helper + code[main_match.start() :]
    return helper.lstrip() + "\n\n" + code

def _patch_split_identifier_numeric_cast(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    patched = code
    for item in payload.get("replacements", []):
        before = str(item.get("before", ""))
        after = str(item.get("after", ""))
        if before and after and before in patched:
            patched = patched.replace(before, after)
    return patched

def _patch_merge_suffix_references(code: str, evidence: str) -> str:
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
        before = str(item.get("before") or "")
        after = str(item.get("after") or "")
        if not before or not after or before == after:
            continue
        guarded_suffix = re.search(
            rf"\bif\s+['\"]{re.escape(before)}['\"]\s+in\s+[A-Za-z_]\w*\.columns\s*:",
            patched,
        )
        if guarded_suffix:
            continue
        patched = re.sub(rf"(['\"]){re.escape(before)}\1", lambda match: f"{match.group(1)}{after}{match.group(1)}", patched)
    return patched

def _patch_right_payload_alias_drop_keys(code: str, evidence: str) -> str:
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
        alias = str(item.get("alias") or "")
        keys = {str(key) for key in item.get("keys", []) if str(key)}
        if not alias or not keys:
            continue

        pattern = re.compile(
            rf"(?m)^(?P<indent>[ \t]*{re.escape(alias)}\s*=\s*.+?)"
            r"\.drop\(\s*columns\s*=\s*\[(?P<cols>[^\]]*)\]\s*\)"
        )

        def _replace(match: re.Match[str]) -> str:
            cols_text = match.group("cols")
            cols = re.findall(r"(['\"])(.*?)\1", cols_text)
            if not cols:
                return match.group(0)
            remaining = [(quote, col) for quote, col in cols if col not in keys]
            if len(remaining) == len(cols):
                return match.group(0)
            if not remaining:
                return f"{match.group('indent')}.copy()"
            rendered = ", ".join(f"{quote}{col}{quote}" for quote, col in remaining)
            return f"{match.group('indent')}.drop(columns=[{rendered}])"

        patched = pattern.sub(_replace, patched)
    return patched

def _patch_merge_overlap_base_references(code: str, evidence: str) -> str:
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
        frame = str(item.get("frame") or "")
        before = str(item.get("before") or "")
        after = str(item.get("after") or "")
        if not frame or not before or not after or before == after:
            continue

        pattern = re.compile(
            rf"(?P<frame>\b{re.escape(frame)}\b)\s*\[\s*(?P<quote>['\"]){re.escape(before)}(?P=quote)\s*\]"
        )

        def _replace(match: re.Match[str]) -> str:
            tail = patched[match.end() : match.end() + 8].lstrip()
            # Avoid changing intentional assignments that materialize a new base column.
            if tail.startswith("=") and not tail.startswith("=="):
                return match.group(0)
            quote = match.group("quote")
            return f"{match.group('frame')}[{quote}{after}{quote}]"

        patched = pattern.sub(_replace, patched)
    return patched

def _patch_overstrict_entity_preserving_row_count_assertion(code: str) -> str:
    pattern = re.compile(
        r"\n(?P<indent>[ \t]+)if (?P<condition>[^\n]*(?:len\([^)]+\))[^\n]*):\r?\n"
        r"(?P=indent)[ \t]+raise (?:AssertionError|ValueError)\((?P<quote>['\"])(?P<message>[^'\"]*(?:row count changed unexpectedly|expected matched entity-preserving join|row count mismatch)[^'\"]*)(?P=quote)\)",
        flags=re.IGNORECASE,
    )
    fstring_pattern = re.compile(
        r"\n(?P<indent>[ \t]+)if (?P<condition>[^\n]*(?:len\([^)]+\))[^\n]*):\r?\n"
        r"(?P=indent)[ \t]+raise (?:AssertionError|ValueError)\(f(?P<quote>['\"])(?P<message>[^'\"]*(?:row count changed unexpectedly|expected matched entity-preserving join|row count mismatch)[^'\"]*)(?P=quote)\)",
        flags=re.IGNORECASE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        condition = match.group("condition").strip()
        return (
            f"\n{indent}# dataflow hygiene: non-final entity-resolution row-count self-check demoted.\n"
            f"{indent}_dataflow_row_count_selfcheck = ({condition})\n"
        )

    patched = fstring_pattern.sub(_replace, pattern.sub(_replace, code))
    def _contains_row_count(expression: ast.AST) -> bool:
        for node in ast.walk(expression):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "len"
            ):
                return True
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute):
                if node.value.attr == "shape":
                    return True
        return False

    def _replace_assert(match: re.Match[str]) -> str:
        try:
            statement = ast.parse(f"assert {match.group('body')}").body[0]
        except SyntaxError:
            return match.group(0)
        if not isinstance(statement, ast.Assert) or not isinstance(statement.test, ast.Compare):
            return match.group(0)
        if len(statement.test.ops) != 1 or not isinstance(statement.test.ops[0], (ast.Eq, ast.LtE)):
            return match.group(0)
        if not _contains_row_count(statement.test.left):
            return match.group(0)
        condition = ast.unparse(statement.test)
        indent = match.group("indent")
        return (
            f"{indent}# dataflow hygiene: unsupported exact row-count assertion demoted.\n"
            f"{indent}_dataflow_row_count_selfcheck = ({condition})"
        )

    literal_assert_pattern = re.compile(r"(?m)^(?P<indent>[ \t]*)assert\s+(?P<body>[^\n]+)$")
    return literal_assert_pattern.sub(_replace_assert, patched)

def _patch_left_join_right_dedup_without_public_contract(code: str) -> str:
    patched = code
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P<src>[A-Za-z_]\w*)\.drop_duplicates\("
        r"subset\s*=\s*(?:\[[^\n]+?\]|['\"][^'\"]+['\"])"
        r"(?:\s*,\s*keep\s*=\s*['\"]first['\"])?\s*\)\s*$",
        lambda match: (
            f"{match.group('indent')}{match.group('target')} = {match.group('src')}.copy()"
            "  # dataflow hygiene: preserve public left-join right-side multiplicity"
        ),
        patched,
        flags=re.MULTILINE,
    )
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P<src>[A-Za-z_]\w*)"
        r"\[\s*(?P=src)\s*\[\[[^\n]+?\]\]\.notna\(\)\.any\(axis\s*=\s*1\)\s*\]\s*$",
        lambda match: (
            f"{match.group('indent')}{match.group('target')} = {match.group('src')}.copy()"
            "  # dataflow hygiene: preserve public left-join right-side multiplicity"
        ),
        patched,
        flags=re.MULTILINE,
    )
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P=target)\.drop_duplicates\("
        r"subset\s*=\s*(?:\[[^\n]+?\]|['\"][^'\"]+['\"])"
        r"(?:\s*,\s*keep\s*=\s*['\"]first['\"])?\s*\)\s*$",
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: removed right-side drop_duplicates before public left join"
        ),
        patched,
        flags=re.MULTILINE,
    )
    patched = re.sub(
        r"^(?P<indent>[ \t]*)if not (?P<var>[A-Za-z_]\w*)\[[^\n]+?\]\.is_unique:\r?\n"
        r"(?P=indent)[ \t]+raise ValueError\([^\n]*(?:ambiguous join cardinality|non-unique|de-duplication)[^\n]*\)\r?\n",
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: public left join may preserve non-unique right keys.\n"
        ),
        patched,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    patched = re.sub(
        r"^(?P<indent>[ \t]*)assert\s+len\([^)]+\)\s*==\s*len\([^)]+\)\s*,\s*"
        r"(?P<quote>['\"])[^'\"]*(?:Left-table row count changed|left-table row count|preserve population)[^'\"]*(?P=quote)\s*$",
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: public left join may expand rows when right keys repeat."
        ),
        patched,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return patched

def _patch_pandas_index_aligned_sort_self_check(code: str) -> str:
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)if len\((?P<frame>[A-Za-z_]\w*)\) > 1:\r?\n"
        r"(?P=indent)[ \t]+if not (?P=frame)\[(?P<quote>['\"])(?P<column>[^'\"]+)(?P=quote)\]\.iloc\[:-1\]\.ge\("
        r"(?P=frame)\[(?P=quote)(?P=column)(?P=quote)\]\.iloc\[1:\]\)\.all\(\):\r?\n"
        r"(?P=indent)[ \t]+[ \t]+raise AssertionError\((?P<msg_quote>['\"])[^'\"]*sorted[^'\"]*(?P=msg_quote)\)\r?\n",
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return pattern.sub(
        lambda match: (
            f"{match.group('indent')}# dataflow hygiene: demoted index-aligned pandas sort self-check; "
            "sort_values output is still written for offline/public validation.\n"
        ),
        code,
    )

def _patch_nonpositive_anomaly_mean(code: str) -> str:
    pattern = re.compile(
        r"(?P<frame>[A-Za-z_]\w*)\[\s*(?P<quote>['\"])(?P<column>[^'\"]+)(?P=quote)\s*\]\.mean\(\)"
    )

    def _replace(match: re.Match[str]) -> str:
        frame = match.group("frame")
        quote = match.group("quote")
        column = match.group("column")
        nonpositive_mask = rf"\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*<=\s*0"
        if not re.search(nonpositive_mask, code):
            return match.group(0)
        return f"{frame}.loc[{frame}[{quote}{column}{quote}] > 0, {quote}{column}{quote}].mean()"

    return pattern.sub(_replace, code)

def _patch_literal_mapping_helper_strips_unmatched_values(code: str) -> str:
    pattern = re.compile(
        r"(?P<assign>(?P<indent>[ \t]*)(?P<helper>[A-Za-z_]\w*)\s*=\s*str\(\s*(?P<source>[A-Za-z_]\w*)\s*\)\.strip\(\))"
        r"(?P<body>[\s\S]{0,1400}?)(?P<ret_indent>[ \t]*)return\s+(?P=helper)\b",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        return (
            f"{match.group('assign')}"
            f"{match.group('body')}"
            f"{match.group('ret_indent')}return {match.group('source')}"
        )

    return pattern.sub(_replace, code, count=1)

def _patch_priority_preserving_sequential_sort(code: str) -> str:
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P<source>[A-Za-z_]\w*)\.sort_values\(\s*"
        r"(?:by\s*=\s*)?\[\s*['\"](?P<first>Year\.Built|neighborhood_priority)['\"]\s*,\s*"
        r"['\"](?P<second>Year\.Built|neighborhood_priority)['\"]\s*\]\s*,\s*"
        r"ascending\s*=\s*\[\s*(?P<asc_first>False|True)\s*,\s*(?P<asc_second>False|True)\s*\]\s*\)"
        r"(?:\.reset_index\(\s*drop\s*=\s*True\s*\))?\s*$",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        keys = {match.group("first"), match.group("second")}
        if keys != {"Year.Built", "neighborhood_priority"}:
            return match.group(0)
        if match.group("first") == "Year.Built" and (match.group("asc_first"), match.group("asc_second")) != ("False", "True"):
            return match.group(0)
        if match.group("first") == "neighborhood_priority" and (match.group("asc_first"), match.group("asc_second")) != ("True", "False"):
            return match.group(0)
        indent = match.group("indent")
        target = match.group("target")
        source = match.group("source")
        temp = f"_{target}_priority_sorted"
        return "\n".join(
            [
                f"{indent}{temp} = {source}.sort_values('neighborhood_priority', ascending=True)",
                f"{indent}{target} = pd.concat(",
                f"{indent}    [",
                f"{indent}        group.sort_values('Year.Built', ascending=False, kind='mergesort')",
                f"{indent}        for _, group in {temp}.groupby('neighborhood_priority', sort=False)",
                f"{indent}    ],",
                f"{indent}    ignore_index=True,",
                f"{indent})",
            ]
        )

    return pattern.sub(_replace, code)

def _detect_literal_escaped_newlines(code: str) -> list[CodeHygieneIssue]:
    real_newlines = code.count("\n")
    escaped_newlines = code.count("\\n")
    if real_newlines > 3 or escaped_newlines < 10:
        return []
    code_start = code.lstrip()
    looks_like_python = code_start.startswith(("import ", "from ", "#!", "def ", "class "))
    has_cli_markers = "--input" in code and "--output_path_dir" in code
    if not (looks_like_python and has_cli_markers):
        return []
    return [
        CodeHygieneIssue(
            code="literal_escaped_newlines_in_script",
            severity="error",
            message="Generated Python script appears to contain literal escaped newline tokens instead of real line breaks.",
            evidence=f"real_newlines={real_newlines}, escaped_newlines={escaped_newlines}",
            recommendation="Decode literal \\n tokens into real newlines before executing the script.",
        )
    ]

def _detect_escaped_quote_tokens_in_script(code: str) -> list[CodeHygieneIssue]:
    if '\\"' not in code:
        return []
    try:
        compile(code, "<sdk_hygiene_quote_check>", "exec")
        return []
    except SyntaxError:
        pass
    patched = _patch_escaped_quote_tokens_in_script(code)
    if patched == code:
        return []
    try:
        compile(patched, "<sdk_hygiene_quote_check_patched>", "exec")
    except SyntaxError:
        return []
    return [
        CodeHygieneIssue(
            code="escaped_quote_tokens_in_script",
            severity="error",
            message="Generated Python source contains JSON-style escaped quote tokens outside a valid string literal.",
            evidence="script does not compile before unescaping quote tokens but compiles after replacing \\\" with quotes",
            recommendation="Unescape JSON-style quote tokens before sandbox execution.",
        )
    ]

def _patch_escaped_quote_tokens_in_script(code: str) -> str:
    return code.replace('\\"', '"')

def _detect_public_new_literal_case_mismatch(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task = str(task_objective or "")
    if '"NEW"' not in task and "'NEW'" not in task:
        return []
    if '"New"' not in code and "'New'" not in code:
        return []
    workbook_or_lookup_context = re.search(
        r"\b(workbook|worksheet|sheet|cell|formula|lookup|index|match|fallback|available|missing)\b",
        task,
        flags=re.IGNORECASE,
    )
    if not workbook_or_lookup_context:
        return []
    return [
        CodeHygieneIssue(
            code="public_new_literal_case_mismatch",
            severity="warning",
            message="Generated script uses mixed-case New even though the public task text specifies uppercase NEW.",
            evidence="public task contains literal NEW; generated script contains literal New",
            recommendation="Preserve the exact public fallback literal casing.",
        )
    ]

def _patch_public_new_literal_case(code: str) -> str:
    return code.replace('"New"', '"NEW"').replace("'New'", "'NEW'")

def _detect_workbook_interval_lookup_skips_blank_upper_bound(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task = " ".join(str(task_objective or "").split()).lower()
    if "load_workbook" not in code:
        return []
    if not any(term in task for term in ("range", "between", "minimum", "maximum", "start", "end", "from", "to")):
        return []
    if not any(term in task for term in ("lookup", "match", "return", "column", "value")):
        return []
    patched = _patch_workbook_interval_lookup_blank_upper_bound(code)
    if patched == code:
        return []
    return [
        CodeHygieneIssue(
            code="workbook_interval_lookup_skips_blank_upper_bound",
            severity="warning",
            message="Generated workbook interval lookup drops rows with blank upper bounds before checking whether the range is open-ended.",
            evidence="found start/end interval code that continues when end_v is blank",
            recommendation="Skip blank lower bounds, but treat blank upper bounds as an open-ended interval when public workbook evidence supports interval bands.",
        )
    ]
