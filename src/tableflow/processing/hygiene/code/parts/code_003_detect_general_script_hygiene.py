# General script hygiene detectors and bounded syntax repairs.
def _detect_input_path_joined_with_own_basename(code: str) -> list[CodeHygieneIssue]:
    if _patch_input_path_joined_with_own_basename(code) == code:
        return []
    return [
        CodeHygieneIssue(
            code="input_path_joined_with_own_basename",
            severity="error",
            message="Generated script appends the basename of --input to the same input path.",
            evidence="found os.path.join(args.input, os.path.basename(args.input))",
            recommendation="Use args.input directly; joining a path to its own basename produces a duplicated path.",
        )
    ]


def _patch_input_path_joined_with_own_basename(code: str) -> str:
    return re.sub(
        r"os\.path\.join\(\s*(?P<input>args\.input)\s*,\s*"
        r"os\.path\.basename\(\s*(?P=input)\s*\)\s*\)",
        r"\g<input>",
        code,
    )


def _detect_openpyxl_axis_crosses_auto_value(code: str) -> list[CodeHygieneIssue]:
    if re.search(r"\.crosses\s*=\s*(['\"])auto\1", code) is None:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_axis_crosses_auto_value",
            severity="error",
            message="Generated chart code uses an unsupported openpyxl axis crosses value.",
            evidence="found .crosses = 'auto'",
            recommendation="Use openpyxl's supported autoZero axis-crossing value.",
        )
    ]


def _patch_openpyxl_axis_crosses_auto_value(code: str) -> str:
    return re.sub(r"(\.crosses\s*=\s*)(['\"])auto\2", r"\1\2autoZero\2", code)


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
            recommendation="Comment out generated workbook self-assertions and rely on external post-finalization workbook validation.",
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
    if not _openpyxl_direct_value_write_lines(code):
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
    if not _workbook_hygiene_v2_enabled():
        return re.sub(
            r"^(?P<indent>[ \t]*)(?P<var>cell|dst|target|target_cell|out_cell)\.value\s*=\s*(?P<expr>.+)$",
            r"\g<indent>_dataflow_write_cell_value(\g<var>, \g<expr>)",
            patched,
            flags=re.MULTILINE,
        )
    direct_write_lines = _openpyxl_direct_value_write_lines(patched)
    lines = patched.splitlines(keepends=True)
    assignment = re.compile(
        r"^(?P<indent>[ \t]*)(?P<target>"
        r"(?:cell|dst|target|target_cell|out_cell)|"
        r"[A-Za-z_]\w*\.cell\([^\n]+\))"
        r"\.value\s*=\s*(?P<rhs>.+)$"
    )
    for line_number in direct_write_lines:
        line = lines[line_number - 1]
        newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        match = assignment.match(line[: -len(newline)] if newline else line)
        if match is None:
            continue
        expression, comment_suffix = _split_python_comment(match.group("rhs"))
        lines[line_number - 1] = (
            f"{match.group('indent')}_dataflow_write_cell_value("
            f"{match.group('target')}, {expression}){comment_suffix}{newline}"
        )
    return "".join(lines)


def _split_python_comment(rhs: str) -> tuple[str, str]:
    """Split a trailing Python comment without treating ``#`` in strings as one."""

    try:
        tokens = tokenize.generate_tokens(io.StringIO(rhs).readline)
        comment = next((token for token in tokens if token.type == tokenize.COMMENT), None)
    except (IndentationError, tokenize.TokenError):
        comment = None
    if comment is None:
        return rhs.rstrip(), ""
    column = int(comment.start[1])
    expression = rhs[:column].rstrip()
    return expression, rhs[len(expression) :]


