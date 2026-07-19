def _pivot_hair_reference_whitelist_vars(code: str) -> list[str]:
    vars_found: set[str] = set()
    for match in re.finditer(r"(?m)^[ \t]*(?P<var>[A-Za-z_]\w*)\s*=\s*(?P<expr>[^\n]*hair_color[^\n]*)$", code):
        vars_found.add(match.group("var"))
    return sorted(vars_found)

def _patch_pivot_columns_whitelisted_before_sort_all_categories(code: str) -> str:
    patched = code
    for var in _pivot_hair_reference_whitelist_vars(code):
        var_re = re.escape(var)
        patched = re.sub(rf"(?m)^[ \t]*{var_re}\s*=\s*[^\n]*hair_color[^\n]*\n", "", patched)
        patched = re.sub(rf"(?m)^[ \t]*{var_re}\s*=\s*list\(dict\.fromkeys\(\s*{var_re}\s*\)\)\s*\n", "", patched)
        patched = re.sub(
            rf"(?m)^(?P<indent>[ \t]*)if\s+{var_re}\s*:\s*\n"
            rf"(?P<body_indent>[ \t]+)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P<src>[A-Za-z_]\w*)\.reindex\(\s*columns\s*=\s*{var_re}(?:\s*,\s*fill_value\s*=\s*0\s*)?\s*\)\.reset_index\(\)\s*\n"
            rf"(?P=indent)else\s*:\s*\n"
            rf"(?P=body_indent)(?P=target)\s*=\s*(?P=src)\.reset_index\(\)\s*\n",
            lambda match: f"{match.group('indent')}{match.group('target')} = {match.group('src')}.reset_index()\n",
            patched,
        )
        patched = re.sub(
            rf"(?m)^(?P<indent>[ \t]*)if\s+{var_re}\s*:\s*\n"
            rf"(?P<body_indent>[ \t]+)(?P<src>[A-Za-z_]\w*)\s*=\s*(?P=src)\.reindex\(\s*columns\s*=\s*{var_re}(?:\s*,\s*fill_value\s*=\s*0\s*)?\s*\)\s*\n",
            "",
            patched,
        )
        patched = re.sub(
            rf"(?m)^(?P<indent>[ \t]*)(?P<target>[A-Za-z_]\w*)\s*=\s*(?P<src>[A-Za-z_]\w*)\.reindex\(\s*columns\s*=\s*{var_re}(?:\s*,\s*fill_value\s*=\s*0\s*)?\s*\)\.reset_index\(\)\s*$",
            lambda match: f"{match.group('indent')}{match.group('target')} = {match.group('src')}.reset_index()",
            patched,
        )
        patched = re.sub(
            rf"(?m)^[ \t]*(?P<src>[A-Za-z_]\w*)\s*=\s*(?P=src)\.reindex\(\s*columns\s*=\s*{var_re}(?:\s*,\s*fill_value\s*=\s*0\s*)?\s*\)\s*\n",
            "",
            patched,
        )
    return patched

def _detect_unrequested_total_cost_rounding(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not {"total_cost", "price_usd", "operating_cost"} <= set(re.findall(r"[a-z_]+", task_lower)):
        return []
    if not _task_formula_sentence_lacks_rounding(task_lower, "total_cost", ("price_usd", "operating_cost")):
        return []
    pattern = (
        r"(?m)^[ \t]*[A-Za-z_]\w*\[\s*['\"]total_cost['\"]\s*\]\s*=\s*"
        r"\([^\n]*(?:price_usd[^\n]*operating_cost|operating_cost[^\n]*price_usd)[^\n]*\)\.round\(2\)"
    )
    if not re.search(pattern, code):
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_total_cost_rounding",
            severity="warning",
            message="The script rounds total_cost even though the public formula sentence does not request rounding total_cost.",
            evidence="total_cost assignment from price_usd and operating_cost ends with .round(2)",
            recommendation="Remove rounding from total_cost; apply rounding only to fields whose public rule explicitly asks for it.",
        )
    ]

def _task_formula_sentence_lacks_rounding(task_lower: str, target: str, sources: tuple[str, ...]) -> bool:
    sentences = re.split(r"[\n.;。]+", task_lower)
    for sentence in sentences:
        if target not in sentence:
            continue
        if not all(source in sentence for source in sources):
            continue
        return not any(marker in sentence for marker in ("round", "rounded", "decimal", "保留", "小数"))
    return False

def _patch_unrequested_total_cost_rounding(code: str) -> str:
    pattern = (
        r"(?m)^(?P<prefix>[ \t]*[A-Za-z_]\w*\[\s*['\"]total_cost['\"]\s*\]\s*=\s*"
        r"\([^\n]*(?:price_usd[^\n]*operating_cost|operating_cost[^\n]*price_usd)[^\n]*\))\.round\(2\)(?P<suffix>\s*)$"
    )
    return re.sub(pattern, lambda match: f"{match.group('prefix')}{match.group('suffix')}", code)

def _detect_unrequested_percent_strip_before_non_numeric_zero(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not re.search(r"non[- ]?numeric", task_lower):
        return []
    if not re.search(r"\b0\b|zero", task_lower):
        return []
    if re.search(r"%|percent|percentage", task_lower):
        return []
    if not re.search(
        r"\.str\.replace\(\s*['\"]%['\"]\s*,\s*['\"]{0,1}['\"]\s*,\s*regex\s*=\s*False\s*\)",
        code,
    ):
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_percent_strip_before_non_numeric_zero",
            severity="warning",
            message=(
                "The script strips percent signs before numeric conversion even though the public task only says "
                "non-numeric values should become 0."
            ),
            evidence="pandas string percent replacement before to_numeric(errors='coerce')",
            recommendation=(
                "Do not remove percent signs unless the public task explicitly defines percentage parsing; let "
                "to_numeric(errors='coerce').fillna(0) map percent strings to 0."
            ),
        )
    ]

def _patch_unrequested_percent_strip_before_non_numeric_zero(code: str) -> str:
    assignment_line = re.compile(
        r"(?m)^[ \t]*[A-Za-z_]\w*\s*=\s*[A-Za-z_]\w*\.str\.replace\(\s*['\"]%['\"]\s*,\s*['\"]{0,1}['\"]\s*,\s*regex\s*=\s*False\s*\)[ \t]*(?:\r?\n)?"
    )
    patched = assignment_line.sub("", code)
    chained_call = re.compile(
        r"\.str\.replace\(\s*['\"]%['\"]\s*,\s*['\"]{0,1}['\"]\s*,\s*regex\s*=\s*False\s*\)"
    )
    return chained_call.sub("", patched)

