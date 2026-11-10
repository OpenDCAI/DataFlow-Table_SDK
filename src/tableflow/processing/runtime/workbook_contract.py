"""Shared, loss-aware representation of workbook cell facts.

The processing runtime has several readers (Excel COM, openpyxl and the
streaming OOXML reader).  This module is deliberately a small, pure boundary
between those readers and the model-facing evidence.  It describes storage
facts and presentation hints separately; it never infers a business meaning
or decides whether a formula is correct.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import math
import numbers
import re
from collections.abc import Iterable, Mapping
from typing import Any
from xml.etree import ElementTree

from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula


CONTRACT_SCHEMA_VERSION = "dataflow.processing.workbook_cell_fact.v2"
COLOR_INPUT_DESCRIPTION = (
    'Canonical #RRGGBB; also accepts RRGGBB and OOXML 00RRGGBB/FFRRGGBB '
    '(cell alpha is not applied). No color dicts, names, theme/indexed colors or partial alpha.'
)
PIVOT_AGGREGATES = {'sum': -4157, 'count': -4112, 'average': -4106, 'min': -4139, 'max': -4136}
PIVOT_DISPLAY_MODES = {'normal': -4143, 'percent_row': 6, 'percent_column': 7, 'percent_total': 8}
CHART_TYPES = {'column': 51, 'bar': 57, 'line': 4, 'scatter': -4169, 'pie': 5, 'area': 1}
CHART_SUBTYPES = {
    'column': {'clustered': 51, 'stacked': 52, 'percent_stacked': 53},
    'bar': {'clustered': 57, 'stacked': 58, 'percent_stacked': 59},
    'line': {'standard': 4, 'stacked': 63, 'percent_stacked': 64},
    'area': {'standard': 1, 'stacked': 76, 'percent_stacked': 77},
    'scatter': {'markers': -4169, 'lines': 74, 'lines_no_markers': 75,
                'smooth': 72, 'smooth_no_markers': 73},
    'pie': {'standard': 5},
}
DATA_LABEL_PROPERTIES = {'show_value': 'ShowValue', 'show_category_name': 'ShowCategoryName',
                         'show_series_name': 'ShowSeriesName', 'show_percentage': 'ShowPercentage',
                         'show_legend_key': 'ShowLegendKey', 'number_format': 'NumberFormat',
                         'separator': 'Separator', 'position': 'Position'}
DATA_LABEL_POSITIONS = {'above': 0, 'below': 1, 'best_fit': 5, 'center': -4108,
    'inside_base': 4, 'inside_end': 3, 'left': -4131, 'outside_end': 2, 'right': -4152}
TRENDLINE_TYPES = {'linear': -4132, 'logarithmic': -4133, 'polynomial': 3,
                  'power': 4, 'exponential': 5, 'moving_average': 6}
TRENDLINE_PROPERTIES = {'order': 'Order', 'period': 'Period', 'forward': 'Forward',
    'backward': 'Backward', 'intercept': 'Intercept', 'display_equation': 'DisplayEquation',
    'display_r_squared': 'DisplayRSquared', 'name': 'Name'}
MARKER_STYLES = {'none': -4142, 'automatic': -4105, 'circle': 8, 'square': 1,
                 'diamond': 2, 'triangle': 3, 'star': 5, 'plus': 9,
                 'x': -4168, 'dash': -4115, 'dot': -4118}
LEGEND_POSITIONS = {'bottom': -4107, 'top': -4160, 'left': -4131,
                    'right': -4152, 'corner': 2}
CHART_OPTIONS = frozenset({'title', 'x_title', 'y_title', 'markers', 'smooth',
                           'left', 'top', 'width', 'height', 'legend',
                           'legend_position', 'x_axis', 'y_axis', 'subtype',
                           'data_labels', 'trendlines', 'series_options',
                           'secondary_y_title', 'secondary_y_axis'})
# One parameter allow-list is shared by IPC admission and on-demand model help.
# Moving it here does not broaden the executor's accepted requests.
WORKBOOK_PARAMETER_CONTRACTS = {
    'open': ({'input_name', 'output_name'}, {'input_name', 'output_name'}),
    'close': ({'commit'}, set()),
    'read': ({'sheet', 'address', 'formulas'}, {'sheet', 'address'}),
    'read_facts': ({'sheet', 'address', 'calculate', 'include_style', 'fields'}, {'sheet', 'address'}),
    'write': ({'sheet', 'address', 'matrix', 'formulas'}, {'sheet', 'address', 'matrix'}),
    'edit_axis': ({'sheet', 'axis', 'action', 'index', 'count'}, {'sheet', 'axis', 'action', 'index'}),
    'sheets': (set(), set()),
    'add_sheet': ({'name', 'position', 'copy_from'}, {'name', 'position'}),
    'copy_range': ({'sheet', 'address', 'to_sheet', 'to_address', 'mode'},
                   {'sheet', 'address', 'to_sheet', 'to_address'}),
    'pivot': ({'sheet', 'name', 'source_sheet', 'source_range', 'destination', 'rows',
               'columns', 'filters', 'values', 'refresh'}, {'sheet', 'name'}),
    'chart': ({'sheet', 'name', 'kind', 'series'} | CHART_OPTIONS,
              {'sheet', 'name', 'kind', 'series'}),
    'update_chart': ({'sheet', 'name', 'kind', 'series'} | CHART_OPTIONS, {'sheet', 'name'}),
    'chart_info': ({'sheet', 'name', 'series_properties'}, {'sheet', 'name'}),
    'format': ({'sheet', 'address', 'number_format', 'fill', 'bold', 'font_color',
                'wrap', 'conditional_formula'}, {'sheet', 'address'}),
    'objects': ({'sheet'}, {'sheet'}),
    'format_info': ({'sheet', 'address'}, {'sheet', 'address'}),
    'filter': ({'sheet', 'address', 'field', 'criteria', 'operator', 'criteria2'},
               {'sheet', 'address', 'field'}),
    'observe': ({'requests'}, {'requests'}),
}


def native_method_contract(name, *, calculate_arguments=None):
    """One short model contract derived from the admission registry.

    Long-tail option names remain available in method help; this rendering
    cannot broaden the executor's allow-list or change required parameters.
    """
    if name == 'calculate':
        allowed, required = set(calculate_arguments or {}), set()
    else:
        allowed, required = WORKBOOK_PARAMETER_CONTRACTS[name]
    common = {'sheet', 'address', 'matrix', 'formulas', 'name', 'position',
              'source_sheet', 'source_range', 'destination', 'rows', 'columns',
              'values', 'kind', 'series', 'field', 'criteria', 'to_sheet',
              'to_address', 'mode', 'fill', 'conditional_formula', 'number_format',
              'axis', 'action', 'index', 'count', 'focus_cells'}
    # Identity/address first, then required values, then common optional fields.
    priority = ['sheet', 'address', 'name', 'position', 'matrix', 'kind', 'series',
                'source_sheet', 'source_range', 'destination', 'to_sheet', 'to_address',
                'field', 'criteria', 'rows', 'columns', 'values', 'formulas']
    ordered = sorted((required | (allowed & common)),
                     key=lambda key: (priority.index(key) if key in priority else len(priority), key))
    parts = [key if key in required else key + '?' for key in ordered]
    if allowed - set(ordered):
        parts.append('...')
    return {'method': name, 'signature': name + '(' + ','.join(parts) + ')',
            'accepted_parameters': sorted(allowed), 'required_parameters': sorted(required)}


def native_surface_signatures(methods, *, calculate_arguments=None):
    return '; '.join(native_method_contract(name, calculate_arguments=calculate_arguments)['signature']
                     for name in methods)


def workbook_operation_schema(methods, *, include_calculate=False, bind_methods=None, calculate_arguments=None,
                              model_surface=False):
    """Bind JSON method selectors to the existing admission allow-lists.

    Types live once; branches bind allowed names and required parameters. This
    avoids repeating the full chart-option schema for every operation. Semantic
    and workbook-dependent checks remain in validate_native_arguments/Excel.
    The model projection retains common argument types and the bound methods'
    required fields. Other per-method constraints live in on-demand help
    and unchanged runtime admission, rather than every provider request.
    No aliases, coercion or new execution methods are introduced here.
    """
    methods = list(methods)
    contracts = {name: WORKBOOK_PARAMETER_CONTRACTS[name] for name in methods}
    if include_calculate:
        methods.append('calculate')
        contracts['calculate'] = (set(calculate_arguments or {}), set())
    bound = set(methods) if bind_methods is None else set(bind_methods)
    if not bound.issubset(methods):
        raise ValueError('Cannot bind a method outside the public operation surface')
    allowed_names = set().union(*(allowed for allowed, _ in contracts.values()))
    # A compact deployment can bind common methods while retaining the existing
    # executor/help for long-tail options. Do not enumerate every chart-option
    # type on every request just to provide a small read/write tool.
    exposed_names = allowed_names if bind_methods is None else allowed_names & {
        'sheet','address','name','kind','matrix','formulas','position','series','values','markers','smooth'}
    if model_surface:
        # Keep common calls self-contained, including actual Excel objects.
        # Advanced options still pass through to the full canonical validator.
        exposed_names |= allowed_names & {'rows', 'columns', 'filters', 'criteria',
            'field', 'source_sheet', 'source_range', 'destination'}
    properties = {name: {} for name in sorted(exposed_names)}
    if include_calculate and calculate_arguments:
        properties.update(calculate_arguments)
    if model_surface:
        for name in ('markers', 'smooth', 'baseline'):
            properties.pop(name, None)  # Advanced optional types remain in method help/admission.
    # Broad complex types deliberately leave advanced options to the existing
    # executor rather than reject previously legal JSON shapes at this boundary.
    strings = {'sheet','address','name','source_sheet','source_range','destination',
               'to_sheet','to_address','axis','action'}
    nullable_strings = {'kind','title','x_title','y_title','markers','copy_from',
                        'number_format','fill','font_color','conditional_formula'}
    nullable_booleans = {'formulas','refresh','series_properties','bold','wrap','legend','smooth'}
    for name in properties:
        if name in strings:
            properties[name] = {'type':'string'}
        elif name in nullable_strings:
            properties[name] = {'type':['string','null']}
        elif name in nullable_booleans:
            properties[name] = {'type':['boolean','null']}
        elif name in {'position','index','count','field'}:
            properties[name] = {'type':['integer','null']}
    if 'matrix' in properties:
        properties['matrix'] = {'type':['array','string','number','boolean','null'],
            'description':'Values or =formula strings: a 2D array or single-cell scalar. Never put this matrix in formulas.'}
    if 'formulas' in properties:
        properties['formulas']['description'] = 'Boolean: read true=formula text, false=values; write true=execute =strings, false=literal text. Explicit for =strings.'
    if 'series' in properties:
        properties['series'] = {'type':['array','object','null'],
            'description':'One or more {sheet,x,y,name?} objects; x/y are equally sized A1 vectors.',
            'items':{'type':'object','properties':{key:{'type':'string'} for key in ('sheet','x','y','name')}}}
    if 'values' in properties:
        properties['values']['description'] = 'Pivot values: [{field,aggregate,show_as?,caption?}]; aggregate=sum/count/average/min/max.'
    if 'markers' in properties:
        properties['markers']['description'] = 'Global marker style string, not a per-series array.'
    if 'smooth' in properties:
        properties['smooth']['description'] = 'Global smoothing boolean, not a per-series array.'
    for name in ('fill', 'font_color'):
        if name in properties:
            properties[name]['description'] = COLOR_INPUT_DESCRIPTION
    if model_surface:
        groups = {}
        for name, (_, required) in contracts.items():
            if name not in bound:
                continue
            groups.setdefault(tuple(sorted(required)), []).append(name)
        branches = []
        for required, names in groups.items():
            branch = {'properties': {'method': {'enum': names}}}
            if required:
                branch['properties']['arguments'] = {'required': list(required)}
                branch['required'] = ['arguments']
            branches.append(branch)
        for needs_arguments in (True, False):
            names = [name for name, (_, required) in contracts.items()
                     if name not in bound and bool(required) == needs_arguments]
            if names:
                branch = {'properties': {'method': {'enum': names}}}
                if needs_arguments:
                    branch['required'] = ['arguments']
                branches.append(branch)
        return {'type': 'object', 'properties': {
            'method': {'type': 'string', 'enum': methods},
            'arguments': {'type': 'object', 'properties': properties, 'additionalProperties': True}},
            'required': ['method'], 'additionalProperties': False, 'oneOf': branches}
    branches = []
    for name, (allowed, required) in contracts.items():
        if name not in bound:
            continue
        arguments = {'propertyNames':{'enum':sorted(allowed)}} if allowed else {'maxProperties':0}
        if required:
            arguments['required'] = sorted(required)
        branch = {'properties':{'method':{'const':name},'arguments':arguments}}
        if required:
            branch['required'] = ['arguments']
        branches.append(branch)
    remaining = [name for name in methods if name not in bound]
    if remaining:
        # Existing advanced methods keep their full canonical admission. They
        # all take arguments on this deployment; derive even that from contract.
        for needs_arguments in (True,False):
            group = [name for name in remaining if bool(contracts[name][1])==needs_arguments]
            if group:
                branch = {'properties':{'method':{'enum':group}}}
                if needs_arguments:
                    branch['required'] = ['arguments']
                branches.append(branch)
    return {'type':'object','properties':{
        'method':{'type':'string','enum':methods},
        'arguments':{'type':'object','properties':properties,'additionalProperties':bool(remaining)}},
        'required':['method'],'additionalProperties':False,'oneOf':branches}
_MISSING = object()
_ERROR_MARKERS = frozenset({"#REF!", "#VALUE!", "#NAME?", "#DIV/0!", "#N/A", "#NUM!", "#NULL!"})


def normalize_rgb_color(value: Any, *, parameter: str = 'color') -> str:
    """Canonical cell RGB; never guess theme colors or flatten transparency.

    OOXML/openpyxl cell colors commonly carry 00 or FF prefixes. Excel's cell
    Interior/Font.Color has no alpha channel. Accept these explicit conventions
    only; intermediate alpha and symbolic color objects need caller handling.
    """
    if isinstance(value, str):
        if re.fullmatch(r'#[0-9a-fA-F]{6}', value):
            return value.upper()
        if re.fullmatch(r'[0-9a-fA-F]{6}', value):
            return '#' + value.upper()
        if re.fullmatch(r'(?:00|[fF]{2})[0-9a-fA-F]{6}', value):
            return '#' + value[2:].upper()
    raise WorkbookProtocolError('invalid_color', COLOR_INPUT_DESCRIPTION,
        operation='format', details={'parameter': parameter, 'actual': value})


def rgb_to_excel_color(value: str) -> int:
    canonical = normalize_rgb_color(value)
    red, green, blue = (int(canonical[i:i+2], 16) for i in (1, 3, 5))
    return red + (green << 8) + (blue << 16)


def excel_color_to_rgb(value: Any) -> str | None:
    """OLE cell RGB only; Null/mixed/automatic/system values are not RGB."""
    if isinstance(value, numbers.Integral) and not isinstance(value, bool) and 0 <= value <= 0xFFFFFF:
        number = int(value)
        return '#%02X%02X%02X' % (number & 255, (number >> 8) & 255, (number >> 16) & 255)
    return None


class WorkbookProtocolError(ValueError):
    """A structured, backwards-compatible error at the workbook ABI boundary.

    The old runtime exposed ``ValueError``/``RuntimeError`` text only.  Keeping
    this exception a ``ValueError`` subclass preserves that behaviour while
    making the operation, lifecycle phase and possible side effects explicit
    to the service and to audit logs.  ``side_effects`` is deliberately
    conservative: ``unknown`` is never downgraded to ``none`` just because an
    exception happens to be a validation-looking Python type.
    """

    _SIDE_EFFECTS = frozenset({"none", "partial", "unknown"})

    def __init__(
        self,
        code: str,
        message: str,
        *,
        operation: str = "",
        phase: str = "validation",
        side_effects: str = "none",
        request_id: str = "",
        workbook_revision: int | None = None,
        details: Mapping[str, Any] | None = None,
        origin: str = "model_program",
        model_actionable: bool | None = True,
    ) -> None:
        self.code = str(code or "protocol_error")
        self.operation = str(operation or "")
        self.phase = str(phase or "validation")
        normalized_side_effects = str(side_effects or "unknown").casefold()
        self.side_effects = (
            normalized_side_effects
            if normalized_side_effects in self._SIDE_EFFECTS
            else "unknown"
        )
        self.request_id = str(request_id or "")
        self.workbook_revision = workbook_revision
        self.details = dict(details or {})
        self.origin = origin
        self.model_actionable = model_actionable
        super().__init__(str(message))

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe error metadata without a traceback or secret data."""

        return {
            "code": self.code,
            "message": str(self),
            "operation": self.operation,
            "phase": self.phase,
            "side_effects": self.side_effects,
            "request_id": self.request_id,
            "workbook_revision": self.workbook_revision,
            "details": dict(self.details),
            "origin": self.origin,
            "model_actionable": self.model_actionable,
        }


