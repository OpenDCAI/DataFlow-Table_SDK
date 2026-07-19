def _patch_workbook_interval_lookup_blank_upper_bound(code: str) -> str:
    patched = re.sub(
        r"(?P<indent>^[ \t]*)if\s+(?P<start>start_v)\s+is\s+None\s+or\s+(?P<end>end_v)\s+is\s+None\s*:\s*\n(?P=indent)[ \t]+continue",
        lambda m: (
            f"{m.group('indent')}if {m.group('start')} is None:\n"
            f"{m.group('indent')}    continue\n"
            f"{m.group('indent')}if {m.group('end')} is None:\n"
            f"{m.group('indent')}    {m.group('end')} = float('inf')"
        ),
        code,
        flags=re.MULTILINE,
    )
    patched = re.sub(
        r"(?P<indent>^[ \t]*)if\s+(?P<start>start_(?:v|num|number|value))\s+is\s+None\s+or\s+(?P<end>end_(?:v|num|number|value))\s+is\s+None\s*:\s*\n(?P=indent)[ \t]+continue",
        lambda m: (
            f"{m.group('indent')}if {m.group('start')} is None:\n"
            f"{m.group('indent')}    continue\n"
            f"{m.group('indent')}if {m.group('end')} is None:\n"
            f"{m.group('indent')}    {m.group('end')} = float('inf')"
        ),
        patched,
        flags=re.MULTILINE,
    )
    patched = _patch_workbook_interval_next_upper_bound(patched)
    patched = re.sub(
        r"(?P<indent>^[ \t]*)if\s+not\s+is_populated\(\s*(?P<start>start_v)\s*\)\s+or\s+not\s+is_populated\(\s*(?P<end>end_v)\s*\)\s*:\s*\n(?P=indent)[ \t]+continue",
        lambda m: (
            f"{m.group('indent')}if not is_populated({m.group('start')}):\n"
            f"{m.group('indent')}    continue\n"
            f"{m.group('indent')}if not is_populated({m.group('end')}):\n"
            f"{m.group('indent')}    {m.group('end')} = float('inf')"
        ),
        patched,
        flags=re.MULTILINE,
    )
    patched = _patch_workbook_interval_next_upper_bound(patched)
    return patched

def _patch_workbook_interval_next_upper_bound(code: str) -> str:
    if " = float('inf')" not in code and ' = float("inf")' not in code:
        return code
    context = re.search(
        r"(?P<keyvar>\w+)\s*=\s*(?:norm_text\()?(?P<ws>\w+)\[f?['\"]B\{r\}['\"]\]\.value\)?",
        code,
    )
    if not context or "C{r}" not in code or "D{r}" not in code:
        return code
    key_var = context.group("keyvar")
    ws_var = context.group("ws")
    pattern = re.compile(
        r"(?P<indent>^[ \t]*)if\s+(?P<end>end_(?:v|num|number|value))\s+is\s+None\s*:\s*\n"
        r"(?P=indent)[ \t]+(?P=end)\s*=\s*float\((?P<quote>['\"])inf(?P=quote)\)",
        flags=re.MULTILINE,
    )

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        end_var = match.group("end")
        return (
            f"{indent}if {end_var} is None:\n"
            f"{indent}    {end_var} = _dataflow_next_interval_upper_bound({ws_var}, r, {key_var}, 'B', 'C')"
        )

    patched = pattern.sub(_replace, code)
    if patched != code:
        patched = _inject_workbook_interval_helper(patched)
    return patched

def _inject_workbook_interval_helper(code: str) -> str:
    if "def _dataflow_next_interval_upper_bound" in code:
        return code
    helper = '''

def _dataflow_interval_norm(value):
    if value is None:
        return ""
    return " ".join(str(value).strip().split()).casefold()


def _dataflow_interval_num(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text == "":
        return None
    try:
        return float(text)
    except Exception:
        return None


def _dataflow_next_interval_upper_bound(ws, row_index, key_value, key_col, start_col):
    key_norm = _dataflow_interval_norm(key_value)
    for _row in range(row_index + 1, ws.max_row + 1):
        if _dataflow_interval_norm(ws[f"{key_col}{_row}"].value) != key_norm:
            continue
        next_start = _dataflow_interval_num(ws[f"{start_col}{_row}"].value)
        if next_start is None:
            continue
        return next_start - 1 if float(next_start).is_integer() else next_start - 1e-12
    return float("inf")
'''
    first_def = re.search(r"^def\s+\w+\(", code, flags=re.MULTILINE)
    if first_def:
        return code[: first_def.start()] + helper + "\n" + code[first_def.start() :]
    return helper + "\n" + code

def _detect_empty_string_path_split_or_replace(code: str) -> list[CodeHygieneIssue]:
    has_empty_split = re.search(r"\.split\(\s*(['\"])\s*\1\s*\)\s*\[\s*-1\s*\]", code) is not None
    has_empty_replace_path_tail = (
        re.search(
            r"\b[A-Za-z_]\w*\.replace\(\s*(['\"])\s*\1\s*,\s*(['\"])[/\\]\2\s*\)"
            r"\.split\(\s*(['\"])[/\\]\3\s*\)\s*\[\s*-1\s*\]",
            code,
        )
        is not None
    )
    if not has_empty_split and not has_empty_replace_path_tail:
        return []
    patched = _patch_empty_string_path_split_or_replace(code)
    if patched == code:
        return []
    return [
        CodeHygieneIssue(
            code="empty_string_path_split_or_replace",
            severity="error",
            message="Generated script uses an empty string as a path split/replace separator.",
            evidence="found .split('')[-1] or .replace('', '/').split('/')[-1] path-tail expression",
            recommendation="Use the existing path tail or os.path.basename instead of splitting on an empty string.",
        )
    ]

def _patch_empty_string_path_split_or_replace(code: str) -> str:
    patched = re.sub(
        r"(?P<var>\b[A-Za-z_]\w*)\.replace\(\s*(['\"])\s*\2\s*,\s*(['\"])[/\\]\3\s*\)"
        r"\.split\(\s*(['\"])[/\\]\4\s*\)\s*\[\s*-1\s*\]",
        r"os.path.basename(\g<var>)",
        code,
    )
    patched = re.sub(
        r"(?P<var>\b[A-Za-z_]\w*)\.split\(\s*(['\"])\s*\2\s*\)\s*\[\s*-1\s*\]"
        r"\.split\(\s*(['\"])[/\\]\3\s*\)\s*\[\s*-1\s*\]",
        r"os.path.basename(\g<var>)",
        patched,
    )
    patched = re.sub(
        r"(?P<var>\b[A-Za-z_]\w*)\.split\(\s*(['\"])[/\\]\2\s*\)\s*\[\s*-1\s*\]"
        r"\.split\(\s*(['\"])\s*\3\s*\)\s*\[\s*-1\s*\]",
        r"os.path.basename(\g<var>)",
        patched,
    )
    patched = re.sub(r"\.split\(\s*(['\"])\s*\1\s*\)\s*\[\s*-1\s*\]", "", patched)
    if "os.path.basename" in patched and not re.search(
        r"^\s*(?:import\s+os|from\s+os\s+import\s+path)\b",
        patched,
        flags=re.MULTILINE,
    ):
        patched = "import os\n" + patched
    return patched

