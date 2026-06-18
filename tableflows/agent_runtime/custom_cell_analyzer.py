from __future__ import annotations

import ast
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tableflows.agent_runtime.step_trace import StepRecord
from tableflows.contracts import OutputContract, TaskContract


class CellAnalysisModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UnsupportedCellReason(CellAnalysisModel):
    code: str
    message: str
    safe_to_model_assist: bool = False


class LiftedOperation(CellAnalysisModel):
    op_type: str
    input_refs: list[str] = Field(default_factory=list)
    output_ref: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    source: str = "lifted_custom_cell"
    confidence: float = 0.8
    evidence: dict[str, Any] = Field(default_factory=dict)


class CustomCellAnalysis(CellAnalysisModel):
    status: Literal["lifted", "unsupported", "passthrough"] = "unsupported"
    cell_type: str = "unsupported"
    lifted_operation: LiftedOperation | None = None
    unsupported_reasons: list[UnsupportedCellReason] = Field(default_factory=list)
    safe_to_model_assist: bool = False
    warnings: list[str] = Field(default_factory=list)


FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "open",
    "compile",
    "subprocess.run",
    "subprocess.Popen",
    "requests.get",
    "requests.post",
    "urllib.request.urlopen",
    "socket.socket",
    "os.system",
}
FORBIDDEN_TEXT = ("gold", "eval.py", "answer", "ground_truth", "hidden", "../", "..\\")
ALLOWED_IMPORT_ROOTS = {"pandas", "numpy"}


def _literal(value: ast.AST) -> Any:
    try:
        return ast.literal_eval(value)
    except Exception:
        return None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return _name(node.func)
    return ""


def _keyword(call: ast.Call, key: str) -> ast.AST | None:
    for kw in call.keywords:
        if kw.arg == key:
            return kw.value
    return None


def _keyword_value(call: ast.Call, key: str, default: Any = None) -> Any:
    value = _keyword(call, key)
    if value is None:
        return default
    literal = _literal(value)
    return literal if literal is not None else default


def _string_literal(node: ast.AST) -> str:
    value = _literal(node)
    return str(value) if isinstance(value, str) else ""


def _columns_from_subscript(node: ast.AST) -> list[str]:
    if not isinstance(node, ast.Subscript):
        return []
    value = _literal(node.slice)
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _source_columns(expr: str) -> list[str]:
    columns = set()
    for match in re.finditer(r"\[[\"']([^\"']+)[\"']\]", expr):
        columns.add(match.group(1))
    return sorted(columns)


def _safe_expression(expr: ast.AST) -> bool:
    allowed_nodes = (
        ast.BinOp,
        ast.UnaryOp,
        ast.BoolOp,
        ast.Compare,
        ast.Name,
        ast.Load,
        ast.Constant,
        ast.Subscript,
        ast.Attribute,
        ast.Call,
        ast.List,
        ast.Tuple,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.FloorDiv,
        ast.Mod,
        ast.Pow,
        ast.USub,
        ast.UAdd,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.And,
        ast.Or,
        ast.keyword,
    )
    allowed_methods = {"mean", "std", "min", "max", "sum", "abs", "round", "fillna", "astype", "str"}
    for node in ast.walk(expr):
        if not isinstance(node, allowed_nodes):
            return False
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name.split(".")[-1] not in allowed_methods:
                return False
    return True


def _query_condition_from_compare(expr: ast.AST) -> str:
    if not isinstance(expr, ast.Compare) or len(expr.ops) != 1 or len(expr.comparators) != 1:
        return ""
    left_cols = _columns_from_subscript(expr.left)
    if len(left_cols) != 1:
        return ""
    op = expr.ops[0]
    op_text = {
        ast.Eq: "==",
        ast.NotEq: "!=",
        ast.Gt: ">",
        ast.GtE: ">=",
        ast.Lt: "<",
        ast.LtE: "<=",
    }.get(type(op))
    if not op_text:
        return ""
    value = _literal(expr.comparators[0])
    if value is None and not isinstance(expr.comparators[0], ast.Constant):
        return ""
    return f"`{left_cols[0]}` {op_text} {value!r}"