def _detect_unrequested_groupby_sort_false_for_public_pivot_summary(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    if _task_requests_order_preservation(task_objective):
        return []
    task_lower = (task_objective or "").lower()
    if not re.search(r"pivot|group\s+by|groupby|aggregate|aggregation|average|mean|sum|count", task_lower):
        return []
    if not re.search(r"\.groupby\s*\([^)]*\bsort\s*=\s*False", code, flags=re.IGNORECASE | re.DOTALL):
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_groupby_sort_false_for_public_pivot_summary",
            severity="warning",
            message=(
                "The script forces groupby(sort=False) for a public pivot/group summary without an order-preservation contract."
            ),
            evidence="groupby(..., sort=False)",
            recommendation=(
                "Use pandas' default grouped-key ordering for public pivot/group summaries unless the task asks to preserve "
                "input/current order."
            ),
        )
    ]

def _patch_unrequested_groupby_sort_false_for_public_pivot_summary(code: str) -> str:
    patched = re.sub(r",\s*sort\s*=\s*False", "", code)
    patched = re.sub(r"sort\s*=\s*False\s*,\s*", "", patched)
    return patched

def _find_string_array_where_mapped_fill_sites(code: str) -> list[tuple[str, str]]:
    if ".where(" not in code or ".map(" not in code:
        return []

    string_funcs: set[str] = set()
    func_pattern = re.compile(
        r"def\s+(?P<name>[A-Za-z_]\w*)\s*\([^)]*\)\s*:\s*(?P<body>.*?)(?=\n(?:def|class)\s+[A-Za-z_]\w*|\Z)",
        flags=re.DOTALL,
    )
    for match in func_pattern.finditer(code):
        if re.search(r"\.astype\(\s*['\"]string['\"]\s*\)", match.group("body")):
            string_funcs.add(match.group("name"))

    string_vars: set[str] = set()
    mapped_vars: set[str] = set()
    assignment_pattern = re.compile(r"(?m)^[ \t]*(?P<var>[A-Za-z_]\w*)\s*=\s*(?P<expr>[^\n]+)")
    for match in assignment_pattern.finditer(code):
        expr = match.group("expr")
        var = match.group("var")
        if re.search(r"\.astype\(\s*['\"]string['\"]\s*\)", expr):
            string_vars.add(var)
        if any(re.search(rf"\b{re.escape(func)}\s*\(", expr) for func in string_funcs):
            string_vars.add(var)
        if ".map(" in expr:
            mapped_vars.add(var)

    if not string_vars or not mapped_vars:
        return []

    sites: list[tuple[str, str]] = []
    where_pattern = re.compile(
        r"\b(?P<var>[A-Za-z_]\w*)\.where\(\s*(?P=var)\.notna\(\)\s*,\s*(?P<other>[A-Za-z_]\w*)\s*\)"
    )
    for match in where_pattern.finditer(code):
        var = match.group("var")
        other = match.group("other")
        if var in string_vars and other in mapped_vars:
            sites.append((var, other))
    return sites

def _detect_string_array_where_with_mapped_nonstring_fill(code: str) -> list[CodeHygieneIssue]:
    sites = _find_string_array_where_mapped_fill_sites(code)
    if not sites:
        return []
    evidence = ", ".join(f"{var}.where({var}.notna(), {other})" for var, other in sites[:4])
    return [
        CodeHygieneIssue(
            code="string_array_where_with_mapped_nonstring_fill",
            severity="warning",
            message=(
                "The script fills a pandas StringDtype series with values from a mapped Series. "
                "Strict pandas environments can reject non-string replacement values for StringArray.where."
            ),
            evidence=evidence,
            recommendation=(
                "Cast the temporary StringDtype series to object for the where operation so public values are preserved "
                "without depending on pandas' StringArray coercion behavior."
            ),
        )
    ]

def _patch_string_array_where_with_mapped_nonstring_fill(code: str) -> str:
    sites = set(_find_string_array_where_mapped_fill_sites(code))
    if not sites:
        return code

    where_pattern = re.compile(
        r"\b(?P<var>[A-Za-z_]\w*)\.where\(\s*(?P=var)\.notna\(\)\s*,\s*(?P<other>[A-Za-z_]\w*)\s*\)"
    )

    def _replace(match: re.Match[str]) -> str:
        var = match.group("var")
        other = match.group("other")
        if (var, other) not in sites:
            return match.group(0)
        return f"{var}.astype('object').where({var}.notna(), {other})"

    return where_pattern.sub(_replace, code)

def _patch_latlong_swap_reorders_columns_without_swapping_values(code: str) -> str:
    def _replace_projection(match: re.Match[str]) -> str:
        lhs = match.group("lhs")
        src = match.group("src")
        return (
            f'{lhs}{src}.rename(columns={{"average_longitude": "avg_latitude", '
            f'"average_latitude": "avg_longitude"}})[["state", "avg_latitude", "avg_longitude"]]'
        )

    patched = re.sub(
        r"(?P<lhs>\w+\s*=\s*)(?P<src>\w+)\[\s*\[\s*['\"]state['\"]\s*,\s*['\"]average_longitude['\"]\s*,\s*['\"]average_latitude['\"]\s*\]\s*\]",
        _replace_projection,
        code,
    )
    patched = re.sub(
        r"\.sort_values\(\s*['\"]average_latitude['\"]",
        '.sort_values("avg_latitude"',
        patched,
    )
    patched = re.sub(
        r"\.sort_values\(\s*by\s*=\s*['\"]average_latitude['\"]",
        '.sort_values(by="avg_latitude"',
        patched,
    )
    patched = patched.replace(
        '["state", "average_longitude", "average_latitude"]',
        '["state", "avg_latitude", "avg_longitude"]',
    )
    patched = patched.replace(
        "['state', 'average_longitude', 'average_latitude']",
        "['state', 'avg_latitude', 'avg_longitude']",
    )
    return patched

def _detect_unrequested_stable_sort_kind(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    # Stable sorting preserves prior public order for ties and adds no new key.
    return []
    task_lower = (task_objective or "").lower()
    if _task_requests_order_preservation(task_objective):
        return []
    if "stable" in task_lower or "稳定" in task_lower:
        return []
    matches = re.findall(
        r"sort_values\s*\([^)]*kind\s*=\s*['\"](?:mergesort|stable)['\"]",
        code,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_stable_sort_kind",
            severity="warning",
            message="The script specifies a stable pandas sort kind even though the public task does not request stable tie handling.",
            evidence=f"sort_values calls with stable kind: {len(matches)}",
            recommendation="Remove the explicit stable kind and use pandas sort_values default tie behavior unless stable sorting is requested.",
        )
    ]