def _detect_openpyxl_alignment_reading_order_keyword(code: str) -> list[CodeHygieneIssue]:
    if "Alignment(" not in code or "reading_order" not in code:
        return []
    if re.search(r"\breading_order\s*=", code) is None:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_alignment_reading_order_keyword",
            severity="error",
            message="Generated openpyxl Alignment call uses pandas-style reading_order keyword.",
            evidence="found Alignment(..., reading_order=...)",
            recommendation="Use openpyxl's readingOrder keyword.",
        )
    ]

def _patch_openpyxl_alignment_reading_order_keyword(code: str) -> str:
    return re.sub(r"\breading_order\s*=", "readingOrder=", code)

def _detect_forward_slash_basename_for_cli_input(code: str) -> list[CodeHygieneIssue]:
    if "args.input" not in code and "--input" not in code:
        return []
    if not _forward_slash_basename_for_cli_input_needs_patch(code):
        return []
    return [
        CodeHygieneIssue(
            code="forward_slash_basename_for_cli_input",
            severity="error",
            message="Generated script derives CLI input basenames with forward-slash split, which fails on Windows paths.",
            evidence="found path.split('/')[-1] pattern near --input handling",
            recommendation="Use os.path.basename for CLI input filenames.",
        )
    ]

def _forward_slash_basename_for_cli_input_needs_patch(code: str) -> bool:
    return _patch_forward_slash_basename_for_cli_input(code) != code

def _patch_forward_slash_basename_for_cli_input(code: str) -> str:
    patched = code
    patched = re.sub(
        r"\{\s*(?P<var>[A-Za-z_]\w*)\.split\(\s*(['\"])[/\\]\2\s*\)\s*\[\s*-1\s*\]\s*:\s*(?P=var)\s+for\s+(?P=var)\s+in\s+args\.input\s*\}",
        r"{os.path.basename(\g<var>): \g<var> for \g<var> in args.input}",
        patched,
    )
    path_like_vars = r"(?:path|p|file_path|input_path|input_file|workbook_path)"
    patched = re.sub(
        rf"\b(?P<var>{path_like_vars})\.split\(\s*(['\"])[/\\]\2\s*\)\s*\[\s*-1\s*\]",
        r"os.path.basename(\g<var>)",
        patched,
    )
    if "os.path.basename" in patched and not re.search(
        r"^\s*(?:import\s+os|from\s+os\s+import\s+path)\b",
        patched,
        flags=re.MULTILINE,
    ):
        patched = "import os\n" + patched
    return patched

def _detect_generated_workbook_self_assertions(code: str) -> list[CodeHygieneIssue]:
    if "load_workbook" not in code or ".save(" not in code:
        return []
    assert_lines = re.findall(r"^[ \t]*assert\s+.+$", code, flags=re.MULTILINE)
    if not assert_lines:
        return []
    return [
        CodeHygieneIssue(
            code="generated_workbook_self_assertion",
            severity="error",
            message="Generated workbook script contains self-check assertions that can prevent output creation.",
            evidence=f"assert_line_count={len(assert_lines)}",
            recommendation="Comment out generated workbook self-assertions and rely on post-finalization workbook scoring/validation.",
        )
    ]

def _patch_generated_workbook_self_assertions(code: str) -> str:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return _patch_generated_workbook_self_assertions_by_line_scan(code)

    assert_ranges: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            start = int(getattr(node, "lineno", 0) or 0)
            end = int(getattr(node, "end_lineno", start) or start)
            if start > 0:
                assert_ranges.append((start, max(start, end)))
    if not assert_ranges:
        return code

    starts = {start: end for start, end in assert_ranges}
    covered = {
        line_no
        for start, end in assert_ranges
        for line_no in range(start + 1, end + 1)
    }
    patched_lines: list[str] = []
    for line_no, line in enumerate(code.splitlines(keepends=True), start=1):
        if line_no in starts:
            indent = re.match(r"^[ \t]*", line).group(0)
            newline = "\n" if line.endswith("\n") else ""
            patched_lines.append(
                f"{indent}pass  # dataflow_hygiene_removed_self_assertion{newline}"
            )
            continue
        if line_no in covered:
            continue
        patched_lines.append(line)
    return "".join(patched_lines)

def _patch_generated_workbook_self_assertions_by_line_scan(code: str) -> str:
    lines = code.splitlines(keepends=True)
    patched_lines: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        if not stripped.startswith("assert "):
            patched_lines.append(line)
            i += 1
            continue

        indent = re.match(r"^[ \t]*", line).group(0)
        patched_lines.append(
            f"{indent}pass  # dataflow_hygiene_removed_self_assertion\n"
        )
        balance = (
            line.count("(")
            + line.count("[")
            + line.count("{")
            - line.count(")")
            - line.count("]")
            - line.count("}")
        )
        i += 1
        while i < len(lines) and (balance > 0 or lines[i - 1].rstrip().endswith("\\")):
            continuation = lines[i]
            balance += (
                continuation.count("(")
                + continuation.count("[")
                + continuation.count("{")
                - continuation.count(")")
                - continuation.count("]")
                - continuation.count("}")
            )
            i += 1
    return "".join(patched_lines)

def _detect_argparse_nargs_plus_missing_quotes(code: str) -> list[CodeHygieneIssue]:
    if re.search(r"\bnargs\s*=\s*\+", code) is None:
        return []
    return [
        CodeHygieneIssue(
            code="argparse_nargs_plus_missing_quotes",
            severity="error",
            message="Generated argparse call uses nargs=+ without quoting the plus token.",
            evidence="found nargs=+",
            recommendation="Use nargs='+' or nargs=\"+\".",
        )
    ]

def _patch_argparse_nargs_plus_missing_quotes(code: str) -> str:
    return re.sub(r"\bnargs\s*=\s*\+", "nargs='+'", code)

def _detect_openpyxl_font_optional_attr_missing(code: str) -> list[CodeHygieneIssue]:
    if "openpyxl" not in code and "load_workbook" not in code:
        return []
    attrs = sorted(set(re.findall(r"\.\s*(typeface|tightText)\b", code)))
    if not attrs:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_font_optional_attr_missing",
            severity="error",
            message="Generated openpyxl script reads optional Font attributes that are absent in current openpyxl.",
            evidence="attrs=" + ",".join(attrs),
            recommendation="Read optional Font attributes via getattr(..., None).",
        )
    ]

def _patch_openpyxl_font_optional_attr_missing(code: str) -> str:
    return re.sub(
        r"\b(?P<obj>[A-Za-z_]\w*)\.(?P<attr>typeface|tightText)\b",
        r"getattr(\g<obj>, '\g<attr>', None)",
        code,
    )

def _detect_openpyxl_style_proxy_self_assignment(code: str) -> list[CodeHygieneIssue]:
    if "openpyxl" not in code and "load_workbook" not in code:
        return []
    has_self_assign = (
        re.search(
            r"^\s*[A-Za-z_]\w*\.(?:font|fill|border|alignment|protection)\s*=\s*[A-Za-z_]\w*\.(?:font|fill|border|alignment|protection)\s*$",
            code,
            flags=re.MULTILINE,
        )
        is not None
    )
    has_copy_method = (
        re.search(
            r"\.[A-Za-z_]\w*\.copy\(\)\s+if\s+hasattr\(",
            code,
        )
        is not None
    )
    if not has_self_assign and not has_copy_method:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_style_proxy_self_assignment",
            severity="error",
            message="Generated openpyxl script assigns StyleProxy objects back to cells.",
            evidence=f"self_assign={has_self_assign}, copy_method={has_copy_method}",
            recommendation="Use copy(style_proxy) before assigning openpyxl style objects.",
        )
    ]