def require_string(value: Any, name: str, *, allow_empty: bool = False) -> str:
    """Require a real string; do not stringify or trim model values.

    Whitespace can be meaningful in worksheet, table and field identities.  A
    caller that owns an enum may explicitly trim its presentation, but the
    shared primitive must not silently turn ``"Revenue "`` into ``"Revenue"``.
    """

    if not isinstance(value, str):
        raise WorkbookProtocolError(
            "invalid_type",
            f"{name} must be a string",
            details={"parameter": name, "expected": "string", "actual": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise WorkbookProtocolError(
            "empty_string",
            f"{name} must not be empty",
            details={"parameter": name},
        )
    return value


def require_strict_bool(value: Any, name: str, *, default: bool | None = None) -> bool:
    """Accept only JSON booleans; ``"false"`` and ``0`` are not booleans."""

    if value is None and default is not None:
        return bool(default)
    if type(value) is not bool:
        raise WorkbookProtocolError(
            "invalid_boolean",
            f"{name} must be a JSON boolean",
            details={"parameter": name, "expected": "boolean", "actual": type(value).__name__},
        )
    return value


def require_integer(
    value: Any,
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    default: int | None = None,
) -> int:
    """Require an integer without accepting bools or numeric strings."""

    if value is None and default is not None:
        result = default
    elif type(value) is not int:
        raise WorkbookProtocolError(
            "invalid_integer",
            f"{name} must be an integer",
            details={"parameter": name, "expected": "integer", "actual": type(value).__name__},
        )
    else:
        result = value
    if minimum is not None and result < minimum:
        raise WorkbookProtocolError(
            "integer_below_minimum",
            f"{name} must be >= {minimum}",
            details={"parameter": name, "minimum": minimum, "actual": result},
        )
    if maximum is not None and result > maximum:
        raise WorkbookProtocolError(
            "integer_above_maximum",
            f"{name} must be <= {maximum}",
            details={"parameter": name, "maximum": maximum, "actual": result},
        )
    return result


def normalize_enum(value: Any, name: str, allowed: Iterable[str], *, aliases: Mapping[str, str] | None = None) -> str:
    """Case-normalize a finite enum and only explicitly documented aliases."""

    # Enum whitespace is presentation noise rather than an object identity;
    # normalize it locally while leaving require_string lossless for sheets
    # and fields.
    text = require_string(value, name).strip()
    values = {str(item).casefold() for item in allowed}
    normalized_aliases = {
        str(key).casefold(): str(item).casefold()
        for key, item in (aliases or {}).items()
    }
    candidate = normalized_aliases.get(text.casefold(), text.casefold())
    if candidate not in values:
        raise WorkbookProtocolError(
            "unknown_enum",
            f"{name} must be one of: {', '.join(sorted(values))}",
            details={"parameter": name, "allowed": sorted(values), "actual": text},
        )
    return candidate


def normalize_string_list(
    value: Any,
    name: str,
    *,
    allow_single: bool = True,
    max_items: int | None = None,
) -> list[str]:
    """Normalize list/tuple or one string without iterating a string by character."""

    if isinstance(value, str):
        if not allow_single:
            raise WorkbookProtocolError(
                "invalid_sequence",
                f"{name} must be an array of strings",
                details={"parameter": name, "actual": "string"},
            )
        raw_items = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raise WorkbookProtocolError(
            "invalid_sequence",
            f"{name} must be a string or an array of strings",
            details={"parameter": name, "actual": type(value).__name__},
        )
    if not raw_items:
        raise WorkbookProtocolError(
            "empty_sequence",
            f"{name} must contain at least one item",
            details={"parameter": name},
        )
    if max_items is not None and len(raw_items) > max_items:
        raise WorkbookProtocolError(
            "sequence_too_long",
            f"{name} supports at most {max_items} items",
            details={"parameter": name, "maximum": max_items, "actual": len(raw_items)},
        )
    result: list[str] = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, str) or not item.strip():
            raise WorkbookProtocolError(
                "invalid_sequence_item",
                f"{name}[{index}] must be a non-empty string",
                details={"parameter": name, "index": index, "actual": type(item).__name__},
            )
        # Field names may intentionally contain leading/trailing whitespace;
        # preserve the exact string once non-emptiness has been established.
        result.append(item)
    return result


def structured_formula(value: Any) -> dict[str, Any] | None:
    """Expose literal OOXML Data Table attributes, not inferred dependencies.

    Data Table formula anchors have no scalar formula text. Their Python object
    representation is not a cell value, and its address is not workbook data.
    """
    if isinstance(value, DataTableFormula):
        return {"kind": "data_table_formula", "attributes": dict(value)}
    return None


def json_safe(value: Any) -> Any:
    """Convert reader values to finite JSON values without changing meaning."""

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, numbers.Real):
        numeric = float(value)
        return numeric if math.isfinite(numeric) else None
    if isinstance(value, ArrayFormula):
        return value.text
    metadata = structured_formula(value)
    if metadata is not None:
        return metadata
    return str(value)