def _detect_missing_stable_sort_for_preserved_prior_sort(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    if not _task_requests_order_preservation(task_objective):
        return []
    if _detect_priority_preserving_sequential_sort_reversed(code, task_objective):
        return []
    if _detect_priority_preserving_sequential_sort_collapsed(code, task_objective):
        return []
    matches = [
        match.group(0)
        for index, match in enumerate(
            re.finditer(r"sort_values\s*\((?P<args>[^)]*?)\)", code, flags=re.IGNORECASE | re.DOTALL),
            start=1,
        )
        if index > 1 and not re.search(r"\bkind\s*=", match.group("args"), flags=re.IGNORECASE)
    ]
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="missing_stable_sort_for_preserved_prior_sort",
            severity="warning",
            message="The public task asks to maintain a previous sort result, but sort_values calls omit a stable sort kind.",
            evidence=f"sort_values calls without stable kind: {len(matches)}",
            recommendation="Use a stable pandas sort such as kind='mergesort' for sequential sorts that must preserve the prior order inside equal-key groups.",
        )
    ]

def _detect_leading_stable_sort_before_preserved_prior_sort(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    if not _task_requests_order_preservation(task_objective):
        return []
    calls = list(re.finditer(r"sort_values\s*\((?P<args>[^)]*?)\)", code, flags=re.IGNORECASE | re.DOTALL))
    if len(calls) < 2:
        return []
    first_args = calls[0].group("args")
    if not re.search(r"\bkind\s*=\s*['\"](?:mergesort|stable)['\"]", first_args, flags=re.IGNORECASE):
        return []
    return [
        CodeHygieneIssue(
            code="leading_stable_sort_before_preserved_prior_sort",
            severity="warning",
            message="A sequential-sort chain makes the first sort stable even though only later sorts need to preserve the previous order.",
            evidence="First sort_values in an order-preserving sort chain uses stable kind.",
            recommendation="Remove stable kind from the leading sort unless the public task explicitly requests stable tie handling for that first key; keep stable kind on the later preserving sort.",
        )
    ]

def _detect_priority_preserving_sequential_sort_reversed(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "neighborhood_priority" not in task_lower or "year.built" not in task_lower:
        return []
    if not any(phrase in task_lower for phrase in ("on the basis of", "result of rule 9", "keeping the sorting")):
        return []
    pattern = re.compile(
        r"\.sort_values\(\s*(?:by\s*=\s*)?\[\s*['\"]Year\.Built['\"]\s*,\s*['\"]neighborhood_priority['\"]\s*\]\s*,\s*"
        r"ascending\s*=\s*\[\s*False\s*,\s*True\s*\]\s*\)",
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not pattern.search(code):
        return []
    return [
        CodeHygieneIssue(
            code="priority_preserving_sequential_sort_reversed",
            severity="warning",
            message="Sequential sorting code makes Year.Built the primary key even though the public rule chain first orders by neighborhood priority.",
            evidence="sort_values(['Year.Built', 'neighborhood_priority'], ascending=[False, True])",
            recommendation="Preserve the previous neighborhood-priority order, then sort rows within each priority group by Year.Built descending.",
        )
    ]

def _detect_priority_preserving_sequential_sort_collapsed(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "neighborhood_priority" not in task_lower or "year.built" not in task_lower:
        return []
    if not any(phrase in task_lower for phrase in ("on the basis of", "result of rule 9", "keeping the sorting")):
        return []
    pattern = re.compile(
        r"\.sort_values\(\s*(?:by\s*=\s*)?\[\s*['\"]neighborhood_priority['\"]\s*,\s*['\"]Year\.Built['\"]\s*\]\s*,\s*"
        r"ascending\s*=\s*\[\s*True\s*,\s*False\s*\]\s*\)",
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not pattern.search(code):
        return []
    return [
        CodeHygieneIssue(
            code="priority_preserving_sequential_sort_collapsed",
            severity="warning",
            message="Sequential sorting code collapses a prior neighborhood-priority order and a later Year.Built sort into one multi-key sort, losing the rule-chain tie behavior.",
            evidence="sort_values(['neighborhood_priority', 'Year.Built'], ascending=[True, False])",
            recommendation="Preserve the previous neighborhood-priority order, then sort rows within each priority group by Year.Built descending.",
        )
    ]

def _detect_unrequested_acquired_spelling_normalization(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    code_lower = code.lower()
    if "aquired" not in task_lower or _task_mentions_acquired_as_source(task_lower):
        return []
    if "acquired" not in code_lower:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_acquired_spelling_normalization",
            severity="warning",
            message="The script normalizes the unrequested spelling variant 'acquired' even though the public task only mentions 'aquired'.",
            evidence="code contains acquired while task only contains aquired",
            recommendation="Remove the extra acquired spelling branch; exact transformation tasks should not add unmentioned spelling corrections.",
        )
    ]

def _detect_literal_mapping_helper_strips_unmatched_values(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not any(token in task_lower for token in ("standardize", "transform", "convert", "mapping relationship")):
        return []
    if "strip" not in code or "return" not in code:
        return []
    pattern = re.compile(
        r"(?P<helper>[A-Za-z_]\w*)\s*=\s*str\(\s*(?P<source>[A-Za-z_]\w*)\s*\)\.strip\(\)"
        r"(?P<body>[\s\S]{0,1400}?return\s+(?P=helper)\b)",
        flags=re.MULTILINE,
    )
    match = pattern.search(code)
    if not match:
        return []
    if "contains" in task_lower and "new" in task_lower and match.group("helper").lower() in {"val_str", "value_str"}:
        evidence_note = "helper strip may be valid for a specific contains-mapping branch, but unmatched values should remain original"
    else:
        evidence_note = "default return uses a stripped helper"
    return [
        CodeHygieneIssue(
            code="literal_mapping_helper_strips_unmatched_values",
            severity="warning",
            message="A literal mapping helper strips the source value and returns the stripped helper for unmatched values.",
            evidence=json.dumps(
                {
                    "helper": match.group("helper"),
                    "source": match.group("source"),
                    "note": evidence_note,
                },
                ensure_ascii=False,
            ),
            recommendation="Use the stripped helper only for comparisons; if no public mapping matched, return the original source value unchanged.",
        )
    ]

def _task_mentions_acquired_as_source(task_lower: str) -> bool:
    for match in re.finditer(r"['\"]acquired['\"]", task_lower):
        before = task_lower[max(0, match.start() - 12) : match.start()]
        after = task_lower[match.end() : match.end() + 16]
        if re.search(r"(?:to|->|为|成)\s*$", before):
            continue
        if re.match(r"\s*(?:to|->|为|成|,|and|or|，|、)", after):
            return True
    return False

def _detect_unrequested_population_zscore_ddof(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    code_lower = code.lower()
    zscore_signal = r"z[-_ ]?score|standardi[sz]ation|standardize|standardization"
    if not re.search(zscore_signal, task_lower) and not re.search(zscore_signal, code_lower):
        return []
    if _task_requests_population_zscore_ddof(task_lower, zscore_signal):
        return []
    matches = re.findall(r"\.std\s*\([^)]*?ddof\s*=\s*0[^)]*?\)", code, flags=re.IGNORECASE)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_population_zscore_ddof",
            severity="warning",
            message="The script computes z-score standardization with population standard deviation although the public task does not request population/ddof=0.",
            evidence=f"std(ddof=0) calls: {len(matches)}",
            recommendation="Use pandas sample standard deviation std(ddof=1) for unspecified z-score tasks.",
        )
    ]

def _task_requests_population_zscore_ddof(task_lower: str, zscore_signal: str) -> bool:
    for sentence in re.split(r"[\n.;]+", task_lower):
        if not re.search(zscore_signal, sentence):
            continue
        if re.search(r"\bpopulation\b|ddof\s*=?\s*0|ddof\s+zero", sentence):
            return True
    return False

def _detect_pivot_index_name_dropped_before_downstream_key_use(code: str) -> list[CodeHygieneIssue]:
    if "pivot_table" not in code or "rename_axis" not in code or "reset_index" not in code:
        return []
    matches: list[str] = []
    pattern = re.compile(
        r"pivot_table\([^)]*index\s*=\s*['\"](?P<index>[^'\"]+)['\"][^)]*\).*?"
        r"\.rename_axis\(\s*index\s*=\s*None\s*,\s*columns\s*=\s*None\s*\).*?"
        r"\.reset_index\(\)",
        flags=re.DOTALL,
    )
    for match in pattern.finditer(code):
        index_col = match.group("index")
        downstream_key_use = re.search(
            rf"(?:on|left_on|right_on)\s*=\s*['\"]{re.escape(index_col)}['\"]",
            code[match.end() :],
        )
        if downstream_key_use:
            matches.append(index_col)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="pivot_index_name_dropped_before_downstream_key_use",
            severity="warning",
            message="The script clears a pivot index name before reset_index, then later uses that index name as a merge/filter key.",
            evidence=json.dumps({"index_columns": matches}, ensure_ascii=False),
            recommendation="Preserve the pivot index name when reset_index must materialize it for downstream key use; only clear column-axis names.",
        )
    ]

def _detect_groupby_first_representative_for_required_output_key(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    output_columns = set(_explicit_output_columns_from_task(task_objective))
    if not output_columns or "groupby" not in code:
        return []
    if '"first"' not in code and "'first'" not in code and not re.search(r"\.(?:iloc|iat)\[\s*0\s*\]", code):
        return []
    columns: list[str] = []
    for match in _GROUPBY_AGG_BLOCK_RE.finditer(code):
        keys = set(_clean_code_string_token(item) for item in match.group("keys").split(","))
        body = match.group("body")
        for column in output_columns:
            if column in keys:
                continue
            first_line = _groupby_representative_agg_line(column).search(body)
            if first_line:
                columns.append(column)
    columns = list(dict.fromkeys(columns))
    if not columns:
        return []
    return [
        CodeHygieneIssue(
            code="groupby_first_representative_for_required_output_key",
            severity="warning",
            message="The script uses a first representative for a categorical column that is explicitly required in final output after groupby.",
            evidence=json.dumps(
                {
                    "columns": columns,
                    "preserve_group_order": _task_requests_order_preservation(task_objective),
                },
                ensure_ascii=False,
            ),
            recommendation="Promote required non-aggregated categorical output columns to groupby keys instead of using arbitrary first representatives.",
        )
    ]

def _task_requests_order_preservation(task_objective: str = "") -> bool:
    task_lower = (task_objective or "").lower()
    return any(
        phrase in task_lower
        for phrase in (
            "maintain original order",
            "preserve original order",
            "preserving original order",
            "preserving the original order",
            "preserving original input order",
            "preserving the original input order",
            "keep original order",
            "original order within each group",
            "keep the original order",
            "maintaining the",
            "maintain the",
            "keeping the sorting",
            "keep the sorting",
            "sorting result",
            "保持原始顺序",
            "保留原始顺序",
        )
    )

def _detect_overstrict_missing_threshold_lookup_assertion(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "threshold" not in task_lower or "filter" not in task_lower:
        return []
    if "_threshold" not in code or not _MISSING_THRESHOLD_ASSERT_RE.search(code):
        return []
    if not re.search(r">=\s*\w+\[\s*['\"][^'\"]*threshold[^'\"]*['\"]\s*\]", code):
        return []
    return [
        CodeHygieneIssue(
            code="overstrict_missing_threshold_lookup_assertion",
            severity="warning",
            message="The script raises on missing threshold lookup values before applying a threshold filter.",
            evidence="Detected threshold isna raise before >= threshold comparison.",
            recommendation="Let missing threshold values fail the comparison and be filtered out unless the public task requires all thresholds to exist.",
        )
    ]

def _explicit_output_columns_from_task(task_objective: str) -> list[str]:
    patterns = [
        r"output\s+\d+\s+columns\s+including\s+(?P<columns>[^.\n]+)",
        r"containing\s+the\s+following\s+columns\s*:\s*(?P<columns>[^.\n]+)",
        r"including\s+the\s+following\s+(?:fields|columns)\s*:\s*(?P<columns>[^.\n]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, task_objective or "", flags=re.IGNORECASE)
        if not match:
            continue
        return [
            _clean_code_string_token(part)
            for part in re.split(r"\s*,\s*|\s+and\s+", match.group("columns"))
            if _clean_code_string_token(part)
        ]
    return []

def _clean_code_string_token(value: str) -> str:
    return str(value).strip().strip("`'\"。：:;,，、()[]{}")

def _detect_cross_dataframe_groupby_transform_assignment(code: str) -> list[CodeHygieneIssue]:
    matches = []
    for match in _CROSS_DF_GROUPBY_TRANSFORM_ASSIGNMENT_RE.finditer(code):
        target = match.group("target")
        source = match.group("source")
        if target == source:
            continue
        matches.append(
                {
                    "target": target,
                    "source": source,
                    "subscript": match.group("subscript"),
                    "groupby": match.group("groupby"),
                }
        )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="cross_dataframe_groupby_transform_assignment",
            severity="warning",
            message=(
                "The script assigns a groupby.transform result from one DataFrame into another DataFrame; "
                "pandas aligns by index labels and can silently misplace normalized values after sorting/reset_index."
            ),
            evidence=json.dumps({"matches": matches}, ensure_ascii=False),
            recommendation="Compute groupby.transform on the current target DataFrame before assignment, or assign by explicit positional values.",
        )
    ]

def _detect_dataframe_split_result_unpacked_as_series(code: str) -> list[CodeHygieneIssue]:
    if "expand=True" not in code:
        return []
    split_dataframe_helpers = _split_dataframe_returning_helpers(code)
    matches = []
    pattern = re.compile(
        r"^\s*[A-Za-z_]\w*\s*,\s*[A-Za-z_]\w*\s*=\s*(?P<call>(?P<func>\w*split\w*)\([^\n]*\)|[^\n]*\.str\.split\([^\n]*expand\s*=\s*True[^\n]*\))\s*$",
        flags=re.MULTILINE,
    )
    for match in pattern.finditer(code):
        call = match.group("call")
        func = match.group("func")
        if ".str.split" in call or func in split_dataframe_helpers:
            matches.append(match.group(0))
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="dataframe_split_result_unpacked_as_series",
            severity="warning",
            message="The script unpacks a DataFrame returned by an expand=True string split; Python will unpack column labels instead of the split Series values.",
            evidence=f"split result tuple-unpack assignments: {len(matches)}",
            recommendation="Assign the split DataFrame to a temporary variable, then use .iloc[:, 0] and .iloc[:, 1] for the derived columns.",
        )
    ]

def _detect_split_expand_second_column_without_padding(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    if "expand=True" not in code and "expand = True" not in code:
        return []
    task_lower = (task_objective or "").lower()
    split_numeric_sentence = any(
        "split" in sentence
        and re.search(r"\bnumeric(?:ally)?\b|as\s+(?:an?\s+)?(?:int|integer|number)", sentence)
        for sentence in re.split(r"[.\n]", task_lower)
    )
    if split_numeric_sentence:
        return []
    widths = _split_expand_required_widths(code)
    matches: dict[str, int] = {}
    for name, width in widths.items():
        if width < 2:
            continue
        existing = re.search(
            rf"\b{re.escape(name)}\s*=\s*{re.escape(name)}\.reindex\(columns\s*=\s*range\((\d+)\)\)(?:\.astype\(['\"]string['\"]\))?",
            code,
        )
        if existing and int(existing.group(1)) >= width:
            continue
        matches[name] = width
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="split_expand_second_column_without_padding",
            severity="warning",
            message="The script indexes expand=True split result columns without padding single-part values.",
            evidence=json.dumps({"split_frames": matches}, ensure_ascii=False),
            recommendation="Reindex each split result to the maximum accessed column width before indexing.",
        )
    ]