def _openpyxl_direct_value_write_lines(code: str) -> list[int]:
    """Find direct writes outside the sanitizer helper itself.

    Model-generated scripts sometimes already contain
    ``_dataflow_write_cell_value``. Rewriting the helper's own assignment into
    a call to itself creates unbounded recursion, so its body is a protected
    implementation boundary.
    """

    target_pattern = r"(?:cell|dst|target|target_cell|out_cell)"
    if _workbook_hygiene_v2_enabled():
        target_pattern = (
            rf"(?:{target_pattern}|[A-Za-z_]\w*\.cell\([^\n]+\))"
        )
    pattern = re.compile(
        rf"^[ \t]*{target_pattern}\.value\s*=",
        flags=re.MULTILINE,
    )
    matches = list(pattern.finditer(code))
    if not _workbook_hygiene_v2_enabled():
        return [code.count("\n", 0, match.start()) + 1 for match in matches]

    protected: set[int] = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_dataflow_write_cell_value":
                protected.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))

    return [
        code.count("\n", 0, match.start()) + 1
        for match in matches
        if code.count("\n", 0, match.start()) + 1 not in protected
    ]


def _workbook_hygiene_v2_enabled() -> bool:
    return os.getenv("DF_PROCESSING_SDK_WORKBOOK_HYGIENE_V2", "1").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    }


def _detect_openpyxl_defined_names_legacy_api(code: str) -> list[CodeHygieneIssue]:
    if not _workbook_hygiene_v2_enabled():
        return []
    patterns = (
        r"\.defined_names\.definedName\b",
        r"\[\s*(?P<item>[A-Za-z_]\w*)\.name\s+for\s+(?P=item)\s+in\s+"
        r"[A-Za-z_]\w*\.defined_names\s*\]",
        r"for\s+(?P<loop>[A-Za-z_]\w*)\s+in\s+[A-Za-z_]\w*\.defined_names\s*:"
        r"\s*\n[ \t]+[^\n]*\b(?P=loop)\.(?:name|value|destinations)\b",
    )
    if not any(re.search(pattern, code) for pattern in patterns):
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_defined_names_legacy_api",
            severity="error",
            message="Generated code assumes the pre-3.1 openpyxl defined-name collection API.",
            evidence="defined_names.definedName or iteration treating mapping keys as DefinedName objects",
            recommendation="Iterate workbook.defined_names.values() for definition objects, or the mapping keys for names.",
        )
    ]


def _patch_openpyxl_defined_names_legacy_api(code: str) -> str:
    patched = re.sub(
        r"\.defined_names\.definedName\b",
        ".defined_names.values()",
        code,
    )
    patched = re.sub(
        r"\[\s*(?P<item>[A-Za-z_]\w*)\.name\s+for\s+(?P=item)\s+in\s+"
        r"(?P<workbook>[A-Za-z_]\w*)\.defined_names\s*\]",
        r"list(\g<workbook>.defined_names)",
        patched,
    )

    loop_pattern = re.compile(
        r"(?P<header>for\s+(?P<item>[A-Za-z_]\w*)\s+in\s+"
        r"(?P<workbook>[A-Za-z_]\w*)\.defined_names)(?P<colon>\s*:)"
        r"(?P<body>\s*\n[ \t]+[^\n]*\b(?P=item)\.(?:name|value|destinations)\b)"
    )
    return loop_pattern.sub(
        lambda match: (
            f"for {match.group('item')} in "
            f"{match.group('workbook')}.defined_names.values()"
            f"{match.group('colon')}{match.group('body')}"
        ),
        patched,
    )


def _detect_openpyxl_coordinate_from_string_import(code: str) -> list[CodeHygieneIssue]:
    if not _workbook_hygiene_v2_enabled():
        return []
    if not re.search(
        r"^from\s+openpyxl\.utils\s+import\s+[^\n]*\bcoordinate_from_string\b",
        code,
        flags=re.MULTILINE,
    ):
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_coordinate_from_string_import",
            severity="error",
            message="coordinate_from_string is imported from openpyxl.utils instead of openpyxl.utils.cell.",
            evidence="invalid openpyxl.utils import",
            recommendation="Import coordinate_from_string from openpyxl.utils.cell.",
        )
    ]


def _patch_openpyxl_coordinate_from_string_import(code: str) -> str:
    lines = code.splitlines(keepends=True)
    patched: list[str] = []
    for line in lines:
        match = re.match(
            r"^(?P<indent>[ \t]*)from\s+openpyxl\.utils\s+import\s+(?P<names>[^\n]+)(?P<newline>\r?\n)?$",
            line,
        )
        if match is None:
            patched.append(line)
            continue
        names = [item.strip() for item in match.group("names").split(",")]
        if "coordinate_from_string" not in names:
            patched.append(line)
            continue
        remaining = [item for item in names if item != "coordinate_from_string"]
        newline = match.group("newline") or ""
        if remaining:
            patched.append(
                f"{match.group('indent')}from openpyxl.utils import {', '.join(remaining)}{newline}"
            )
        patched.append(
            f"{match.group('indent')}from openpyxl.utils.cell import coordinate_from_string{newline}"
        )
    return "".join(patched)