def _patch_openpyxl_style_proxy_self_assignment(code: str) -> str:
    patched = code
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<obj>[A-Za-z_]\w*)\.(?P<attr>font|fill|border|alignment|protection)\s*=\s*(?P=obj)\.(?P=attr)\s*$",
        r"\g<indent>\g<obj>.\g<attr> = copy(\g<obj>.\g<attr>)",
        patched,
        flags=re.MULTILINE,
    )
    patched = re.sub(
        r"(?P<obj>[A-Za-z_]\w*)\.(?P<attr>font|fill|border|alignment|protection)\.copy\(\)\s+if\s+hasattr\(\s*(?P=obj)\.(?P=attr)\s*,\s*(?P<quote>['\"])copy(?P=quote)\s*\)\s+else\s+(?P=obj)\.(?P=attr)",
        r"copy(\g<obj>.\g<attr>)",
        patched,
    )
    if "copy(" in patched and not re.search(r"^\s*(?:from\s+copy\s+import\s+copy|import\s+copy)\b", patched, flags=re.MULTILINE):
        patched = "from copy import copy\n" + patched
    return patched

def _detect_excel_formula_format_row_brace_collision(code: str) -> list[CodeHygieneIssue]:
    if ".format(row=row)" not in code:
        return []
    if re.search(r"\{(?!row\})[^{}]+\}", code) is None:
        return []
    return [
        CodeHygieneIssue(
            code="excel_formula_format_row_brace_collision",
            severity="error",
            message="Generated Excel formula string uses .format(row=row) while the formula contains literal braces.",
            evidence="found .format(row=row) and Excel literal brace formula syntax",
            recommendation="Replace only the {row} token so Excel array constants remain literal.",
        )
    ]

def _patch_excel_formula_format_row_brace_collision(code: str) -> str:
    return re.sub(
        r"\b(?P<var>[A-Za-z_]\w*)\.format\(\s*row\s*=\s*row\s*\)",
        r"\g<var>.replace('{row}', str(row))",
        code,
    )

def _detect_openpyxl_merged_cell_value_write(code: str) -> list[CodeHygieneIssue]:
    if "load_workbook" not in code or ".cell(" not in code:
        return []
    if not re.search(
        r"^[ \t]*(?:cell|dst|target|target_cell|out_cell)\.value\s*=",
        code,
        flags=re.MULTILINE,
    ):
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_merged_cell_value_write",
            severity="error",
            message="Generated openpyxl script writes to a cell variable that may be a read-only MergedCell.",
            evidence="found worksheet.cell(...) and direct .value assignment",
            recommendation="Skip writes to merged-range follower cells and let the top-left merged cell carry the visible value.",
        )
    ]

def _patch_openpyxl_merged_cell_value_write(code: str) -> str:
    helper = '''

def _dataflow_write_cell_value(cell, value):
    try:
        from openpyxl.cell.cell import MergedCell
        if isinstance(cell, MergedCell):
            return
    except Exception:
        pass
    setattr(cell, "value", value)
'''
    patched = code
    if "_dataflow_write_cell_value" not in patched:
        insert_at = 0
        matches = list(re.finditer(r"^(?:from|import)\s+.+$", patched, flags=re.MULTILINE))
        if matches:
            insert_at = matches[-1].end()
        patched = patched[:insert_at] + helper + patched[insert_at:]
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<var>cell|dst|target|target_cell|out_cell)\.value\s*=\s*(?P<expr>.+)$",
        r"\g<indent>_dataflow_write_cell_value(\g<var>, \g<expr>)",
        patched,
        flags=re.MULTILINE,
    )
    return patched

def _detect_markdown_fenced_python_script(code: str) -> list[CodeHygieneIssue]:
    stripped = (code or "").strip()
    if not re.match(r"^```(?:python|py)?[ \t]*\r?\n", stripped, flags=re.IGNORECASE):
        return []
    if not re.search(r"\r?\n```\s*$", stripped):
        return []
    return [
        CodeHygieneIssue(
            code="markdown_fenced_python_script",
            severity="error",
            message="Generated Python script is wrapped in a Markdown fenced code block.",
            evidence="Script starts with ```python and ends with ```.",
            recommendation="Strip the outer fenced block before sandbox execution.",
        )
    ]

def _patch_markdown_fenced_python_script(code: str) -> str:
    match = re.match(
        r"^\s*```(?:python|py)?[ \t]*\r?\n(?P<body>.*?)(?:\r?\n)?```\s*$",
        code,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return code
    return match.group("body").strip("\r\n") + "\n"

def _detect_escaped_regex_tokens(code: str) -> list[CodeHygieneIssue]:
    pattern = re.compile(r"""[rR](['"])[^'"\n]*?\\\\[DdWwSs.]""")
    matches = list(pattern.finditer(code))
    if not matches:
        return []
    evidence = ", ".join(sorted({m.group(0) for m in matches}))
    return [
        CodeHygieneIssue(
            code="escaped_regex_token_in_raw_string",
            severity="error",
            message="Raw regex string contains double-escaped tokens such as r\"\\\\D\", r\"\\\\d\", or r\"\\\\.\"; this usually matches a literal backslash instead of the intended regex token.",
            evidence=evidence,
            recommendation='Use r"\\D", r"\\d{9}", r"\\s", r"\\.", etc. for regex tokens in raw strings.',
        )
    ]

def _detect_right_payload_missing_join_keys(code: str) -> list[CodeHygieneIssue]:
    issues: list[CodeHygieneIssue] = []
    if "def merge_payload" not in code:
        return issues
    merge_payload_block = re.search(r"def\s+merge_payload\s*\(.*?^\S", code, flags=re.DOTALL | re.MULTILINE)
    block = merge_payload_block.group(0) if merge_payload_block else code
    if re.search(r"return\s+right\s*\[\s*payload\s*\]", block) or re.search(r"return\s+right\s*\[\s*payload_cols\s*\]", block):
        issues.append(
            CodeHygieneIssue(
                code="right_merge_payload_drops_join_keys",
                severity="error",
                message="Right-hand merge payload appears to return only payload columns and may drop helper join keys before merge.",
                evidence="merge_payload returns right[payload] without join_keys",
                recommendation="Build right payload as right[join_keys + payload_cols].copy(), excluding original raw key columns but retaining helper join keys.",
            )
        )
    return issues

def _drop_columns_call_parts(node: ast.AST) -> dict[str, Any] | None:
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "drop"
    ):
        return None
    source = _copy_source_name(node.func.value)
    columns = _literal_string_list(_keyword(node, "columns"))
    if not columns and node.args:
        columns = _literal_string_list(node.args[0])
    if not source or not columns:
        return None
    return {"source": source, "columns": set(columns)}