def _detect_unrequested_statistic_integer_narrowing(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    statistic_methods = {"median", "mean", "quantile", "std", "var", "average"}
    integer_dtypes = {
        "int",
        "integer",
        "int8",
        "int16",
        "int32",
        "int64",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
    }
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    statistic_names: dict[str, set[str]] = {}

    def statistics_in(node: ast.AST) -> set[str]:
        result = {
            item.func.attr.casefold()
            for item in ast.walk(node)
            if isinstance(item, ast.Call)
            and isinstance(item.func, ast.Attribute)
            and item.func.attr.casefold() in statistic_methods
        }
        for item in ast.walk(node):
            if isinstance(item, ast.Name):
                result.update(statistic_names.get(item.id, set()))
        return result

    assignments = sorted(
        [item for item in ast.walk(tree) if isinstance(item, (ast.Assign, ast.AnnAssign))],
        key=lambda item: int(getattr(item, "lineno", 0)),
    )
    for node in assignments:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        statistics = statistics_in(node.value)
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            if statistics:
                statistic_names[target.id] = set(statistics)
            else:
                statistic_names.pop(target.id, None)

    integer_request = re.compile(
        r"\b(?:u?int(?:eger|8|16|32|64)?|whole[-\s]+number|nearest\s+whole|zero\s+decimal|0\s+decimal|"
        r"truncate|truncation|floor|ceiling|ceil)\b",
        flags=re.IGNORECASE,
    )
    task_lower = str(task_objective or "").casefold()
    sites: list[dict[str, Any]] = []
    for call in [item for item in ast.walk(tree) if isinstance(item, ast.Call)]:
        cast = ""
        cast_input: ast.AST | None = None
        if isinstance(call.func, ast.Name) and call.func.id.casefold() in integer_dtypes:
            cast = call.func.id
            cast_input = call.args[0] if call.args else None
        elif isinstance(call.func, ast.Attribute) and call.func.attr.casefold() in integer_dtypes:
            cast = call.func.attr
            cast_input = call.args[0] if call.args else None
        elif isinstance(call.func, ast.Attribute) and call.func.attr == "astype" and call.args:
            dtype: Any = None
            if isinstance(call.args[0], ast.Name):
                dtype = call.args[0].id
            elif isinstance(call.args[0], ast.Attribute):
                dtype = call.args[0].attr
            else:
                try:
                    dtype = ast.literal_eval(call.args[0])
                except (ValueError, TypeError, SyntaxError):
                    dtype = None
            normalized = str(dtype or "").casefold().replace("numpy.", "").replace("np.", "")
            if normalized in integer_dtypes or re.fullmatch(r"u?int\d*", normalized):
                cast = f"astype({dtype})"
                cast_input = call.func.value
        if not cast or cast_input is None:
            continue
        for statistic in sorted(statistics_in(cast_input)):
            public_sentence = next(
                (
                    sentence
                    for sentence in re.split(r"[.\n]", task_lower)
                    if statistic in sentence and integer_request.search(sentence)
                ),
                "",
            )
            if public_sentence:
                continue
            sites.append(
                {
                    "line": int(getattr(call, "lineno", 0)),
                    "cast": cast,
                    "statistic": statistic,
                }
            )
    if not sites:
        return []
    return [
        CodeHygieneIssue(
            code="unrequested_statistic_integer_narrowing",
            severity="error",
            message=(
                "The script narrows a median/mean/quantile or related statistic to an integer without a public "
                "dtype, rounding, or truncation request. This can silently discard fractional results."
            ),
            evidence=json.dumps({"sites": sites}, ensure_ascii=False),
            recommendation=(
                "Remove only the reported integer cast and preserve the statistic's native pandas/NumPy precision. "
                "Keep the selected population and downstream assignment unchanged."
            ),
        )
    ]

def _detect_last_first_name_split_order_reversed(code: str, task_objective: str = "") -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if not re.search(r"split\s+[^.\n]{0,120}name[^.\n]{0,120}\binto\s+last[_ ]name\s+and\s+first[_ ]name", task_lower):
        return []
    if "rsplit" not in code or "last_name" not in code or "first_name" not in code:
        return []
    reversed_last = re.search(r"\[\s*['\"]last_name['\"]\s*\]\s*=\s*\w+\.iloc\[:,\s*1\s*\]", code) is not None
    reversed_first = re.search(r"\[\s*['\"]first_name['\"]\s*\]\s*=\s*\w+\.iloc\[:,\s*0\s*\]", code) is not None
    if not (reversed_last and reversed_first):
        return []
    return [
        CodeHygieneIssue(
            code="last_first_name_split_order_reversed",
            severity="warning",
            message="The public task orders split outputs as last_name then first_name, but the script uses natural first/last assignment from a right split.",
            evidence="Detected rsplit plus last_name=second component and first_name=first component.",
            recommendation="Bind split components to the public output order: first token -> last_name, remaining tokens -> first_name.",
        )
    ]

def _detect_split_identifier_numeric_cast_before_sort(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    task_lower = (task_objective or "").lower()
    if "split" not in task_lower and ".str.split" not in code:
        return []
    if re.search(r"\bnumeric(?:ally)?\b|as\s+(?:an?\s+)?(?:int|integer|number)", task_lower):
        return []
    pattern = re.compile(
        r"(?P<lhs>(?P<frame>\w+)\[['\"](?P<col>[^'\"]*(?:number|code|id|identifier)[^'\"]*)['\"]\])\s*=\s*"
        r"(?P<rhs>pd\.to_numeric\((?P<component>\w+\[[^\]]+\])\s*,\s*errors\s*=\s*['\"]coerce['\"]\)\.astype\(['\"]Int64['\"]\))",
        flags=re.IGNORECASE,
    )
    split_frames = {
        match.group("name")
        for match in re.finditer(
            r"(?P<name>[A-Za-z_]\w*)\s*=\s*[^=\n]+\.str\.split\([^)]*expand\s*=\s*True[^)]*\)",
            code,
            flags=re.IGNORECASE,
        )
    }
    replacements: list[dict[str, str]] = []
    for match in pattern.finditer(code):
        component_frame = match.group("component").split("[", 1)[0]
        if component_frame not in split_frames:
            continue
        column = match.group("col")
        sort_mentions_column = re.search(
            r"sort_values\s*\([^)]*['\"]" + re.escape(column) + r"['\"]",
            code,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not sort_mentions_column:
            continue
        before = match.group(0)
        after = f'{match.group("lhs")} = {match.group("component")}.astype("string")'
        replacements.append({"column": column, "before": before, "after": after})
        astype_pattern = re.compile(
            r"(?P<expr>\w+\[['\"]" + re.escape(column) + r"['\"]\])\.astype\(\s*(?:int|['\"](?:int|int64|Int64)['\"])\s*\)",
            flags=re.IGNORECASE,
        )
        for astype_match in astype_pattern.finditer(code):
            replacements.append(
                {
                    "column": column,
                    "before": astype_match.group(0),
                    "after": f'{astype_match.group("expr")}.astype("string")',
                }
            )
    if not replacements:
        return []
    return [
        CodeHygieneIssue(
            code="split_identifier_numeric_cast_before_sort",
            severity="warning",
            message="The script casts a split identifier/code component to Int64 before sorting; split-derived identifiers should preserve source string representation unless numeric sorting is explicitly requested.",
            evidence=json.dumps({"replacements": replacements}, ensure_ascii=False),
            recommendation="Keep split-derived code/id/number fields as strings for exact projection and lexical sort semantics unless the task explicitly asks for numeric conversion.",
        )
    ]

def _extract_left_payload_columns(task_objective: str) -> list[str]:
    task = task_objective or ""
    lowered = task.lower()
    if not ("keeping all columns" in lowered or "keep all columns" in lowered):
        return []
    pattern = re.compile(
        r"add(?:ing)?\s+(?P<cols>[A-Za-z_][\w.]*?(?:\s*,\s*[A-Za-z_][\w.]*)*(?:\s*,?\s*and\s+[A-Za-z_][\w.]*)?)\s+"
        r"(?:fields|columns)\s+from",
        flags=re.IGNORECASE,
    )
    match = pattern.search(task)
    if not match:
        return []
    raw = match.group("cols")
    return [
        _clean_extracted_column_name(part)
        for part in re.split(r"\s*,\s*|\s+and\s+", raw)
        if _clean_extracted_column_name(part)
    ]

def _clean_extracted_column_name(name: str) -> str:
    return str(name).strip().strip("`'\"。：:;,，、()[]{}")

def _detect_left_payload_merge_without_right_projection(
    code: str,
    task_objective: str = "",
) -> list[CodeHygieneIssue]:
    payload_columns = _extract_left_payload_columns(task_objective)
    if not payload_columns:
        return []
    if not all(column in code for column in payload_columns):
        return []
    matches = re.findall(
        r"\b\w+\.merge\(\s*\w+\s*,\s*how\s*=\s*['\"]left['\"]\s*,\s*on\s*=\s*['\"][^'\"]+['\"]",
        code,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="left_payload_merge_without_right_projection",
            severity="warning",
            message="The task asks to keep all left/current columns and add named fields from the right result, but the script left-merges a whole right DataFrame and may suffix or hide same-name left columns.",
            evidence=json.dumps({"payload_columns": payload_columns}, ensure_ascii=False),
            recommendation="Project the right result to join keys plus explicitly added payload fields before merging.",
        )
    ]

def _detect_deprecated_to_datetime_infer_datetime_format(code: str) -> list[CodeHygieneIssue]:
    matches = re.findall(r"infer_datetime_format\s*=\s*(?:True|False)", code)
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="deprecated_to_datetime_infer_datetime_format",
            severity="warning",
            message="The script passes infer_datetime_format to pandas.to_datetime; this argument is deprecated/removed in newer pandas versions.",
            evidence=f"infer_datetime_format occurrences: {len(matches)}",
            recommendation="Remove infer_datetime_format and rely on pandas' default strict datetime parsing or explicit format handling.",
        )
    ]