def storage_type(value: Any, formula: Any = None, data_type: Any = "") -> str:
    """Return an Excel storage category, not a guessed business data type."""

    if (isinstance(formula, str) and formula.startswith("=")) or structured_formula(value) is not None:
        return "formula"
    if str(data_type or "").casefold() == "e":
        return "error"
    if value is None:
        return "blank"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)) or isinstance(value, numbers.Real):
        return "number"
    if isinstance(value, (datetime, date, time, timedelta)):
        # Excel stores dates/times as numbers.  An openpyxl datetime is a
        # reader-level interpretation, so its exact serial is marked below.
        return "number"
    if isinstance(value, str):
        return "text"
    return "unknown"


def display_hint(number_format: Any) -> str:
    """Describe a presentation pattern only; do not convert the stored value."""

    if number_format is None:
        return "unknown"
    fmt = str(number_format)
    lowered = fmt.casefold()
    if "%" in fmt:
        return "percentage"
    if "[h]" in lowered or "[m]" in lowered or "[s]" in lowered:
        return "duration"
    # Strip quoted literals, escaped characters and bracketed conditions before
    # looking for date tokens. This remains a display hint, not a semantic
    # date classifier: a literal such as "mm" must not turn a number into a
    # date.
    probe = re.sub(r'"(?:""|[^"])*"', "", lowered)
    probe = re.sub(r'\\.', "", probe)
    probe = re.sub(r'\[[^\]]*\]', "", probe)
    if any(token in probe for token in ("yy", "dd", "mm", "hh", "ss")):
        return "date_or_time"
    if any(token in lowered for token in ("$", "€", "£", "¥")):
        return "currency"
    return "general"