def _detect_openpyxl_workbook_get(code: str) -> list[CodeHygieneIssue]:
    if not _workbook_hygiene_v2_enabled():
        return []
    if not re.search(
        r"\b(?:wb|workbook)\.get\(\s*(['\"])[^'\"\n]+\1\s*\)",
        code,
    ):
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_workbook_get",
            severity="error",
            message="Generated code calls dict.get on an openpyxl Workbook.",
            evidence="wb.get(<literal sheet name>)",
            recommendation="Use a sheet-name membership check followed by workbook[sheet_name].",
        )
    ]


def _patch_openpyxl_workbook_get(code: str) -> str:
    return re.sub(
        r"\b(?P<workbook>wb|workbook)\.get\(\s*(?P<name>(?P<quote>['\"])[^'\"\n]+(?P=quote))\s*\)",
        r"(\g<workbook>[\g<name>] if \g<name> in \g<workbook>.sheetnames else None)",
        code,
    )


_OPENPYXL_ACCOUNTING_USD_FORMAT = (
    '_("$"* #,##0.00_);_("$"* \\(#,##0.00\\);_("$"* "-"??_);_(@_)'
)


def _detect_openpyxl_missing_accounting_number_format_constant(
    code: str,
) -> list[CodeHygieneIssue]:
    if not _workbook_hygiene_v2_enabled():
        return []
    if re.search(r"\bnumbers\.FORMAT_ACCOUNTING_USD\b", code) is None:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_missing_accounting_number_format_constant",
            severity="error",
            message=(
                "Generated code references FORMAT_ACCOUNTING_USD, which is not "
                "exported by supported openpyxl releases."
            ),
            evidence="numbers.FORMAT_ACCOUNTING_USD",
            recommendation=(
                "Use an explicit Excel accounting number-format string so the "
                "script is independent of a nonexistent library constant."
            ),
        )
    ]


def _patch_openpyxl_missing_accounting_number_format_constant(code: str) -> str:
    return re.sub(
        r"\bnumbers\.FORMAT_ACCOUNTING_USD\b",
        lambda _match: repr(_OPENPYXL_ACCOUNTING_USD_FORMAT),
        code,
    )


def _detect_openpyxl_chart_api_compatibility(code: str) -> list[CodeHygieneIssue]:
    if not _workbook_hygiene_v2_enabled():
        return []
    patterns = (
        r"^from\s+openpyxl\.drawing\.colors\s+import\s+RGBColor\s*$",
        r"^from\s+openpyxl\.chart\.series\s+import\s+[^\n]*\b(?:SeriesFactory|Series)\b",
        r"^from\s+openpyxl\.chart\.data_table\s+import\s+DataTable\s*$",
        r"\.majorGridlines\s*=\s*True\b",
        r"\.solidFill\s*=\s*SolidColorFillProperties\(\)\s*\n"
        r"[ \t]*[^\n]+\.solidFill\.schemeClr\s*=\s*ColorChoice\(",
        r"\.solidFill\s*=\s*SolidColorFillProperties\(\s*ColorChoice\(",
        r"=\s*GraphicalProperties\(\)\s*\n[ \t]*[A-Za-z_]\w*\.idx\s*=",
    )
    matched = [
        pattern
        for pattern in patterns
        if re.search(pattern, code, flags=re.MULTILINE)
    ]
    if not matched:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_chart_api_compatibility",
            severity="error",
            message="Generated chart code imports an API from an incompatible openpyxl module.",
            evidence=f"incompatible_import_count={len(matched)}",
            recommendation="Use the public chart factory and the openpyxl 3.1 module locations.",
        )
    ]