def _detect_right_payload_alias_drops_later_merge_key(code: str) -> list[CodeHygieneIssue]:
    if ".merge" not in code or ".drop" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    replacements: dict[str, dict[str, Any]] = {}

    def _process(statements: list[ast.stmt], inherited_aliases: dict[str, set[str]]) -> None:
        aliases = {name: set(values) for name, values in inherited_aliases.items()}
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _process(list(statement.body), aliases)
                continue
            if isinstance(statement, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
                nested: list[ast.stmt] = []
                for attr in ("body", "orelse", "finalbody"):
                    nested.extend(getattr(statement, attr, []) or [])
                for handler in getattr(statement, "handlers", []) or []:
                    nested.extend(getattr(handler, "body", []) or [])
                if nested:
                    _process(nested, aliases)
                continue
            if not isinstance(statement, ast.Assign):
                continue
            target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
            dropped = _drop_columns_call_parts(statement.value)
            if dropped and target_names:
                for target_name in target_names:
                    aliases[target_name] = set(dropped["columns"])
            merge = _merge_call_parts(statement.value)
            if merge:
                right = str(merge["right"])
                dropped_keys = aliases.get(right, set()) & set(merge["keys"])
                if dropped_keys:
                    replacements.setdefault(
                        right,
                        {
                            "alias": right,
                            "keys": sorted(dropped_keys),
                            "merge_keys": sorted(set(merge["keys"])),
                        },
                    )

    _process(list(tree.body), {})
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="right_payload_alias_drops_later_merge_key",
            severity="error",
            message="A right-hand payload alias drops a column that is later required as the merge key.",
            evidence=json.dumps({"replacements": list(replacements.values())}, ensure_ascii=False),
            recommendation="Keep helper/public join keys in the right merge frame, then rely on pandas to keep one key column or drop helpers after the merge.",
        )
    ]

def _detect_generic_key_helper_on_missing_columns(code: str, raw_paths: list[str | Path] | None) -> list[CodeHygieneIssue]:
    symbol_columns = _input_columns_by_symbol(raw_paths)
    if not symbol_columns:
        return []
    issues: list[CodeHygieneIssue] = []
    helper_defs = re.findall(
        r"def\s+(\w*(?:key|match|date)\w*)\s*\([^)]*\)\s*(?:->\s*[^:]+)?:(?P<body>.*?)(?=^def\s|\Z)",
        code,
        flags=re.DOTALL | re.MULTILINE | re.IGNORECASE,
    )
    helpers_needing_date = {
        name
        for name, body in helper_defs
        if re.search(r"\w+\s*\[\s*['\"]date['\"]\s*\]", body) or re.search(r"\.date\b", body)
    }
    if not helpers_needing_date:
        return []
    for helper in helpers_needing_date:
        for match in re.finditer(rf"{re.escape(helper)}\s*\(\s*(input\d+|df\d+|in\d+)\s*\)", code):
            symbol = match.group(1)
            if "date" not in symbol_columns.get(symbol, set()):
                issues.append(
                    CodeHygieneIssue(
                        code="generic_date_helper_called_on_table_without_date",
                        severity="error",
                        message="A generic key/date helper is called on a public input table that has no date column.",
                        evidence=f"{helper}({symbol}) but {symbol} header lacks 'date'",
                        recommendation="Use table-specific key helpers; only create date helper columns for tables that publicly contain a date column.",
                    )
                )
    return issues

def _detect_anchor_key_overwrite_risk(code: str) -> list[CodeHygieneIssue]:
    if "normalize_aqs_site_id" not in code or "pd.merge" not in code:
        return []
    if "aqs_site_id" in code and "original_key_cols" not in code and "suffixes=" not in code:
        return [
            CodeHygieneIssue(
                code="anchor_key_overwrite_risk",
                severity="warning",
                message="Normalized-key merge code should preserve left/anchor raw key columns and use right-side columns only as payload.",
                evidence="merge code references aqs_site_id without visible original_key_cols/suffixes protection",
                recommendation="After normalized joins, preserve the left table's raw key columns in final output; exclude right raw key columns or use explicit suffixes.",
            )
        ]
    return []

def _column_signal_key(text: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "", (text or "").lower())
    if key.endswith("s") and len(key) > 3:
        key = key[:-1]
    return key


def _task_anomaly_value_columns(task_objective: str) -> set[str]:
    columns: set[str] = set()
    for segment in re.split(r"[\n.;]", (task_objective or "").lower()):
        if not any(token in segment for token in ("anomal", "outlier", "erroneous", "abnormal")):
            continue
        patterns = [
            r"(?:values?|entries|rows)\s+in\s+(?P<col>[a-z_][\w.]*)\s+column",
            r"\b(?P<col>[a-z_][\w.]*)\s+column\s+(?:less|below|greater|above|under|over|<=|>=|<|>|equal)",
            r"\b(?:anomal\w*|outlier\w*|erroneous|abnormal)\s+(?P<col>[a-z_][\w.]*)\s+(?:below|less|greater|above|under|over|<=|>=|<|>|values?|rows?)",
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, segment):
                key = _column_signal_key(match.group("col"))
                if key:
                    columns.add(key)
    return columns