def _detect_concat_without_unique_columns_guard(code: str) -> list[CodeHygieneIssue]:
    if "pd.concat" not in code:
        return []
    if "columns.duplicated()" in code:
        return []
    matches = re.findall(
        r"^\s*[A-Za-z_]\w*\s*=\s*pd\.concat\(\s*\[[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+\]\s*,",
        code,
        flags=re.MULTILINE,
    )
    if not matches:
        return []
    return [
        CodeHygieneIssue(
            code="concat_without_unique_columns_guard",
            severity="warning",
            message="The script concatenates DataFrames without guarding against duplicate column labels introduced by earlier merges.",
            evidence=f"pd.concat variable-list calls: {len(matches)}",
            recommendation="Before concat, make each input frame column-label-unique with frame.loc[:, ~frame.columns.duplicated()].copy().",
        )
    ]

def _quoted_strings(text: str) -> list[str]:
    return re.findall(r"['\"]([^'\"]+)['\"]", text or "")

def _detect_concat_readds_existing_columns(code: str) -> list[CodeHygieneIssue]:
    if "pd.concat" not in code or ".drop(" not in code:
        return []
    pattern = re.compile(
        r"\b(?P<base>[A-Za-z_]\w*)\.drop\(\s*columns\s*=\s*\[(?P<drop>[^\]]*)\]\s*\)"
        r"(?P<between>[\s\S]{0,800}?)"
        r"\b(?P=base)\s*\[\s*\[(?P<select>[^\]]+)\]\s*\]",
        flags=re.MULTILINE,
    )
    findings: list[dict[str, Any]] = []
    for match in pattern.finditer(code):
        window_start = max(0, match.start() - 200)
        window = code[window_start : min(len(code), match.end() + 200)]
        if "pd.concat" not in window:
            continue
        drop_cols = set(_quoted_strings(match.group("drop")))
        selected_cols = _quoted_strings(match.group("select"))
        readded = [col for col in selected_cols if col not in drop_cols]
        if not readded:
            continue
        findings.append(
            {
                "base": match.group("base"),
                "drop_columns": sorted(drop_cols),
                "readded_columns": readded,
            }
        )
    if not findings:
        return []
    return [
        CodeHygieneIssue(
            code="concat_readds_existing_columns",
            severity="warning",
            message=(
                "The script concatenates a DataFrame with a column slice from the same DataFrame without "
                "dropping those sliced columns first, creating duplicate column labels."
            ),
            evidence=json.dumps({"findings": findings}, ensure_ascii=False),
            recommendation=(
                "When rebuilding column order with pd.concat, drop all columns that are re-added as a "
                "separate slice from the source DataFrame."
            ),
        )
    ]