def _patch_openpyxl_chart_api_compatibility(code: str) -> str:
    lines: list[str] = []
    for line in code.splitlines(keepends=True):
        match = re.match(
            r"^(?P<indent>[ \t]*)from\s+openpyxl\.chart\.series\s+import\s+"
            r"(?P<names>[^\r\n]+)(?P<newline>\r?\n)?$",
            line,
        )
        if match is None:
            lines.append(line)
            continue
        names = [item.strip() for item in match.group("names").split(",")]
        moved = [item for item in names if item in {"Series", "SeriesFactory"}]
        if not moved:
            lines.append(line)
            continue
        newline = match.group("newline") or ""
        remaining = [item for item in names if item not in moved]
        if remaining:
            lines.append(
                f"{match.group('indent')}from openpyxl.chart.series import "
                f"{', '.join(remaining)}{newline}"
            )
        if "Series" in moved:
            lines.append(f"{match.group('indent')}from openpyxl.chart import Series{newline}")
        if "SeriesFactory" in moved:
            lines.append(
                f"{match.group('indent')}from openpyxl.chart.series_factory "
                f"import SeriesFactory{newline}"
            )
    patched = "".join(lines)
    patched = re.sub(
        r"^from\s+openpyxl\.chart\.data_table\s+import\s+DataTable\s*$",
        "from openpyxl.chart.plotarea import DataTable",
        patched,
        flags=re.MULTILINE,
    )
    data_point_pattern = re.compile(
        r"^(?P<indent>[ \t]*)(?P<var>[A-Za-z_]\w*)\s*=\s*"
        r"GraphicalProperties\(\)\s*\r?\n"
        r"(?P=indent)(?P=var)\.idx\s*=\s*(?P<index>[^\r\n]+)\r?\n"
        r"(?P=indent)(?P=var)\.solidFill\s*=\s*(?P<color>[^\r\n]+)$",
        flags=re.MULTILINE,
    )
    if data_point_pattern.search(patched):
        patched = data_point_pattern.sub(
            r"\g<indent>\g<var> = DataPoint(idx=\g<index>)\n"
            r"\g<indent>\g<var>.graphicalProperties.solidFill = \g<color>",
            patched,
        )
        if not re.search(
            r"^from\s+openpyxl\.chart\.marker\s+import\s+[^\n]*\bDataPoint\b",
            patched,
            flags=re.MULTILINE,
        ):
            patched = "from openpyxl.chart.marker import DataPoint\n" + patched
    patched = re.sub(
        r"(?P<prefix>\.solidFill\s*=\s*)SolidColorFillProperties\(\s*"
        r"ColorChoice\((?P<choice>[^\n]*)\)\s*\)",
        r"\g<prefix>ColorChoice(\g<choice>)",
        patched,
    )
    if re.search(r"\.majorGridlines\s*=\s*True\b", patched):
        patched = re.sub(
            r"(\.majorGridlines\s*=\s*)True\b",
            r"\1ChartLines()",
            patched,
        )
        if not re.search(
            r"^from\s+openpyxl\.chart\.axis\s+import\s+[^\n]*\bChartLines\b",
            patched,
            flags=re.MULTILINE,
        ):
            patched = "from openpyxl.chart.axis import ChartLines\n" + patched
    patched = re.sub(
        r"^(?P<indent>[ \t]*)(?P<owner>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)"
        r"\.solidFill\s*=\s*SolidColorFillProperties\(\)\s*\r?\n"
        r"(?P=indent)(?P=owner)\.solidFill\.schemeClr\s*=\s*"
        r"ColorChoice\((?P<choice>[^\n]*)\)\s*$",
        r"\g<indent>\g<owner>.solidFill = ColorChoice(\g<choice>)",
        patched,
        flags=re.MULTILINE,
    )
    rgb_import = re.compile(
        r"^from\s+openpyxl\.drawing\.colors\s+import\s+RGBColor\s*$",
        flags=re.MULTILINE,
    )
    if rgb_import.search(patched):
        helper = (
            "def RGBColor(red, green, blue):\n"
            "    return f'{int(red):02X}{int(green):02X}{int(blue):02X}'"
        )
        patched = rgb_import.sub(helper, patched)
    return patched