class CustomCellAnalyzer:
    @staticmethod
    def analyze(
        record: StepRecord,
        *,
        task_contract: TaskContract | None = None,
        output_contract: OutputContract | None = None,
    ) -> CustomCellAnalysis:
        del task_contract, output_contract
        code = record.code_snippet or str(record.arguments.get("code") or "")
        if not code.strip():
            return CustomCellAnalysis(
                unsupported_reasons=[UnsupportedCellReason(code="empty_code", message="custom cell has no code")],
                safe_to_model_assist=False,
            )
        unsafe = CustomCellAnalyzer._unsafe_reasons(code)
        if unsafe:
            return CustomCellAnalysis(unsupported_reasons=unsafe, safe_to_model_assist=False)
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            return CustomCellAnalysis(
                unsupported_reasons=[UnsupportedCellReason(code="syntax_error", message=repr(exc), safe_to_model_assist=True)],
                safe_to_model_assist=True,
            )
        variable_sources = CustomCellAnalyzer._read_csv_sources(tree)
        output_ref = record.output_ref.ref if record.output_ref else record.output_path
        for detector in (
            CustomCellAnalyzer._detect_join,
            CustomCellAnalyzer._detect_concat,
            CustomCellAnalyzer._detect_groupby,
            CustomCellAnalyzer._detect_sort,
            CustomCellAnalyzer._detect_fillna,
            CustomCellAnalyzer._detect_rename,
            CustomCellAnalyzer._detect_projection,
            CustomCellAnalyzer._detect_filter,
            CustomCellAnalyzer._detect_derive,
            CustomCellAnalyzer._detect_passthrough,
        ):
            lifted = detector(tree, record, variable_sources, output_ref)
            if lifted:
                return CustomCellAnalysis(status="lifted", cell_type=lifted.op_type, lifted_operation=lifted, safe_to_model_assist=False)
        return CustomCellAnalysis(
            unsupported_reasons=[
                UnsupportedCellReason(
                    code="ambiguous_or_unsupported_cell",
                    message="cell could not be statically tied to one supported typed operation",
                    safe_to_model_assist=True,
                )
            ],
            safe_to_model_assist=True,
        )

    @staticmethod
    def _unsafe_reasons(code: str) -> list[UnsupportedCellReason]:
        reasons: list[UnsupportedCellReason] = []
        lowered = code.lower()
        for token in FORBIDDEN_TEXT:
            if token in lowered:
                reasons.append(UnsupportedCellReason(code="forbidden_text", message=f"forbidden text in cell: {token}"))
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return reasons
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                reasons.append(UnsupportedCellReason(code="unsupported_custom_function", message="custom functions are not safely liftable in Stage8D", safe_to_model_assist=True))
            if isinstance(node, (ast.For, ast.While, ast.With, ast.Try)):
                reasons.append(UnsupportedCellReason(code="unsupported_control_flow", message=f"control flow is not safely liftable: {type(node).__name__}", safe_to_model_assist=True))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name.split(".")[0] for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module.split(".")[0])
                for root in names:
                    if root and root not in ALLOWED_IMPORT_ROOTS:
                        reasons.append(UnsupportedCellReason(code="forbidden_import", message=f"import is not allowed: {root}"))
            if isinstance(node, ast.Call):
                name = _call_name(node)
                if name in FORBIDDEN_CALLS or name.split(".")[0] in {"eval", "exec"}:
                    reasons.append(UnsupportedCellReason(code="forbidden_call", message=f"forbidden call in cell: {name}"))
        return reasons

    @staticmethod
    def _read_csv_sources(tree: ast.Module) -> dict[str, str]:
        sources: dict[str, str] = {}
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            if _call_name(node.value) != "pd.read_csv":
                continue
            if not node.value.args:
                continue
            path = _string_literal(node.value.args[0])
            if not path:
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    sources[target.id] = path
        return sources

    @staticmethod
    def _source_for(node: ast.AST, variable_sources: dict[str, str]) -> str:
        if isinstance(node, ast.Name):
            return variable_sources.get(node.id, node.id)
        return ""

    @staticmethod
    def _detect_join(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            call_name = _call_name(call)
            left_ref = right_ref = ""
            if call_name == "pd.merge" and len(call.args) >= 2:
                left_ref = CustomCellAnalyzer._source_for(call.args[0], variable_sources)
                right_ref = CustomCellAnalyzer._source_for(call.args[1], variable_sources)
            elif call_name.endswith(".merge") and call.args:
                owner_name = _name(call.func).rsplit(".", 1)[0]
                left_ref = variable_sources.get(owner_name, owner_name)
                right_ref = CustomCellAnalyzer._source_for(call.args[0], variable_sources)
            else:
                continue
            if not left_ref or not right_ref:
                continue
            on = _keyword_value(call, "on")
            left_key = _keyword_value(call, "left_on", on)
            right_key = _keyword_value(call, "right_on", on)
            if not left_key or not right_key:
                return None
            return LiftedOperation(
                op_type="join",
                input_refs=[left_ref, right_ref],
                output_ref=output_ref,
                parameters={"left_path": left_ref, "right_path": right_ref, "left_key": _as_list(left_key), "right_key": _as_list(right_key), "how": _keyword_value(call, "how", "inner")},
                evidence={"source_step_id": record.step_id, "detected_from": "pd.merge"},
            )
        return None

    @staticmethod
    def _detect_concat(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            call = node.value
            if _call_name(call) != "pd.concat" or not call.args:
                continue
            items = _literal(call.args[0])
            refs: list[str] = []
            if isinstance(call.args[0], (ast.List, ast.Tuple)):
                for elt in call.args[0].elts:
                    ref = CustomCellAnalyzer._source_for(elt, variable_sources)
                    if ref:
                        refs.append(ref)
            elif isinstance(items, list):
                refs = [str(item) for item in items]
            if not refs:
                return None
            return LiftedOperation(
                op_type="concat",
                input_refs=refs,
                output_ref=output_ref,
                parameters={"ignore_index": bool(_keyword_value(call, "ignore_index", False)), "axis": int(_keyword_value(call, "axis", 0) or 0)},
                evidence={"source_step_id": record.step_id, "detected_from": "pd.concat"},
            )
        return None

    @staticmethod
    def _detect_groupby(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node).split(".")[-1] != "agg":
                continue
            groupby_call = node.func.value if isinstance(node.func, ast.Attribute) else None
            if not isinstance(groupby_call, ast.Call) or _call_name(groupby_call).split(".")[-1] != "groupby":
                continue
            source_name = _name(groupby_call.func).rsplit(".", 1)[0]
            source_ref = variable_sources.get(source_name, source_name)
            keys = _literal(groupby_call.args[0]) if groupby_call.args else _keyword_value(groupby_call, "by")
            if not keys:
                return None
            aggs: list[dict[str, Any]] = []
            if node.keywords:
                for kw in node.keywords:
                    value = _literal(kw.value)
                    if isinstance(value, tuple) and len(value) == 2:
                        aggs.append({"column": str(value[0]), "function": str(value[1]), "output_column": str(kw.arg)})
            elif node.args:
                value = _literal(node.args[0])
                if isinstance(value, dict):
                    for column, func in value.items():
                        aggs.append({"column": str(column), "function": str(func), "output_column": str(column)})
            if not aggs:
                return None
            return LiftedOperation(
                op_type="groupby_aggregate",
                input_refs=[source_ref],
                output_ref=output_ref,
                parameters={"keys": [str(k) for k in _as_list(keys)], "aggregations": aggs},
                evidence={"source_step_id": record.step_id, "detected_from": "groupby.agg"},
            )
        return None

    @staticmethod
    def _detect_sort(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node).split(".")[-1] != "sort_values":
                continue
            source_name = _name(node.func).rsplit(".", 1)[0]
            source_ref = variable_sources.get(source_name, source_name)
            keys = _literal(node.args[0]) if node.args else _keyword_value(node, "by")
            if not keys:
                return None
            return LiftedOperation(
                op_type="sort_values",
                input_refs=[source_ref],
                output_ref=output_ref,
                parameters={"keys": [str(k) for k in _as_list(keys)], "ascending": _as_list(_keyword_value(node, "ascending", True))},
                evidence={"source_step_id": record.step_id, "detected_from": "sort_values"},
            )
        return None

    @staticmethod
    def _detect_fillna(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node).split(".")[-1] != "fillna":
                continue
            source_node = node.func.value if isinstance(node.func, ast.Attribute) else None
            columns = _columns_from_subscript(source_node) if source_node else []
            source_name = ""
            if isinstance(source_node, ast.Subscript):
                source_name = _name(source_node.value)
            elif source_node is not None:
                source_name = _name(source_node)
            source_ref = variable_sources.get(source_name, source_name or (record.input_refs[0].ref if record.input_refs else ""))
            value = _literal(node.args[0]) if node.args else _keyword_value(node, "value")
            return LiftedOperation(
                op_type="fillna",
                input_refs=[source_ref] if source_ref else [ref.ref for ref in record.input_refs[:1]],
                output_ref=output_ref,
                parameters={"columns": columns, "value": value, "method": _keyword_value(node, "method")},
                evidence={"source_step_id": record.step_id, "detected_from": "fillna"},
            )
        return None

    @staticmethod
    def _detect_rename(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node).split(".")[-1] != "rename":
                continue
            mapping = _keyword_value(node, "columns")
            if not isinstance(mapping, dict):
                return None
            source_name = _name(node.func).rsplit(".", 1)[0]
            source_ref = variable_sources.get(source_name, source_name or (record.input_refs[0].ref if record.input_refs else ""))
            return LiftedOperation(
                op_type="rename_columns",
                input_refs=[source_ref],
                output_ref=output_ref,
                parameters={"mapping": {str(k): str(v) for k, v in mapping.items()}},
                evidence={"source_step_id": record.step_id, "detected_from": "rename"},
            )
        return None

    @staticmethod
    def _detect_projection(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Subscript):
                continue
            columns = _columns_from_subscript(node.value)
            if len(columns) <= 1:
                continue
            source_name = _name(node.value.value)
            source_ref = variable_sources.get(source_name, source_name or (record.input_refs[0].ref if record.input_refs else ""))
            return LiftedOperation(
                op_type="projection",
                input_refs=[source_ref],
                output_ref=output_ref,
                parameters={"columns": columns},
                evidence={"source_step_id": record.step_id, "detected_from": "dataframe_projection"},
            )
        return None

    @staticmethod
    def _detect_filter(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Subscript):
                continue
            sub = node.value
            if not isinstance(sub.slice, ast.Compare):
                continue
            condition = _query_condition_from_compare(sub.slice)
            if not condition:
                return None
            source_name = _name(sub.value)
            source_ref = variable_sources.get(source_name, source_name or (record.input_refs[0].ref if record.input_refs else ""))
            return LiftedOperation(
                op_type="filter_rows",
                input_refs=[source_ref],
                output_ref=output_ref,
                parameters={"condition": condition, "source_columns": _source_columns(ast.unparse(sub.slice))},
                evidence={"source_step_id": record.step_id, "detected_from": "boolean_mask"},
            )
        return None

    @staticmethod
    def _detect_derive(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not node.targets:
                continue
            target = node.targets[0]
            columns = _columns_from_subscript(target)
            if len(columns) != 1 or not _safe_expression(node.value):
                continue
            source_name = _name(target.value) if isinstance(target, ast.Subscript) else ""
            source_ref = variable_sources.get(source_name, source_name or (record.input_refs[0].ref if record.input_refs else ""))
            expr = ast.unparse(node.value)
            if source_name:
                expr = re.sub(rf"\b{re.escape(source_name)}\b", "__df__", expr)
            return LiftedOperation(
                op_type="derive_column",
                input_refs=[source_ref],
                output_ref=output_ref,
                parameters={"column": columns[0], "expression": expr, "source_columns": _source_columns(expr)},
                evidence={"source_step_id": record.step_id, "detected_from": "column_assignment"},
            )
        return None

    @staticmethod
    def _detect_passthrough(tree: ast.Module, record: StepRecord, variable_sources: dict[str, str], output_ref: str) -> LiftedOperation | None:
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not any(isinstance(target, ast.Name) and target.id == "result" for target in node.targets):
                continue
            source_name = _name(node.value)
            source_ref = variable_sources.get(source_name, source_name)
            if source_ref:
                return LiftedOperation(
                    op_type="passthrough",
                    input_refs=[source_ref],
                    output_ref=output_ref,
                    parameters={},
                    evidence={"source_step_id": record.step_id, "detected_from": "result_assignment"},
                    confidence=0.5,
                )
        return None