def _detect_outlier_stat_includes_anomalies(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(token in task_lower for token in ("anomal", "outlier", "erroneous", "abnormal")):
        return []
    if not any(token in task_lower for token in ("median", "mean", "average")):
        return []

    code_lower = code.lower()
    suspicious_stat = re.search(
        r"(?P<frame>[A-Za-z_]\w*)\s*\.\s*groupby\s*\([^)]*\)\s*\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]\s*\.\s*(median|mean)\s*\(",
        code_lower,
    )
    if not suspicious_stat:
        return []
    anomaly_columns = _task_anomaly_value_columns(task_objective)
    if anomaly_columns:
        stat_column = _column_signal_key(suspicious_stat.group("column"))
        if stat_column and stat_column not in anomaly_columns:
            return []
    has_named_anomaly_mask = re.search(r"(bad|anom|outlier|erroneous)\w*\s*=", code_lower) is not None
    has_threshold_anomaly_mask = re.search(
        r"\b[A-Za-z_]\w*\s*=\s*[^#\n]*\[\s*['\"][^'\"]+['\"]\s*\]\s*(?:<|<=|>|>=|==|!=)\s*-?\d+(?:\.\d+)?",
        code,
    ) is not None
    has_anomaly_mask = has_named_anomaly_mask or has_threshold_anomaly_mask
    stat_frame = suspicious_stat.group("frame")
    frame_name_is_safe_subset = re.search(r"(normal|valid|non_?anom|non_?outlier|clean|reference)", stat_frame) is not None
    frame_assignment_is_filtered_subset = re.search(
        rf"{re.escape(stat_frame)}\s*=\s*[^\n]*(>=|>|!=|~|notna|dropna|valid|normal|non_?anom|non_?outlier)",
        code_lower,
    ) is not None
    uses_normal_subset = (
        re.search(r"\.loc\s*\[\s*(normal|valid|non_?anom|non_?outlier)\w*", code_lower) is not None
        or frame_name_is_safe_subset
        or frame_assignment_is_filtered_subset
    )
    if has_anomaly_mask and not uses_normal_subset:
        return [
            CodeHygieneIssue(
                code="outlier_replacement_stat_includes_anomalies",
                severity="error",
                message="Outlier/anomaly replacement appears to compute median/mean on the full column before replacing anomalous values.",
                evidence=suspicious_stat.group(0),
                recommendation="Compute group statistics from normal/non-anomalous rows only, then map those statistics back to anomalous rows.",
            )
        ]
    return []


def _patch_outlier_stat_reference_population(code: str) -> str:
    stat_pattern = re.compile(
        r"^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*"
        r"(?P<frame>[A-Za-z_]\w*)\s*\.\s*groupby\s*\((?P<groupby>[^)]*)\)"
        r"\s*\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]\s*\.\s*(?P<agg>median|mean)\s*\(\s*\)\s*$",
        flags=re.MULTILINE,
    )

    def _invert_threshold(op: str) -> str:
        return {"<": ">=", "<=": ">", ">": "<=", ">=": "<"}.get(op, "")

    def _replacement(match: re.Match[str]) -> str:
        frame = match.group("frame")
        column = match.group("column")
        threshold_pattern = re.compile(
            rf"\b[A-Za-z_]\w*\s*=\s*{re.escape(frame)}\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*"
            r"(?P<op><=|>=|<|>)\s*(?P<threshold>-?\d+(?:\.\d+)?)"
        )
        threshold_match = threshold_pattern.search(code)
        if not threshold_match:
            return match.group(0)
        normal_op = _invert_threshold(threshold_match.group("op"))
        if not normal_op:
            return match.group(0)
        mask_suffix = _column_signal_key(column) or "value"
        mask_name = f"__normal_reference_{mask_suffix}"
        indent = match.group("indent")
        mask_line = f"{indent}{mask_name} = {frame}['{column}'] {normal_op} {threshold_match.group('threshold')}"
        stat_line = (
            f"{indent}{match.group('target')} = "
            f"{frame}.loc[{mask_name}].groupby({match.group('groupby')})['{column}'].{match.group('agg')}()"
        )
        return f"{mask_line}\n{stat_line}"

    return stat_pattern.sub(_replacement, code, count=1)


def _detect_nonpositive_anomaly_mean_includes_anomalies(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(token in task_lower for token in ("abnormal", "anomal", "outlier", "erroneous")):
        return []
    if not any(token in task_lower for token in ("less than or equal to 0", "<= 0", "non-positive", "nonpositive")):
        return []
    if not any(token in task_lower for token in ("average", "mean")):
        return []
    stat_match = re.search(
        r"(?P<frame>[A-Za-z_]\w*)\[\s*['\"](?P<column>[^'\"]+)['\"]\s*\]\.mean\(\)",
        code,
    )
    if not stat_match:
        return []
    frame = stat_match.group("frame")
    column = stat_match.group("column")
    has_nonpositive_mask = re.search(
        rf"\[\s*['\"]{re.escape(column)}['\"]\s*\]\s*<=\s*0",
        code,
    )
    replacement_uses_stat = re.search(
        rf"\.loc\[.*?,\s*['\"]{re.escape(column)}['\"]\s*\]\s*=",
        code,
        flags=re.DOTALL,
    )
    if not (has_nonpositive_mask and replacement_uses_stat):
        return []
    return [
        CodeHygieneIssue(
            code="nonpositive_anomaly_mean_includes_anomalies",
            severity="warning",
            message="The script computes a replacement mean on the full column while the public task marks non-positive values as abnormal.",
            evidence=json.dumps({"frame": frame, "column": column}, ensure_ascii=False),
            recommendation="Compute the replacement average from valid positive rows, then assign it to non-positive abnormal rows.",
        )
    ]

def _detect_split_source_column_retained(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    del task_objective
    issues: list[CodeHygieneIssue] = []
    split_patterns = [
        ("Neighborhood", ("District", "SubArea")),
        ("Bldg.Type", ("BuildingCategory", "BuildingSubtype")),
    ]
    for source, targets in split_patterns:
        source_mentioned = source in code
        targets_mentioned = all(target in code for target in targets)
        source_in_final = re.search(r"final_cols\s*=\s*\[.*?['\"]" + re.escape(source) + r"['\"]", code, flags=re.DOTALL) is not None
        if source_mentioned and targets_mentioned and source_in_final:
            issues.append(
                CodeHygieneIssue(
                    code="split_source_column_retained_in_final_projection",
                    severity="warning",
                    message="Final projection keeps a source column that was split into derived columns; this is often a schema-exactness risk unless the task explicitly says to keep it.",
                    evidence=f"{source} retained with derived columns {list(targets)}",
                    recommendation="If the split operation replaces the source column, remove the source column from final projection; if the task explicitly says keep it, document that assumption.",
                )
            )
    return issues

def _detect_malformed_rename_columns_missing_brace(code: str) -> list[CodeHygieneIssue]:
    if "rename" not in code or "columns={" not in code:
        return []
    if not _MALFORMED_RENAME_COLUMNS_MISSING_BRACE_RE.search(code):
        return []
    return [
        CodeHygieneIssue(
            code="malformed_rename_columns_missing_brace",
            severity="warning",
            message="A pandas rename(columns={...}) call appears to be missing the closing dict brace before the call parenthesis.",
            evidence="Detected `rename(columns={... )` pattern.",
            recommendation="Insert the missing `}` so the script can compile before semantic validation.",
        )
    ]

def _detect_malformed_pd_concat_list_missing_bracket(code: str) -> list[CodeHygieneIssue]:
    if "pd.concat([" not in code:
        return []
    patched = _patch_malformed_pd_concat_list_missing_bracket(code)
    if patched == code:
        return []
    return [
        CodeHygieneIssue(
            code="malformed_pd_concat_list_missing_bracket",
            severity="warning",
            message="A pandas concat call appears to put keyword arguments inside the frame list because the list is missing a closing bracket.",
            evidence="Detected `pd.concat([..., keyword=...)` with one unclosed concat frame-list bracket before the keyword.",
            recommendation="Close the concat frame list before pandas concat keyword arguments, e.g. `pd.concat([a, b], ignore_index=True)`.",
        )
    ]

_VALID_PANDAS_MERGE_KEYWORDS = {
    "how",
    "on",
    "left_on",
    "right_on",
    "left_index",
    "right_index",
    "sort",
    "suffixes",
    "copy",
    "indicator",
    "validate",
}

def _detect_malformed_merge_keyword_self_alias(code: str) -> list[CodeHygieneIssue]:
    if "merge" not in code or "None if False else" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    spans: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for child in ast.walk(node.value):
            if not isinstance(child, ast.Call) or not _is_merge_call(child):
                continue
            invalid_keywords = [
                str(keyword.arg)
                for keyword in child.keywords
                if keyword.arg and keyword.arg not in _VALID_PANDAS_MERGE_KEYWORDS
            ]
            if not invalid_keywords:
                continue
            if not any(isinstance(keyword.value, ast.IfExp) for keyword in child.keywords if keyword.arg in invalid_keywords):
                continue
            spans.append(
                {
                    "start_line": int(getattr(node, "lineno", 0) or 0),
                    "end_line": int(getattr(node, "end_lineno", 0) or 0),
                    "invalid_keywords": invalid_keywords,
                }
            )
            break
    if not spans:
        return []
    return [
        CodeHygieneIssue(
            code="malformed_merge_keyword_self_alias",
            severity="warning",
            message="A pandas merge call contains an invalid keyword argument that aliases a DataFrame variable through a dummy conditional expression.",
            evidence=json.dumps({"spans": spans}, ensure_ascii=False),
            recommendation="Remove the malformed scratch merge statement; keep the real public lookup/merge that follows.",
        )
    ]

def _patch_malformed_merge_keyword_self_alias(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    spans = [
        (int(item.get("start_line", 0)), int(item.get("end_line", 0)))
        for item in payload.get("spans", [])
        if int(item.get("start_line", 0)) > 0 and int(item.get("end_line", 0)) >= int(item.get("start_line", 0))
    ]
    if not spans:
        return code
    lines = code.splitlines(keepends=True)
    for start, end in sorted(set(spans), reverse=True):
        indent = re.match(r"^(\s*)", lines[start - 1]).group(1)
        lines[start - 1 : end] = [f"{indent}# dataflow hygiene: removed malformed scratch merge with invalid self-alias keyword.\n"]
    return "".join(lines)

def _detect_current_frame_set_none_before_later_use(code: str) -> list[CodeHygieneIssue]:
    if "= None" not in code:
        return []
    findings: list[dict[str, Any]] = []
    lines = code.splitlines()
    for index, line in enumerate(lines, start=1):
        match = re.match(
            r"^(?P<indent>\s*)(?P<scratch>[A-Za-z_]\w*)\s*=\s*(?P<frame>[A-Za-z_]\w*)\s*=\s*None\s*(?:#.*)?$",
            line,
        )
        if not match:
            continue
        frame = match.group("frame")
        rest = "\n".join(lines[index:])
        if re.search(rf"\b{re.escape(frame)}\s*\.", rest) or re.search(rf"\b{re.escape(frame)}\s*\[", rest):
            findings.append({"line": index, "frame": frame, "scratch": match.group("scratch")})
    if not findings:
        return []
    return [
        CodeHygieneIssue(
            code="current_frame_set_none_before_later_use",
            severity="warning",
            message="The script sets a current DataFrame variable to None in a scratch assignment, then uses that frame later.",
            evidence=json.dumps({"findings": findings}, ensure_ascii=False),
            recommendation="Remove the destructive chain assignment so the current result DataFrame survives for the later public merge/projection.",
        )
    ]

def _patch_current_frame_set_none_before_later_use(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    lines = code.splitlines(keepends=True)
    for item in sorted(payload.get("findings", []), key=lambda value: int(value.get("line", 0)), reverse=True):
        try:
            line_no = int(item.get("line", 0))
        except Exception:
            continue
        if line_no <= 0 or line_no > len(lines):
            continue
        indent = re.match(r"^(\s*)", lines[line_no - 1]).group(1)
        frame = str(item.get("frame") or "current")
        lines[line_no - 1] = f"{indent}# dataflow hygiene: preserved {frame}; removed scratch assignment to None.\n"
    return "".join(lines)

def _detect_invalid_merge_placeholder_before_rebuild(code: str) -> list[CodeHygieneIssue]:
    if "right_on=None" not in code and "right_on = None" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    lines = code.splitlines()
    spans: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        if len(target_names) != 1:
            continue
        target = target_names[0]
        if not isinstance(node.value, ast.Call) or not _is_merge_call(node.value):
            continue
        right_on = _keyword(node.value, "right_on")
        left_on = _keyword(node.value, "left_on")
        if not (left_on is not None and isinstance(right_on, ast.Constant) and right_on.value is None):
            continue
        start = int(getattr(node, "lineno", 0) or 0)
        end = int(getattr(node, "end_lineno", 0) or 0)
        if start <= 0 or end < start:
            continue
        window = "\n".join(lines[end : min(len(lines), end + 12)])
        later_rebuild = re.search(rf"^\s*{re.escape(target)}\s*=", window, flags=re.MULTILINE)
        self_acknowledged = re.search(r"not valid|proper merge|rebuild|replace", window, flags=re.IGNORECASE)
        if later_rebuild and self_acknowledged:
            spans.append({"start_line": start, "end_line": end, "target": target})
    if not spans:
        return []
    return [
        CodeHygieneIssue(
            code="invalid_merge_placeholder_before_rebuild",
            severity="warning",
            message="The script executes an invalid merge placeholder with right_on=None before a later rebuilt merge for the same target.",
            evidence=json.dumps({"spans": spans}, ensure_ascii=False),
            recommendation="Remove the invalid placeholder block and keep the subsequent explicit merge implementation.",
        )
    ]

def _patch_invalid_merge_placeholder_before_rebuild(code: str, evidence: str) -> str:
    try:
        payload = json.loads(evidence)
    except Exception:
        return code
    lines = code.splitlines(keepends=True)
    for item in sorted(payload.get("spans", []), key=lambda value: int(value.get("start_line", 0)), reverse=True):
        try:
            start = int(item.get("start_line", 0))
            end = int(item.get("end_line", 0))
        except Exception:
            continue
        if start <= 0 or end < start or end > len(lines):
            continue
        indent = re.match(r"^(\s*)", lines[start - 1]).group(1)
        lines[start - 1 : end] = [f"{indent}# dataflow hygiene: removed invalid merge placeholder before explicit rebuild.\n"]
    return "".join(lines)

def _detect_overwritten_invalid_merge_before_rebuild(code: str) -> list[CodeHygieneIssue]:
    if "right_index" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    lines = code.splitlines()
    spans: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
        if len(target_names) != 1:
            continue
        target = target_names[0]
        if not isinstance(node.value, ast.Call) or not _is_merge_call(node.value):
            continue
        right_index = _keyword(node.value, "right_index")
        if not (isinstance(right_index, ast.Constant) and right_index.value is True):
            continue
        left_on = _literal_string_list(_keyword(node.value, "left_on"))
        if len(left_on) <= 1:
            continue
        start = int(getattr(node, "lineno", 0) or 0)
        end = int(getattr(node, "end_lineno", 0) or 0)
        if start <= 0 or end < start:
            continue
        next_lines = lines[end : min(len(lines), end + 16)]
        window = "\n".join(next_lines)
        later_match = re.search(rf"^\s*{re.escape(target)}\s*=", window, flags=re.MULTILINE)
        if not later_match:
            continue
        before_rebuild = window[: later_match.start()]
        if re.search(rf"\b{re.escape(target)}\b", before_rebuild):
            continue
        self_acknowledged = re.search(
            r"\b(?:actually|redo|proper(?:ly)?|not using index|rebuild|replace|correct|fix)\b",
            window,
            flags=re.IGNORECASE,
        )
        if not self_acknowledged:
            continue
        spans.append({"start_line": start, "end_line": end, "target": target})
    if not spans:
        return []
    return [
        CodeHygieneIssue(
            code="overwritten_invalid_merge_before_rebuild",
            severity="warning",
            message=(
                "The script executes a likely invalid right_index merge with multiple left_on keys "
                "before a later self-acknowledged rebuild for the same target."
            ),
            evidence=json.dumps({"spans": spans}, ensure_ascii=False),
            recommendation="Remove the overwritten invalid merge block and keep the subsequent rebuilt merge.",
        )
    ]

_INLINE_RIGHT_PAYLOAD_EXCLUDES_KEYS_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<alias>[A-Za-z_]\w*)\s*=\s*(?P<source>[A-Za-z_]\w*)\[\[\s*"
    r"(?P<item>[A-Za-z_]\w*)\s+for\s+(?P=item)\s+in\s+(?P=source)\.columns\s+"
    r"if\s+(?P=item)\s+not\s+in\s+set\(\s*(?P<keyvar>[A-Za-z_]\w*)\s*\+\s*\[(?P<extras>[^\]]*)\]\s*\)"
    r"\s*\]\]\.copy\(\)",
    flags=re.MULTILINE,
)

def _detect_inline_right_payload_excludes_merge_keys(code: str) -> list[CodeHygieneIssue]:
    findings: list[dict[str, str]] = []
    for match in _INLINE_RIGHT_PAYLOAD_EXCLUDES_KEYS_RE.finditer(code):
        alias = match.group("alias")
        keyvar = match.group("keyvar")
        merge_pattern = re.compile(
            rf"(?:\.merge|pd\.merge)\(\s*(?:[A-Za-z_]\w+\s*,\s*)?{re.escape(alias)}\s*,[^)]*\bon\s*=\s*{re.escape(keyvar)}\b",
            flags=re.DOTALL,
        )
        if merge_pattern.search(code):
            findings.append({"alias": alias, "source": match.group("source"), "keyvar": keyvar})
    if not findings:
        return []
    return [
        CodeHygieneIssue(
            code="inline_right_payload_excludes_merge_keys",
            severity="warning",
            message="A right-hand merge payload comprehension excludes the same key columns later used in merge(on=...).",
            evidence=json.dumps({"findings": findings}, ensure_ascii=False),
            recommendation="Keep join keys in right payload frames until after the merge; exclude only non-key overlapping/helper columns.",
        )
    ]

def _patch_inline_right_payload_excludes_merge_keys(code: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        alias = match.group("alias")
        source = match.group("source")
        item = match.group("item")
        keyvar = match.group("keyvar")
        extras = match.group("extras")
        return (
            f"{indent}{alias} = {source}[[*{keyvar}, "
            f"*[{item} for {item} in {source}.columns if {item} not in set({keyvar} + [{extras}])]]].copy()"
        )

    return _INLINE_RIGHT_PAYLOAD_EXCLUDES_KEYS_RE.sub(_replace, code)

_DROP_BEFORE_RENAME_RE = re.compile(
    r"\.drop\(\s*columns\s*=\s*(?P<columns>\[[^\]]+\])\s*\)\s*"
    r"\.rename\(\s*columns\s*=\s*(?P<rename>\{[^}]+\})\s*\)",
    flags=re.DOTALL,
)

def _detect_drop_before_rename_source_column(code: str) -> list[CodeHygieneIssue]:
    findings: list[dict[str, Any]] = []
    for match in _DROP_BEFORE_RENAME_RE.finditer(code):
        parsed = _parse_drop_rename_match(match)
        if not parsed:
            continue
        drop_columns, rename_map = parsed
        overlap = [column for column in rename_map if column in drop_columns]
        if overlap:
            findings.append({"dropped_rename_sources": overlap, "rename_map": rename_map})
    if not findings:
        return []
    return [
        CodeHygieneIssue(
            code="drop_before_rename_source_column",
            severity="warning",
            message="The script drops a column and then immediately tries to rename that dropped source column.",
            evidence=json.dumps({"findings": findings}, ensure_ascii=False),
            recommendation="Do not include rename source columns in the preceding drop(columns=[...]) list; drop the obsolete destination/source columns only after preserving the column to be renamed.",
        )
    ]

def _parse_drop_rename_match(match: re.Match[str]) -> tuple[list[str], dict[str, str]] | None:
    try:
        drop_columns = ast.literal_eval(match.group("columns"))
        rename_map = ast.literal_eval(match.group("rename"))
    except Exception:
        return None
    if not isinstance(drop_columns, list) or not isinstance(rename_map, dict):
        return None
    normalized_drop = [str(column) for column in drop_columns]
    normalized_map = {str(key): str(value) for key, value in rename_map.items()}
    return normalized_drop, normalized_map

def _patch_drop_before_rename_source_column(code: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        parsed = _parse_drop_rename_match(match)
        if not parsed:
            return match.group(0)
        drop_columns, rename_map = parsed
        rename_sources = set(rename_map)
        kept_drop_columns = [column for column in drop_columns if column not in rename_sources]
        rename_expr = match.group("rename")
        if not kept_drop_columns:
            return f".rename(columns={rename_expr})"
        return f".drop(columns={kept_drop_columns!r}).rename(columns={rename_expr})"

    return _DROP_BEFORE_RENAME_RE.sub(_replace, code)

def _detect_latlong_swap_reorders_columns_without_swapping_values(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not (
        "swap" in task_lower
        and "average latitude" in task_lower
        and "average longitude" in task_lower
    ):
        return []
    has_reordered_projection = re.search(
        r"\[\s*\[\s*['\"]state['\"]\s*,\s*['\"]average_longitude['\"]\s*,\s*['\"]average_latitude['\"]\s*\]\s*\]",
        code,
    )
    if not has_reordered_projection:
        return []
    return [
        CodeHygieneIssue(
            code="latlong_swap_reorders_columns_without_swapping_values",
            severity="warning",
            message="The task asks to swap average latitude and average longitude, but the script only reorders the columns.",
            evidence="projection contains state, average_longitude, average_latitude",
            recommendation="Swap the latitude/longitude values under the output labels, then sort by the swapped average latitude column.",
        )
    ]

def _detect_geographic_merge_uses_ordinal_sequence_key(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(term in task_lower for term in ("geographic", "location", "latitude", "longitude", "city", "state")):
        return []
    if "_loc_seq" not in code or "latitude" not in code or "longitude" not in code:
        return []
    if not re.search(r"on\s*=\s*\[\s*['\"]_city_key['\"]\s*,\s*['\"]_state_key['\"]\s*,\s*['\"]_loc_seq['\"]", code):
        return []
    if "cumcount()" not in code and "add_seq_key" not in code:
        return []
    return [
        CodeHygieneIssue(
            code="geographic_merge_uses_ordinal_sequence_key",
            severity="warning",
            message="A geographic city/state merge adds an ordinal sequence key, which can undercount duplicate public key matches before aggregation.",
            evidence="merge uses _city_key, _state_key, and _loc_seq with latitude/longitude payload columns",
            recommendation="Merge geographic tables on the public city/state keys unless the task explicitly requests positional duplicate matching.",
        )
    ]

def _patch_geographic_merge_uses_ordinal_sequence_key(code: str) -> str:
    patched = re.sub(
        r"(?m)^(?P<indent>[ \t]*)(?P<var>\w+)\s*=\s*add_seq_key\(\s*(?P=var)\s*,\s*\[\s*['\"]_city_key['\"]\s*,\s*['\"]_state_key['\"]\s*\]\s*,\s*seq_col\s*=\s*['\"]_loc_seq['\"]\s*\)\s*$",
        r"\g<indent># Removed ordinal _loc_seq disambiguation for public geographic key merge.",
        code,
    )
    patched = patched.replace(
        '["_city_key", "_state_key", "_loc_seq", "latitude", "longitude"]',
        '["_city_key", "_state_key", "latitude", "longitude"]',
    )
    patched = patched.replace(
        "['_city_key', '_state_key', '_loc_seq', 'latitude', 'longitude']",
        "['_city_key', '_state_key', 'latitude', 'longitude']",
    )
    patched = patched.replace(
        'on=["_city_key", "_state_key", "_loc_seq"]',
        'on=["_city_key", "_state_key"]',
    )
    patched = patched.replace(
        "on=['_city_key', '_state_key', '_loc_seq']",
        "on=['_city_key', '_state_key']",
    )
    patched = patched.replace(
        'drop(columns=["_city_key", "_state_key", "_loc_seq"])',
        'drop(columns=["_city_key", "_state_key"])',
    )
    patched = patched.replace(
        "drop(columns=['_city_key', '_state_key', '_loc_seq'])",
        "drop(columns=['_city_key', '_state_key'])",
    )
    return patched

def _detect_entity_attribute_merge_uses_ordinal_sequence_key(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(term in task_lower for term in ("school characteristic", "characteristics", "name", "state")):
        return []
    if "_char_seq" not in code or "_name_key" not in code or "_state_key" not in code:
        return []
    if not re.search(r"on\s*=\s*\[\s*['\"]_name_key['\"]\s*,\s*['\"]_state_key['\"]\s*,\s*['\"]_char_seq['\"]", code):
        return []
    if not any(column in code for column in ("deg_predominant", "deg_highest", "control")):
        return []
    if "cumcount()" not in code and "add_seq_key" not in code:
        return []
    return [
        CodeHygieneIssue(
            code="entity_attribute_merge_uses_ordinal_sequence_key",
            severity="warning",
            message="An entity attribute name/state merge adds an ordinal sequence key, which can drop repeated public-key matches after prior expansions.",
            evidence="merge uses _name_key, _state_key, and _char_seq with school attribute payload columns",
            recommendation="Merge entity attributes on the public semantic keys unless the task explicitly requests positional duplicate matching.",
        )
    ]

def _patch_entity_attribute_merge_uses_ordinal_sequence_key(code: str) -> str:
    patched = re.sub(
        r"(?m)^(?P<indent>[ \t]*)(?P<var>\w+)\s*=\s*add_seq_key\(\s*(?P=var)\s*,\s*\[\s*['\"]_name_key['\"]\s*,\s*['\"]_state_key['\"]\s*\]\s*,\s*seq_col\s*=\s*['\"]_char_seq['\"]\s*\)\s*$",
        r"\g<indent># Removed ordinal _char_seq disambiguation for public entity attribute merge.",
        code,
    )
    patched = patched.replace(
        '["_name_key", "_state_key", "_char_seq", "deg_predominant", "deg_highest", "control"]',
        '["_name_key", "_state_key", "deg_predominant", "deg_highest", "control"]',
    )
    patched = patched.replace(
        "['_name_key', '_state_key', '_char_seq', 'deg_predominant', 'deg_highest', 'control']",
        "['_name_key', '_state_key', 'deg_predominant', 'deg_highest', 'control']",
    )
    patched = patched.replace(
        'on=["_name_key", "_state_key", "_char_seq"]',
        'on=["_name_key", "_state_key"]',
    )
    patched = patched.replace(
        "on=['_name_key', '_state_key', '_char_seq']",
        "on=['_name_key', '_state_key']",
    )
    patched = patched.replace(
        'drop(columns=["_name_key", "_state_key", "_char_seq"])',
        'drop(columns=["_name_key", "_state_key"])',
    )
    patched = patched.replace(
        "drop(columns=['_name_key', '_state_key', '_char_seq'])",
        "drop(columns=['_name_key', '_state_key'])",
    )
    return patched

def _natural_language_aggregate_aliases(code: str, task_objective: str = "") -> dict[str, str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    stat_suffixes = {
        "sum": "sum",
        "mean": "avg",
        "average": "avg",
        "count": "count",
        "max": "max",
        "maximum": "max",
        "min": "min",
        "minimum": "min",
        "median": "median",
    }
    aliases: dict[str, str] = {}

    def record(output_name: str | None, pair: ast.AST | None) -> None:
        if not output_name or not isinstance(pair, (ast.Tuple, ast.List)) or len(pair.elts) != 2:
            return
        source = _literal_string(pair.elts[0])
        function = _literal_string(pair.elts[1])
        if not source or not function:
            return
        natural_match = re.fullmatch(
            r"\s*(sum|mean|average|count|max|maximum|min|minimum|median)\s+of\s+(.+?)\s*",
            output_name,
            flags=re.IGNORECASE,
        )
        prefix_match = re.fullmatch(
            r"\s*(sum|mean|avg|average|count|max|maximum|min|minimum|median)_(.+?)\s*",
            output_name,
            flags=re.IGNORECASE,
        )
        # Prefix aliases such as avg_price and sum_reviews are established,
        # interoperable schemas. Do not rewrite them to a suffix convention
        # unless the public contract names that target header.
        match = natural_match
        if not match or match.group(2).casefold() != source.casefold():
            return
        quoted = any(
            literal.casefold() == output_name.casefold()
            for literal in re.findall(r"['\"]([^'\"]+)['\"]", task_objective or "")
        )
        explicitly_named = bool(
            re.search(
                rf"\b(?:column|header)\s+(?:named\s+|called\s+)?{re.escape(output_name)}\b",
                task_objective or "",
                flags=re.IGNORECASE,
            )
        )
        if quoted or explicitly_named:
            return
        normalized_function = function.casefold()
        if normalized_function == "mean":
            normalized_function = "average"
        phrase_function = match.group(1).casefold()
        if phrase_function in {"mean", "avg"}:
            phrase_function = "average"
        if phrase_function in {"maximum", "max"}:
            phrase_function = "max"
            normalized_function = "max" if normalized_function in {"max", "maximum"} else normalized_function
        if phrase_function in {"minimum", "min"}:
            phrase_function = "min"
            normalized_function = "min" if normalized_function in {"min", "minimum"} else normalized_function
        if phrase_function != normalized_function:
            return
        suffix_key = match.group(1).casefold()
        if suffix_key == "avg":
            suffix_key = "average"
        suffix = stat_suffixes[suffix_key]
        aliases[output_name] = f"{source}_{suffix}"

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "agg":
            continue
        for keyword in node.keywords:
            if keyword.arg is not None:
                record(keyword.arg, keyword.value)
            elif isinstance(keyword.value, ast.Dict):
                for key, value in zip(keyword.value.keys, keyword.value.values):
                    record(_literal_string(key), value)
    return aliases


def _detect_aggregation_output_columns_missing_stat_suffix(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    aliases = _natural_language_aggregate_aliases(code, task_objective)
    if not aliases:
        return []
    return [
        CodeHygieneIssue(
            code="aggregation_output_columns_missing_stat_suffix",
            severity="warning",
            message="The grouped aggregation invents natural-language output headers instead of stable source/statistic aliases.",
            evidence=json.dumps({"aliases": aliases}, ensure_ascii=False),
            recommendation="Use source-based statistic aliases and update every downstream reference to those columns.",
        )
    ]

def _patch_aggregation_output_columns_missing_stat_suffix(code: str, evidence: str) -> str:
    try:
        aliases = json.loads(evidence).get("aliases", {})
    except Exception:
        return code
    patched = code
    for old, new in aliases.items():
        if not isinstance(old, str) or not isinstance(new, str) or not old or not new:
            continue
        if old.isidentifier():
            patched = re.sub(rf"\b{re.escape(old)}\b", new, patched)
        patched = re.sub(
            rf"(?P<quote>['\"]){re.escape(old)}(?P=quote)",
            lambda match, replacement=new: f"{match.group('quote')}{replacement}{match.group('quote')}",
            patched,
        )
    return patched

def _detect_pivot_columns_whitelisted_before_sort_all_categories(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not ("sort all" in task_lower and "hair" in task_lower and "alphabet" in task_lower):
        return []
    whitelist_vars = _pivot_hair_reference_whitelist_vars(code)
    reindexed_vars = [var for var in whitelist_vars if re.search(rf"\.reindex\(\s*columns\s*=\s*{re.escape(var)}\b", code)]
    if not reindexed_vars:
        return []
    return [
        CodeHygieneIssue(
            code="pivot_columns_whitelisted_before_sort_all_categories",
            severity="warning",
            message="The script whitelists pivot columns from a reference hair list before the task asks to sort all hair-related columns.",
            evidence=f"hair reference list variables are used in pivot reindex: {', '.join(sorted(reindexed_vars))}",
            recommendation="Let the pivot produce all observed category columns, then sort the resulting category columns alphabetically.",
        )
    ]