def _openpyxl_series_title_assignment_lines(code: str) -> list[int]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    result: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Attribute):
            continue
        target = targets[0]
        if target.attr != "title":
            continue
        owner = target.value
        is_chart_series = (
            isinstance(owner, ast.Subscript)
            and isinstance(owner.value, ast.Attribute)
            and owner.value.attr == "series"
        )
        is_named_series = isinstance(owner, ast.Name) and bool(
            re.search(r"series", owner.id, flags=re.IGNORECASE)
        )
        if is_chart_series or is_named_series:
            result.append(int(node.lineno))
    return result


def _detect_openpyxl_series_literal_title(code: str) -> list[CodeHygieneIssue]:
    if not _workbook_hygiene_v2_enabled():
        return []
    lines = _openpyxl_series_title_assignment_lines(code)
    if not lines:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_series_literal_title",
            severity="error",
            message="Generated code assigns a string directly to an openpyxl chart Series title.",
            evidence=f"line_count={len(lines)}",
            recommendation="Wrap literal series titles in SeriesLabel.",
        )
    ]


def _patch_openpyxl_series_literal_title(code: str) -> str:
    target_lines = set(_openpyxl_series_title_assignment_lines(code))
    if not target_lines:
        return code
    assignment = re.compile(
        r"^(?P<indent>[ \t]*)(?P<receiver>[A-Za-z_]\w*"
        r"(?:\.[A-Za-z_]\w*|\[[^\]\n]+\])*)\.title\s*=\s*(?P<rhs>.+)$"
    )
    lines = code.splitlines(keepends=True)
    for line_number in target_lines:
        line = lines[line_number - 1]
        newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        match = assignment.match(line[: -len(newline)] if newline else line)
        if match is None or "SeriesLabel(" in match.group("rhs"):
            continue
        expression, comment_suffix = _split_python_comment(match.group("rhs"))
        lines[line_number - 1] = (
            f"{match.group('indent')}{match.group('receiver')}.title = "
            f"SeriesLabel(v=str({expression})){comment_suffix}{newline}"
        )
    patched = "".join(lines)
    if patched != code and not re.search(
        r"^from\s+openpyxl\.chart\.series\s+import\s+[^\n]*\bSeriesLabel\b",
        patched,
        flags=re.MULTILINE,
    ):
        patched = "from openpyxl.chart.series import SeriesLabel\n" + patched
    return patched


def _detect_openpyxl_series_reference_labels(code: str) -> list[CodeHygieneIssue]:
    if not _workbook_hygiene_v2_enabled():
        return []
    matches = re.findall(
        r"^(?P<indent>[ \t]*)(?P<series>[A-Za-z_]\w*)\.labels\s*=\s*"
        r"(?P<labels>[A-Za-z_]\w*)\s*$",
        code,
        flags=re.MULTILINE,
    )
    invalid = [
        series
        for _indent, series, _labels in matches
        if re.search(
            rf"^[ \t]*{re.escape(series)}\.dLbls\s*=",
            code,
            flags=re.MULTILINE,
        )
    ]
    if not invalid:
        return []
    return [
        CodeHygieneIssue(
            code="openpyxl_series_reference_labels",
            severity="error",
            message="Generated code assigns a cell Reference to Series.labels before configuring dLbls.",
            evidence="series=" + ",".join(sorted(set(invalid))),
            recommendation="Keep the valid DataLabelList configuration and remove the unsupported Reference assignment.",
        )
    ]


def _patch_openpyxl_series_reference_labels(code: str) -> str:
    configured = set(
        re.findall(
            r"^[ \t]*(?P<series>[A-Za-z_]\w*)\.dLbls\s*=",
            code,
            flags=re.MULTILINE,
        )
    )
    if not configured:
        return code
    return re.sub(
        r"^(?P<indent>[ \t]*)(?P<series>[A-Za-z_]\w*)\.labels\s*=\s*"
        r"[A-Za-z_]\w*\s*$",
        lambda match: (
            f"{match.group('indent')}pass  # dataflow_hygiene_removed_invalid_series_labels"
            if match.group("series") in configured
            else match.group(0)
        ),
        code,
        flags=re.MULTILINE,
    )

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
        # Prefix aliases such as metric_avg and records_sum are established,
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