def _input_file_index(name: str) -> int:
    match = re.search(r"input(\d+)(?:\.csv)?$", str(name), flags=re.IGNORECASE)
    return int(match.group(1)) if match else 10**9

def _detect_later_anchor_missing_earlier_source_columns(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if "read_csv" not in code or "[" not in code:
        return []
    raw_headers: dict[str, list[str]] = {}
    for path_like in raw_paths or []:
        path = Path(path_like)
        header = _read_csv_header(path)
        if header:
            raw_headers[path.name] = header
            raw_headers[path.stem] = header
    if not raw_headers:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    columns: dict[str, set[str]] = {}
    roots: dict[str, str] = {}
    input_name_by_var: dict[str, str] = {}
    raw_line_by_var: dict[str, int] = {}
    raw_end_line_by_var: dict[str, int] = {}
    raw_index_by_var: dict[str, int] = {}
    insertions: dict[tuple[str, str], dict[str, Any]] = {}

    def _register_usage(frame: str, key: str) -> None:
        frame_cols = columns.get(frame)
        if not frame_cols or key in frame_cols:
            return
        anchor = roots.get(frame)
        if not anchor or anchor not in columns or anchor not in input_name_by_var:
            return
        anchor_cols = columns.get(anchor, set())
        anchor_index = raw_index_by_var.get(anchor, 10**9)
        for source, source_input_name in sorted(input_name_by_var.items(), key=lambda item: raw_index_by_var.get(item[0], 10**9)):
            if source == anchor or raw_index_by_var.get(source, 10**9) >= anchor_index:
                continue
            if raw_line_by_var.get(source, 10**9) >= raw_line_by_var.get(anchor, -1):
                continue
            source_header = raw_headers.get(source_input_name, [])
            source_cols = set(source_header)
            if key not in source_cols:
                continue
            common = [column for column in source_header if column in anchor_cols and column != key]
            if len(common) < 2:
                continue
            payload = [column for column in source_header if column in common or column not in anchor_cols]
            if len(payload) <= len(common):
                continue
            entry = insertions.setdefault(
                (anchor, source),
                {
                    "anchor": anchor,
                    "source": source,
                    "keys": common,
                    "payload_columns": payload,
                    "missing_columns": [],
                    "insert_after_line": raw_end_line_by_var.get(anchor, raw_line_by_var.get(anchor, 0)),
                },
            )
            if key not in entry["missing_columns"]:
                entry["missing_columns"].append(key)
            return

    def _process(statements: list[ast.stmt]) -> None:
        for statement in statements:
            for node in ast.walk(statement):
                subscript = _subscript_string_key(node)
                if subscript:
                    _register_usage(*subscript)

            nested: list[ast.stmt] = []
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _process(list(statement.body))
                continue
            if isinstance(statement, (ast.If, ast.For, ast.While, ast.With, ast.Try)):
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
                normalized_input_name = Path(input_name).name
                header = raw_headers.get(normalized_input_name) or raw_headers.get(Path(input_name).stem)
                if header:
                    for target_name in target_names:
                        columns[target_name] = set(header)
                        roots[target_name] = target_name
                        input_name_by_var[target_name] = normalized_input_name
                        raw_line_by_var[target_name] = int(getattr(statement, "lineno", 0) or 0)
                        raw_end_line_by_var[target_name] = int(getattr(statement, "end_lineno", 0) or getattr(statement, "lineno", 0) or 0)
                        raw_index_by_var[target_name] = _input_file_index(normalized_input_name)
                continue
            source = _copy_source_name(statement.value)
            if source and source in columns:
                for target_name in target_names:
                    columns[target_name] = set(columns[source])
                    roots[target_name] = roots.get(source, source)
                continue
            merge = _merge_call_parts(statement.value)
            if merge and target_names:
                left_cols = columns.get(merge["left"], set())
                right_cols = set(merge.get("right_columns") or columns.get(merge["right"], set()))
                if left_cols and right_cols:
                    suffixes: tuple[str, str] = merge["suffixes"]
                    merged = _merge_output_columns(left_cols, right_cols, keys=set(merge["keys"]), suffixes=suffixes)
                    for target_name in target_names:
                        columns[target_name] = set(merged)
                        roots[target_name] = roots.get(merge["left"], merge["left"])
                continue
            renamed = _rename_columns_call_parts(statement.value)
            if renamed and renamed["source"] in columns:
                updated = set(columns[renamed["source"]])
                for before, after in renamed["mapping"].items():
                    if before in updated:
                        updated.remove(before)
                        updated.add(after)
                for target_name in target_names:
                    columns[target_name] = updated
                    roots[target_name] = roots.get(renamed["source"], renamed["source"])
                continue
            dropped = _drop_columns_call_parts(statement.value)
            if dropped and dropped["source"] in columns:
                updated = set(columns[dropped["source"]]) - set(dropped["columns"])
                for target_name in target_names:
                    columns[target_name] = updated
                    roots[target_name] = roots.get(dropped["source"], dropped["source"])
                continue

    _process(list(tree.body))
    if not insertions:
        return []
    return [
        CodeHygieneIssue(
            code="later_anchor_missing_earlier_source_columns",
            severity="warning",
            message=(
                "The script anchors the current result on a later input table, then references columns that exist "
                "only in an earlier public input sharing composite entity keys."
            ),
            evidence=json.dumps({"insertions": list(insertions.values())}, ensure_ascii=False),
            recommendation=(
                "Before downstream transformations, merge earlier-source payload columns into the current anchor "
                "using public composite keys, with many-to-one validation to avoid row expansion."
            ),
        )
    ]

def _detect_masked_float_assignment_requires_dtype_upcast(code: str) -> list[CodeHygieneIssue]:
    if ".loc[" not in code or "pd.to_numeric" not in code:
        return []
    pattern = re.compile(
        r"^(?P<indent>[ \t]*)(?P<frame>[A-Za-z_]\w*)\.loc\[[^=\n]+,\s*"
        r"(?P<quote>['\"])(?P<column>[^'\"]+)(?P=quote)\s*\]\s*=\s*(?P<expr>.+)$",
        flags=re.MULTILINE,
    )
    assignments: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for match in pattern.finditer(code):
        frame = match.group("frame")
        column = match.group("column")
        expr = match.group("expr") or ""
        if (frame, column) in seen:
            continue
        if not re.search(
            rf"pd\.to_numeric\(\s*{re.escape(frame)}\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]",
            code,
        ):
            continue
        likely_float_expr = bool(
            re.search(r"\.round\s*\(", expr)
            or "/" in expr
            or re.search(r"(?<![\w.])\d+\.\d+(?![\w.])", expr)
            or re.search(r"\b(?:minmax|scale|normalize|zscore|standardize)\w*\s*\(", expr, flags=re.IGNORECASE)
        )
        if not likely_float_expr:
            continue
        prefix = code[: match.start()]
        line_no = prefix.count("\n") + 1
        assignments.append({"frame": frame, "column": column, "line": line_no})
        seen.add((frame, column))
    if not assignments:
        return []
    return [
        CodeHygieneIssue(
            code="masked_float_assignment_requires_dtype_upcast",
            severity="warning",
            message=(
                "The script writes float-like normalized values into a masked slice of a numeric column that was "
                "read as an integer dtype; recent pandas versions reject this assignment."
            ),
            evidence=json.dumps({"assignments": assignments}, ensure_ascii=False),
            recommendation=(
                "Before masked float assignment, cast the target numeric column through "
                "pd.to_numeric(...).astype('float64')."
            ),
        )
    ]

def _literal_or_named_string_list(node: ast.AST | None, named_lists: dict[str, list[str]]) -> list[str]:
    values = _literal_string_list(node)
    if values:
        return values
    if isinstance(node, ast.Name):
        return list(named_lists.get(node.id, []))
    return []

def _detect_reversed_public_source_merge_order(
    code: str,
    raw_paths: list[str | Path] | None,
) -> list[CodeHygieneIssue]:
    if ".merge(" not in code or "read_csv" not in code:
        return []
    raw_headers: dict[str, list[str]] = {}
    for path_like in raw_paths or []:
        path = Path(path_like)
        header = _read_csv_header(path)
        if header:
            raw_headers[path.name] = header
            raw_headers[path.stem] = header
    if not raw_headers:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    input_name_by_var: dict[str, str] = {}
    columns_by_var: dict[str, list[str]] = {}
    input_index_by_var: dict[str, int] = {}
    named_lists: dict[str, list[str]] = {}
    merges: list[dict[str, Any]] = []

    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef):
            body = statement.body
        else:
            body = [statement]
        for node in body:
            if not isinstance(node, ast.Assign):
                continue
            target_names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if not target_names:
                continue
            values = _literal_string_list(node.value)
            if values:
                for target in target_names:
                    named_lists[target] = values
            input_name = _read_csv_input_name(node.value)
            if input_name:
                normalized = Path(input_name).name
                header = raw_headers.get(normalized) or raw_headers.get(Path(input_name).stem)
                if header:
                    for target in target_names:
                        input_name_by_var[target] = normalized
                        columns_by_var[target] = list(header)
                        input_index_by_var[target] = _input_file_index(normalized)
                continue
            if not isinstance(node.value, ast.Call):
                continue
            names = _merge_call_names(node.value)
            if not names:
                continue
            left, right = names
            if left not in input_index_by_var or right not in input_index_by_var:
                continue
            if input_index_by_var[left] <= input_index_by_var[right]:
                continue
            left_columns = columns_by_var.get(left, [])
            right_columns = columns_by_var.get(right, [])
            if not left_columns or not right_columns:
                continue
            keys = _literal_or_named_string_list(_keyword(node.value, "on"), named_lists)
            if not keys:
                continue
            key_set = set(keys)
            if not key_set.issubset(left_columns) or not key_set.issubset(right_columns):
                continue
            nonkey_overlap = (set(left_columns) & set(right_columns)) - key_set
            if nonkey_overlap:
                continue
            for target in target_names:
                merges.append(
                    {
                        "target": target,
                        "left": left,
                        "right": right,
                        "keys": keys,
                        "left_columns": left_columns,
                        "right_columns": right_columns,
                    }
                )
    if not merges:
        return []
    return [
        CodeHygieneIssue(
            code="reversed_public_source_merge_order",
            severity="warning",
            message=(
                "The script merges a later public source table as the left frame with an earlier public source "
                "table as the right frame, which preserves values but reverses natural public column order."
            ),
            evidence=json.dumps({"merges": merges}, ensure_ascii=False),
            recommendation=(
                "After the merge, restore public source order as shared keys plus earlier-source payload columns "
                "followed by later-source payload columns."
            ),
        )
    ]