def date_system_from_ooxml(payload: bytes) -> int:
    """Return the workbook date system (1900 or 1904), defaulting to 1900."""

    try:
        root = ElementTree.fromstring(payload)
    except (ElementTree.ParseError, TypeError, ValueError):
        return 1900
    for node in root.iter():
        if str(node.tag).rsplit("}", 1)[-1] != "workbookPr":
            continue
        raw = str(node.attrib.get("date1904") or "").strip().casefold()
        return 1904 if raw in {"1", "true", "yes", "on"} else 1900
    return 1900


def date_system_from_openpyxl(workbook: Any) -> int:
    """Read openpyxl's epoch without assuming a local timezone."""

    epoch = getattr(workbook, "epoch", None)
    if epoch is not None and getattr(epoch, "year", None) == 1904:
        return 1904
    return 1900


def build_cell_fact(
    *,
    coordinate: str,
    value: Any,
    formula: Any = None,
    data_type: Any = "",
    style_id: int = 0,
    number_format: Any = "General",
    has_style: bool = False,
    raw_value: Any = _MISSING,
    raw_value_exact: bool | None = None,
    calculated_value: Any = _MISSING,
    calculation_status: str | None = None,
    date_system: int | None = None,
    source: str = "",
) -> dict[str, Any]:
    """Build the additive contract fields used by all workbook readers.

    Existing callers keep their historical ``value``/``formula`` fields.  The
    ``storage`` and ``display`` objects make ambiguity explicit for new callers
    without silently changing those legacy fields.
    """

    formula_text = formula if isinstance(formula, str) and formula.startswith("=") else None
    formula_metadata = structured_formula(value)
    # OOXML readers occasionally report a formula cell with ``t="n"`` (the
    # cached result's type).  The public fact contract must not make callers
    # reconcile that reader-specific detail, while non-formula data types keep
    # their original Excel value.
    normalized_data_type = "f" if formula_text is not None or formula_metadata else str(data_type or "")
    stored = value if raw_value is _MISSING else raw_value
    kind = storage_type(value, formula_text, normalized_data_type)
    stored_kind = (
        "timedelta" if isinstance(stored, timedelta)
        else "datetime" if isinstance(stored, (datetime, date, time))
        else type(stored).__name__
    )
    if raw_value_exact is None:
        raw_value_exact = not isinstance(stored, (datetime, date, time, timedelta))
    if calculation_status is None:
        calculation_status = "formula_cache_unavailable" if kind == "formula" else (
            "blank" if kind == "blank" else "constant"
        )
    display = None if number_format is None else str(number_format)
    fact: dict[str, Any] = {
        "cell": str(coordinate),
        "value": json_safe(value),
        "formula": formula_text,
        "data_type": normalized_data_type,
        "style_id": int(style_id or 0),
        "number_format": display,
        "has_style": bool(has_style),
        "storage": {
            "type": kind,
            "raw_value": json_safe(stored),
            "raw_value_present": raw_value is not _MISSING,
            "raw_value_type": stored_kind,
            "raw_value_exact": bool(raw_value_exact),
            "formula": formula_text,
            "calculation_status": str(calculation_status),
            "date_system": int(date_system) if date_system in (1900, 1904) else None,
            "source": str(source or "unknown"),
        },
        "display": {
            "number_format": display,
            "hint": display_hint(display),
        },
    }
    if formula_metadata is not None:
        fact["formula_metadata"] = formula_metadata
        fact["storage"]["formula_metadata"] = formula_metadata
    if isinstance(stored, (datetime, date, time, timedelta)):
        fact["storage"]["typed_value"] = json_safe(stored)
        fact["storage"]["typed_value_kind"] = (
            "duration_object" if isinstance(stored, timedelta) else "date_time_object"
        )
    if calculated_value is not _MISSING:
        fact["calculated_value"] = json_safe(calculated_value)
        fact["storage"]["calculated_value"] = json_safe(calculated_value)
    fact["calculation_status"] = str(calculation_status)
    return fact