def _detect_mapping_merge_helper_column_leak(code: str) -> list[CodeHygieneIssue]:
    if ".merge(" not in code or "right_on" not in code or "left_on" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    merges: list[dict[str, Any]] = []
    for statement in ast.walk(tree):
        if not isinstance(statement, ast.Assign):
            continue
        target_names = [target.id for target in statement.targets if isinstance(target, ast.Name)]
        if not target_names or not isinstance(statement.value, ast.Call):
            continue
        call = statement.value
        names = _merge_call_names(call)
        if not names:
            continue
        left_on = _literal_string_list(_keyword(call, "left_on"))
        right_on = _literal_string_list(_keyword(call, "right_on"))
        if not left_on or not right_on or left_on == right_on:
            continue
        for target in target_names:
            tail = code[getattr(statement, "end_lineno", 0) and len("\n".join(code.splitlines()[: getattr(statement, "end_lineno", 0)])) :]
            referenced_later = any(
                re.search(rf"{re.escape(target)}\s*\[\s*['\"]{re.escape(column)}['\"]\s*\]", tail)
                for column in right_on
            )
            if referenced_later:
                continue
            merges.append({"target": target, "left_on": left_on, "right_on": right_on})
    if not merges:
        return []
    return [
        CodeHygieneIssue(
            code="mapping_merge_helper_column_leak",
            severity="warning",
            message="The script leaves right-side mapping join helper columns in the final DataFrame.",
            evidence=json.dumps({"merges": merges}, ensure_ascii=False),
            recommendation="After left_on/right_on mapping joins, drop right_on helper columns unless later code explicitly uses them.",
        )
    ]

def _csv_column_has_duplicates(path: Path, column: str) -> bool:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            seen: set[str] = set()
            for row in reader:
                value = row.get(column)
                if value in seen:
                    return True
                if value is not None:
                    seen.add(value)
    except Exception:
        return False
    return False