def normalize_matrix(value: Any, rows: int, columns: int) -> list[list[Any]]:
    """Normalize COM scalar/tuple results to a rectangular matrix."""

    if rows == columns == 1:
        # Excel's COM ABI is inconsistent for a one-cell range: depending on
        # the property and Excel version it may return a scalar, ``(value,)``
        # or ``((value,),)``.  These three representations are uniquely
        # equivalent.  Do not accept a longer vector or a non-1x1 nested
        # matrix here, because choosing an orientation would change intent.
        if not isinstance(value, (list, tuple)):
            return [[value]]
        if len(value) != 1:
            raise ValueError("Excel returned a value with an unexpected matrix shape")
        item = value[0]
        if isinstance(item, (list, tuple)):
            if len(item) != 1:
                raise ValueError("Excel returned a value with an unexpected matrix shape")
            return [[item[0]]]
        return [[item]]
    if isinstance(value, (list, tuple)):
        # pywin32 normally returns a tuple-of-tuples, but some Excel versions
        # collapse a one-dimensional range to a flat tuple.  Restore the
        # declared shape without padding, truncating, or guessing values.
        if rows == 1 and len(value) == columns and all(
            not isinstance(item, (list, tuple)) for item in value
        ):
            return [list(value)]
        if columns == 1 and len(value) == rows and all(
            not isinstance(item, (list, tuple)) for item in value
        ):
            return [[item] for item in value]
        matrix = [list(row) if isinstance(row, (list, tuple)) else [row] for row in value]
        if len(matrix) == rows and all(len(row) == columns for row in matrix):
            return matrix
    # A malformed COM response is a protocol error, not something to pad.
    raise ValueError("Excel returned a value with an unexpected matrix shape")
