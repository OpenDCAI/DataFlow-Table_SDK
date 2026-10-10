"""Explicit operations on a workbook already owned by the private Excel worker.

No task interpretation, backend switching, process launch, or file publication.
The owning worker controls opening, saving, timeouts and disposal. This is the
execution backend, not an additional model planning protocol.
"""
from __future__ import annotations

import math
import json
import re
from openpyxl.utils.cell import range_boundaries as _excel_range_boundaries, get_column_letter

from .workbook_contract import (
    CHART_TYPES, CHART_OPTIONS, MARKER_STYLES, LEGEND_POSITIONS,
    CHART_SUBTYPES, DATA_LABEL_PROPERTIES, DATA_LABEL_POSITIONS,
    TRENDLINE_TYPES, TRENDLINE_PROPERTIES,
    CONTRACT_SCHEMA_VERSION,
    PIVOT_AGGREGATES, PIVOT_DISPLAY_MODES,
    WorkbookProtocolError,
    WORKBOOK_PARAMETER_CONTRACTS,
    build_cell_fact,
    normalize_enum,
    normalize_rgb_color,
    rgb_to_excel_color,
    excel_color_to_rgb,
    normalize_matrix,
    normalize_string_list,
    require_integer,
    require_strict_bool,
    require_string,
)
from .observation_contract import (
    OBSERVATION_FIELDS,
    normalize_observation_fields,
)


MAX_READ_CELLS = 100_000
_NATIVE_READ_FACT_FIELDS = frozenset({
    "value", "formula", "calculation", "format", "style",
})


_NUMBER_FORMAT_COLOR_NAMES = {
    # Excel localizes named colour directives even when callers use the
    # NumberFormat (rather than NumberFormatLocal) property. Numeric/condition
    # directives and quoted text are deliberately outside this ABI translation.
    2052: {  # zh-CN
        "black": "黑色", "white": "白色", "red": "红色", "green": "绿色",
        "blue": "蓝色", "yellow": "黄色", "magenta": "洋红色", "cyan": "青色",
    },
    4100: {  # zh-SG
        "black": "黑色", "white": "白色", "red": "红色", "green": "绿色",
        "blue": "蓝色", "yellow": "黄色", "magenta": "洋红色", "cyan": "青色",
    },
    1028: {  # zh-TW
        "black": "黑色", "white": "白色", "red": "紅色", "green": "綠色",
        "blue": "藍色", "yellow": "黃色", "magenta": "洋紅色", "cyan": "青色",
    },
    3076: {  # zh-HK
        "black": "黑色", "white": "白色", "red": "紅色", "green": "綠色",
        "blue": "藍色", "yellow": "黃色", "magenta": "洋紅色", "cyan": "青色",
    },
    5124: {  # zh-MO
        "black": "黑色", "white": "白色", "red": "紅色", "green": "綠色",
        "blue": "藍色", "yellow": "黃色", "magenta": "洋紅色", "cyan": "青色",
    },
}


def _localize_number_format_color_names(workbook, value):
    """Translate only Excel's documented named colour directives.

    ``[Red]`` is accepted by English Excel and compatible engines, while a
    Chinese Microsoft Excel automation server requires ``[红色]``. The
    model-facing ABI remains locale-neutral. This parser preserves quoted
    literals, escapes, conditions and currency/locale directives verbatim;
    an unknown Office language receives the original string and Excel remains
    the final syntax validator.
    """

    try:
        language_id = int(workbook.Application.LanguageSettings.LanguageID(2))
    except Exception:
        return value, None
    names = _NUMBER_FORMAT_COLOR_NAMES.get(language_id)
    if not names:
        return value, language_id
    output = []
    index = 0
    quoted = False
    while index < len(value):
        character = value[index]
        if character == '"':
            quoted = not quoted
            output.append(character)
            index += 1
            continue
        if character == "\\" and index + 1 < len(value):
            output.append(value[index:index + 2])
            index += 2
            continue
        if not quoted and character == "[":
            end = value.find("]", index + 1)
            if end >= 0:
                token = value[index + 1:end]
                replacement = names.get(token.casefold())
                if replacement is not None:
                    output.append("[" + replacement + "]")
                    index = end + 1
                    continue
        output.append(character)
        index += 1
    return "".join(output), language_id


def range_boundaries(address):
    """Validate a bounded A1 rectangle before making any COM call."""
    try:
        if not isinstance(address, str) or '!' in address or ',' in address:
            raise ValueError('Use one explicit A1 rectangle or anchor')
        bounds = _excel_range_boundaries(address)
        left, top, right, bottom = bounds
        if (None in bounds or not 1 <= left <= right <= 16384
                or not 1 <= top <= bottom <= 1048576):
            raise ValueError('Range is outside Excel bounds')
        return bounds
    except (ValueError, TypeError) as exc:
        raise WorkbookProtocolError('invalid_range', str(exc)) from exc


def _is_missing_worksheet_error(exc: BaseException) -> bool:
    """Recognize only lookup failures when resolving a worksheet.

    COM uses the same broad exception class for an invalid item and for a
    disconnected/busy Excel server. Treating every exception as
    ``unknown_sheet`` hides transport failures and can incorrectly leave a
    transaction marked usable. The narrow lookup markers cover Excel/pywin32
    messages while transport markers always win.
    """

    if isinstance(exc, (KeyError, IndexError, LookupError)):
        return True
    text = str(exc or "").casefold()
    transport_markers = (
        "rpc", "server", "call was rejected", "busy", "timeout", "timed out",
        "disconnected", "not responding", "automation error", "com error",
    )
    if any(marker in text for marker in transport_markers):
        return False
    lookup_markers = (
        "subscript out of range", "invalid index", "not found",
        "does not exist", "no such worksheet", "unknown worksheet",
    )
    return any(marker in text for marker in lookup_markers)


def _looks_like_transport_error(exc: BaseException) -> bool:
    """Identify a lost/busy COM or IPC transport without guessing semantics.

    Optional result properties may legitimately be unavailable on a particular
    Excel object.  They are warnings.  A disconnected or busy Excel server is
    different: continuing would make the mutation's state unknowable, so the
    owner must receive the original execution failure.  Keep this predicate
    limited to transport/type markers; ordinary ``AttributeError`` and
    unsupported-property errors remain optional warnings.
    """

    # ``pywintypes.com_error`` is only the Python wrapper used for both
    # transport failures and ordinary Excel property errors.  The wrapper
    # class is therefore not evidence of a broken server.  Prefer the HRESULT
    # (including the nested EXCEPINFO scode) and only use unambiguous transport
    # text as a last resort.  Excel's common property error 0x800A03EC must
    # remain an optional/read or model-actionable error, not a transport event.
    transport_codes = {
        0x80010001,  # RPC_E_CALL_REJECTED
        0x80010007,  # RPC_E_SERVER_DIED
        0x80010012,  # RPC_E_SERVER_DIED_DNE
        0x80010100,  # RPC_E_SYS_CALL_FAILED
        0x80010108,  # RPC_E_DISCONNECTED
        0x8001010A,  # RPC_E_SERVERCALL_RETRYLATER
        0x800706BA,  # RPC_S_SERVER_UNAVAILABLE
        0x80080005,  # CO_E_SERVER_EXEC_FAILURE
    }

    def _unsigned_code(value):
        if isinstance(value, int):
            return value & 0xFFFFFFFF
        return None

    codes = []
    for value in (
        getattr(exc, "hresult", None),
        *(getattr(exc, "args", ())[:1] if getattr(exc, "args", ()) else ()),
    ):
        code = _unsigned_code(value)
        if code is not None:
            codes.append(code)
    info = getattr(exc, "excepinfo", None)
    if isinstance(info, tuple) and len(info) >= 6:
        code = _unsigned_code(info[5])
        if code is not None:
            codes.append(code)
    if any(code in transport_codes for code in codes):
        return True
    text = f"{type(exc).__name__} {exc}".casefold()
    return any(
        marker in text
        for marker in (
            "rpc server disconnected",
            "rpc server unavailable",
            "call was rejected by callee",
            "server is busy",
            "server busy",
            "timed out waiting for excel",
            "excel is not responding",
        )
    )


def _native_exception_summary(exc: BaseException) -> dict[str, object]:
    """Capture bounded COM evidence without exposing a traceback or paths.

    ``pywintypes.com_error`` uses several slightly different shapes across
    Office/pywin32 versions.  The operation layer records every value that is
    actually present and leaves missing fields explicit.  Responsibility is
    assigned by the service/event router; this helper only preserves facts.
    """

    def _code(value):
        if isinstance(value, int):
            unsigned = value & 0xFFFFFFFF
            return {
                "signed": int(value),
                "unsigned": unsigned,
                "hex": f"0x{unsigned:08X}",
            }
        return None

    result: dict[str, object] = {
        "exception_type": type(exc).__name__,
    }
    hresult = _code(getattr(exc, "hresult", None))
    if (hresult is None and getattr(exc, "args", None)
            and type(exc).__name__.casefold() in {"com_error", "comerror"}):
        hresult = _code(exc.args[0])
    if hresult is not None:
        result["hresult"] = hresult
    excepinfo = getattr(exc, "excepinfo", None)
    if isinstance(excepinfo, tuple):
        # EXCEPINFO.scode is conventionally item 5.  Keep the human summary
        # short; raw tuples can contain localized text or COM objects.
        summary: dict[str, object] = {"length": len(excepinfo)}
        if len(excepinfo) > 1 and excepinfo[1] is not None:
            summary["source"] = str(excepinfo[1])[:160]
        if len(excepinfo) > 2 and excepinfo[2] is not None:
            summary["description"] = str(excepinfo[2])[:320]
        if len(excepinfo) > 5:
            scode = _code(excepinfo[5])
            if scode is not None:
                summary["scode"] = scode
                result["scode"] = scode
        result["excepinfo"] = summary
    result["message"] = str(exc)[:400]
    result["is_com_shaped"] = bool(
        hresult is not None
        or isinstance(excepinfo, tuple)
        or type(exc).__name__.casefold() in {"com_error", "comerror"}
    )
    result["transport"] = _looks_like_transport_error(exc)
    result["resource_failure"] = any(
        isinstance(code, dict) and code.get("unsigned") in {0x8007000E, 0x80070008, 0x80070070}
        for code in (hresult, result.get("scode"))
    )
    return result


def _is_transport_protocol_error(exc: BaseException) -> bool:
    """Return true only for an explicitly preserved transport failure."""

    return isinstance(exc, WorkbookProtocolError) and bool(
        (exc.details or {}).get("transport_error")
    )


def _public_native_value(value, *, limit=240):
    """Return a bounded JSON-safe view of one optional COM property."""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value if not isinstance(value, str) else value[:limit]
    if isinstance(value, (list, tuple)):
        return [_public_native_value(item, limit=limit) for item in list(value)[:100]]
    if isinstance(value, dict):
        return {
            str(key): _public_native_value(item, limit=limit)
            for key, item in list(value.items())[:100]
        }
    return str(value)[:limit]


def normalize_operation_addresses(method, parameters):
    """Normalize explicit matching sheet qualifiers before any native effect."""
    from .observation_contract import unqualify_address
    result = dict(parameters)
    pairs = [('sheet', 'address'), ('source_sheet', 'source_range'),
             ('to_sheet', 'to_address'), ('sheet', 'destination')]
    def convert(sheet, address, parameter):
        try:
            return unqualify_address(address, sheet)
        except ValueError as exc:
            raise WorkbookProtocolError('invalid_address', f'{method}.{parameter}: {exc}',
                operation=method, details={'parameter': parameter}) from exc
    for sheet_key, address_key in pairs:
        if address_key in result and sheet_key in result:
            result[address_key] = convert(result[sheet_key], result[address_key], address_key)
    series = result.get('series')
    if method in {'chart', 'update_chart'} and isinstance(series, (dict, list, tuple)):
        entries = [series] if isinstance(series, dict) else list(series)
        converted = []
        for index, entry in enumerate(entries):
            item = dict(entry) if isinstance(entry, dict) else entry
            if isinstance(item, dict) and isinstance(item.get('sheet'), str):
                for field in ('x', 'y'):
                    if field in item:
                        item[field] = convert(item['sheet'], item[field], f'series[{index}].{field}')
            converted.append(item)
        result['series'] = converted
    return result


def destination_range(address, rows, columns, *, repeat=False):
    """A single cell is an anchor; an explicit rectangle is an exact contract."""
    if not isinstance(address, str) or '!' in address or ',' in address:
        raise WorkbookProtocolError('invalid_operation', 'Use one explicit A1 rectangle or anchor')
    rows = require_integer(rows, 'rows', minimum=1)
    columns = require_integer(columns, 'columns', minimum=1)
    left, top, right, bottom = range_boundaries(address)
    if (None in (left, top, right, bottom) or not 1 <= left <= right <= 16384
            or not 1 <= top <= bottom <= 1048576 or rows * columns > 100000):
        raise WorkbookProtocolError('invalid_operation', 'Destination is outside supported bounds')
    if ':' in address:
        shape = (bottom-top+1, right-left+1)
        if shape[0]*shape[1] > 100000:
            raise WorkbookProtocolError('invalid_operation', 'Destination exceeds 100000 cells')
        if shape != (rows, columns) and not (repeat and shape[0] % rows == 0 and shape[1] % columns == 0):
            raise WorkbookProtocolError('invalid_operation', 'Matrix dimensions must exactly match destination')
        return address
    right, bottom = left + columns - 1, top + rows - 1
    if right > 16384 or bottom > 1048576:
        raise WorkbookProtocolError('invalid_operation', 'Expanded destination is outside Excel bounds')
    return address if rows == columns == 1 else f'{get_column_letter(left)}{top}:{get_column_letter(right)}{bottom}'


def prepare_write_matrix(address, matrix, formulas=False):
    """One pure write validator shared by bridge preflight and native execution."""
    formulas = require_strict_bool(formulas, 'formulas', default=False)
    if isinstance(matrix,str) and matrix.lstrip().startswith('['):
        try:encoded=json.loads(matrix)
        except (ValueError,TypeError):encoded=None
        if isinstance(encoded,list):
            raise WorkbookProtocolError('ambiguous_matrix_encoding',
                'matrix must be a JSON array, not a JSON-encoded array string. For literal array text use [[text]].',
                operation='write')
    if not isinstance(address, str):
        raise WorkbookProtocolError('invalid_address', 'address must be an A1 cell or rectangle', operation='write')
    left, top, right, bottom = range_boundaries(address)
    address_rows, address_columns = bottom - top + 1, right - left + 1
    if not isinstance(matrix, (list, tuple)):
        if address_rows == address_columns == 1:
            matrix = [[matrix]]
    elif matrix and all(not isinstance(item, (list, tuple)) for item in matrix):
        if address_rows == 1 and len(matrix) == address_columns:
            matrix = [list(matrix)]
        elif address_columns == 1 and len(matrix) == address_rows:
            matrix = [[item] for item in matrix]
        elif address_rows == address_columns == 1 and len(matrix) == 1:
            matrix = [[matrix[0]]]
        elif address_rows == address_columns == 1 and len(matrix) > 1:
            raise WorkbookProtocolError('ambiguous_vector_shape',
                'A flat vector needs an explicit one-row or one-column destination; use [[v1, v2]] or [[v1], [v2]]',
                operation='write', details={'address': address, 'length': len(matrix)})
    if (not isinstance(matrix, (list, tuple)) or not matrix
            or not isinstance(matrix[0], (list, tuple)) or not matrix[0]):
        raise WorkbookProtocolError('invalid_operation', 'A nonempty rectangular matrix is required')
    rows, columns = len(matrix), len(matrix[0])
    if any(not isinstance(row, (list, tuple)) or len(row) != columns for row in matrix):
        raise WorkbookProtocolError('invalid_operation', 'A rectangular matrix is required')
    address = destination_range(address, rows, columns)
    for row_index, row in enumerate(matrix):
        for column_index, value in enumerate(row):
            if value is not None and type(value) not in (str, bool, int, float):
                raise WorkbookProtocolError('invalid_operation', 'Only strings, numbers, booleans and null are supported')
            if isinstance(value, float) and not math.isfinite(value):
                raise WorkbookProtocolError('invalid_operation', 'Non-finite numbers require explicit handling')
            # This is a literal syntax error, not a business/formula judge.
            # Never repair it implicitly: the model owns the replacement.
            # Keep literal text legal in values mode and comparisons inside
            # otherwise valid expressions untouched.
            if formulas and isinstance(value, str) and value.lstrip().startswith('=='):
                cell = f'{get_column_letter(left + column_index)}{top + row_index}'
                raise WorkbookProtocolError('invalid_formula_prefix',
                    f'Formula at {cell} starts with ==; use one leading =. No write started.',
                    operation='write', details={'address': address, 'cell': cell,
                        'matrix_position': [row_index, column_index], 'formula': value[:240]})
    return address, matrix, formulas


def prepare_format_parameters(*, number_format=None, fill=None, bold=None,
                              font_color=None, wrap=None, conditional_formula=None):
    """Same pure argument contract at preflight and direct Python execution."""
    for key, value in (('bold', bold), ('wrap', wrap)):
        if value is not None:
            require_strict_bool(value, key)
    if number_format is not None:
        require_string(number_format, 'number_format', allow_empty=True)
    if conditional_formula is not None:
        if not isinstance(conditional_formula, str) or not conditional_formula.startswith('='):
            raise WorkbookProtocolError('invalid_operation',
                'Conditional formatting needs an Excel expression starting with =', operation='format')
        if wrap is not None:
            raise WorkbookProtocolError('invalid_operation', 'Wrapping is a static cell format', operation='format')
    return {'number_format': number_format,
        'fill': normalize_rgb_color(fill, parameter='fill') if fill is not None else None,
        'bold': bold,
        'font_color': normalize_rgb_color(font_color, parameter='font_color') if font_color is not None else None,
        'wrap': wrap, 'conditional_formula': conditional_formula}


FILTER_OPERATORS = {'and': 1, 'or': 2, 'values': 7}


def prepare_filter_parameters(address, field, criteria=None, *, operator=None, criteria2=None):
    """Validate literal filter syntax, not whether a business filter is right."""
    left, top, right, bottom = range_boundaries(address)
    columns = right - left + 1
    if bottom - top + 1 < 2 or type(field) is not int or not 1 <= field <= columns:
        raise WorkbookProtocolError('invalid_filter_field',
            'Filter requires a header and data rows, and a one-based field within the range',
            operation='filter', details={'expected': 'one_based_range_offset', 'columns': columns, 'actual': field})
    if operator is not None:
        operator = normalize_enum(operator, 'operator', FILTER_OPERATORS)
    if operator in ('and', 'or') and (criteria is None or criteria2 is None):
        raise WorkbookProtocolError('invalid_operation', 'Compound filters require both criteria')
    if criteria2 is not None and operator not in ('and', 'or'):
        raise WorkbookProtocolError('invalid_operation', 'Second criterion requires and/or')
    if operator == 'values':
        if not isinstance(criteria, (list, tuple)) or not criteria or any(not isinstance(v, str) for v in criteria):
            raise WorkbookProtocolError('invalid_operation', 'values requires a nonempty list of strings')
    elif criteria is not None and not isinstance(criteria, str):
        raise WorkbookProtocolError('invalid_operation', 'Use an Excel criterion string, or None to clear the field')
    if criteria2 is not None and not isinstance(criteria2, str):
        raise WorkbookProtocolError('invalid_operation', 'Second criterion must be a string')
    return operator


def validate_native_arguments(method, parameters):
    """Pure admission checks. Workbook-dependent facts still belong to Excel.

    No coercion of item wrappers, string booleans, or numeric strings. Reuse the
    executor's pure validators; do not guess sheet existence, headers or kinds
    of existing charts while admitting a sequence of mutations.
    """
    if method not in WORKBOOK_PARAMETER_CONTRACTS or method in {'open', 'close'}:
        raise WorkbookProtocolError('unknown_method', 'Unknown public native method', operation=method)
    allowed, required = WORKBOOK_PARAMETER_CONTRACTS[method]
    if not isinstance(parameters, dict) or set(parameters) - allowed or required - set(parameters):
        raise WorkbookProtocolError('invalid_arguments', 'Arguments do not match the native method contract',
            operation=method, details={'allowed': sorted(allowed), 'required': sorted(required)})
    p = normalize_operation_addresses(method, parameters)
    for key in ('sheet', 'source_sheet', 'to_sheet', 'copy_from'):
        if key in required or p.get(key) is not None:
            require_string(p[key], key)
    for key in ('address', 'source_range', 'to_address', 'destination'):
        if p.get(key) is not None:
            range_boundaries(p[key])
    for key, default in (('formulas', False), ('calculate', True), ('include_style', False),
                         ('refresh', False), ('series_properties', False)):
        if key in p:
            require_strict_bool(p[key], key, default=default)
    if method == 'write':
        prepare_write_matrix(p['address'], p['matrix'], p.get('formulas', False))
    elif method == 'copy_range':
        p['mode'] = normalize_enum(p.get('mode', 'all'), 'mode', {'all', 'values', 'formulas', 'formats'})
        left, top, right, bottom = range_boundaries(p['address'])
        destination_range(p['to_address'], bottom-top+1, right-left+1, repeat=True)
    elif method == 'add_sheet':
        require_string(p['name'], 'name')
        require_integer(p['position'], 'position', minimum=0)
    elif method == 'edit_axis':
        axis = normalize_enum(p['axis'], 'axis', {'row', 'column'})
        normalize_enum(p['action'], 'action', {'insert', 'delete'})
        limit = 1048576 if axis == 'row' else 16384
        index = require_integer(p['index'], 'index', minimum=1, maximum=limit)
        require_integer(p.get('count', 1), 'count', minimum=1, maximum=limit-index+1)
    elif method in {'chart', 'update_chart'}:
        require_string(p['name'], 'name')
        kind = normalize_enum(p.get('kind'), 'kind', CHART_TYPES) if method == 'chart' or p.get('kind') is not None else None
        options = {k: v for k, v in p.items() if k in CHART_OPTIONS}
        # update_chart may inherit its kind from the workbook. Defer only
        # kind-dependent options instead of rejecting valid existing charts.
        deferred = {'subtype', 'trendlines', 'data_labels'} if kind is None else set()
        WorkbookOperations._chart_options({k: v for k, v in options.items() if k not in deferred}, kind)
        series = p.get('series')
        if series is not None:
            entries = [series] if isinstance(series, dict) else series
            if not isinstance(entries, (list, tuple)) or not entries:
                raise WorkbookProtocolError('invalid_operation', 'series must be a nonempty array')
            for index, item in enumerate(entries):
                if not isinstance(item, dict) or set(item) - {'sheet', 'x', 'y', 'name'}:
                    raise WorkbookProtocolError('invalid_operation', f'series[{index}] supports sheet, x, y and optional name')
                for key in ('sheet', 'x', 'y'):
                    require_string(item.get(key), f'series[{index}].{key}')
                if item.get('name') is not None:
                    require_string(item['name'], f'series[{index}].name')
                a, b = range_boundaries(item['x']), range_boundaries(item['y'])
                xr, xc = a[3]-a[1]+1, a[2]-a[0]+1
                yr, yc = b[3]-b[1]+1, b[2]-b[0]+1
                if min(xr, xc) != 1 or min(yr, yc) != 1 or xr*xc != yr*yc:
                    raise WorkbookProtocolError('invalid_operation', 'Series X/Y must be equally sized vectors')
    elif method == 'pivot':
        require_string(p['name'], 'name')
        if not p.get('refresh', False):
            for key in ('source_sheet', 'source_range', 'destination'):
                require_string(p.get(key), key)
            for key in ('rows', 'columns', 'filters'):
                if p.get(key) is not None and p[key] != []:
                    normalize_string_list(p[key], key)
            values = p.get('values')
            entries = [values] if isinstance(values, dict) else values
            if not isinstance(entries, (list, tuple)) or not entries:
                raise WorkbookProtocolError('invalid_operation', 'values must be a nonempty array of value specifications')
            for spec in entries:
                if not isinstance(spec, dict) or set(spec) - {'field', 'aggregate', 'show_as', 'caption'}:
                    raise WorkbookProtocolError('invalid_operation', 'Pivot values support field, aggregate, show_as and caption')
                require_string(spec.get('field'), 'values.field')
                normalize_enum(spec.get('aggregate'), 'values.aggregate', PIVOT_AGGREGATES, aliases={'avg': 'average'})
                normalize_enum(spec.get('show_as', 'normal'), 'values.show_as', PIVOT_DISPLAY_MODES,
                    aliases={'percentrow': 'percent_row', 'percentcolumn': 'percent_column', 'percenttotal': 'percent_total'})
                if spec.get('caption') is not None:
                    require_string(spec['caption'], 'values.caption')
    elif method == 'format':
        prepared = prepare_format_parameters(**{key: value for key, value in p.items()
            if key not in {'sheet', 'address'}})
        p.update({key: prepared[key] for key in p if key in prepared})
    elif method == 'filter':
        prepare_filter_parameters(p['address'], p['field'], p.get('criteria'),
            operator=p.get('operator'), criteria2=p.get('criteria2'))
    elif method == 'observe' and not isinstance(p['requests'], list):
        raise WorkbookProtocolError('invalid_type', 'requests must be an array')
    return p


def _number_format_matrix(target, raw_formats, rows, columns, read_call):
    """Resolve Excel's scalar-or-Null NumberFormat contract.

    Excel returns one format string when every cell shares a format and Null
    when a multi-cell range is mixed.  Null is not ``General``.  When the
    range exposes ``Cells`` we read the bounded per-cell formats; otherwise we
    preserve explicit ``None`` entries so callers can see that the format is
    unknown/mixed rather than silently broadcasting a guessed value.
    """

    if isinstance(raw_formats, str):
        return [[raw_formats for _ in range(columns)] for _ in range(rows)], "uniform"
    if raw_formats is not None:
        try:
            return normalize_matrix(raw_formats, rows, columns), "matrix"
        except ValueError:
            pass

    # Reuse the exact format-run reader used by content-preserving writes.
    # A per-column split budget bounds overhead for checkerboard/unique formats;
    # unresolved runs fall back to cells, not guessed formats. No extra COM
    # coordinate reads are needed to reconstruct the result matrix.
    if hasattr(target, "Columns") and hasattr(target, "Worksheet"):
        resolved = [[None for _ in range(columns)] for _ in range(rows)]

        def on_run(first_row, last_row, column, fmt):
            for row in range(first_row - 1, last_row):
                if column is None:
                    resolved[row] = [fmt] * columns
                else:
                    resolved[row][column - 1] = fmt

        try:
            _capture_number_formats(
                target, rows, columns, read_call, on_run=on_run,
                split_budget=max(2, rows // 16), allow_unknown=True,
            )
            return resolved, "per_cell"
        except Exception as exc:
            if _is_transport_protocol_error(exc) or _looks_like_transport_error(exc):
                raise
            return [[None for _ in range(columns)] for _ in range(rows)], "mixed_unknown"

    cells = getattr(target, "Cells", None)
    if cells is not None and not (rows == columns == 1 and raw_formats is None):
        resolved = []
        try:
            for row in range(rows):
                current = []
                for column in range(columns):
                    cell = read_call(
                        f"operation_read_facts_format_cell_{row + 1}_{column + 1}",
                        lambda row=row, column=column: cells(row + 1, column + 1),
                    )
                    current.append(read_call(
                        f"operation_read_facts_format_value_{row + 1}_{column + 1}",
                        lambda cell=cell: cell.NumberFormat,
                    ))
                resolved.append(current)
            return resolved, "per_cell"
        except Exception as exc:
            if _is_transport_protocol_error(exc) or _looks_like_transport_error(exc):
                raise
            # Fall through to an explicit mixed/unknown matrix.  Do not turn
            # an inaccessible format into General.
            pass
    return [[None for _ in range(columns)] for _ in range(rows)], "mixed_unknown"


def _capture_number_formats(target, rows, columns, read_call, *, on_run=None,
                            split_budget=None, allow_unknown=False):
    """Snapshot destination formats before content-only writes.

    Uniform ranges need one read. Mixed ranges are split by column and then
    vertical runs, avoiding per-cell traffic for ordinary formatted tables.
    Null means mixed/unknown, never General. Failed reads precede mutation.
    """
    saved = []
    budgets = {}

    def emit(region, first_row, last_row, column, fmt):
        if on_run is None:
            saved.append((region, fmt))
        else:
            on_run(first_row, last_row, column, fmt)

    def read_cells(first_row, last_row, column):
        for row in range(first_row, last_row + 1):
            cell = read_call('operation_capture_format_cell',
                             lambda row=row: target.Cells(row, column))
            fmt = read_call('operation_capture_number_format', lambda: cell.NumberFormat)
            if not isinstance(fmt, str) and not (allow_unknown and fmt is None):
                raise RuntimeError('Excel returned an unknown single-cell NumberFormat')
            emit(cell, row, row, column, fmt)

    def visit(region, first_row, last_row, column=None):
        fmt = read_call('operation_capture_number_format', lambda: region.NumberFormat)
        if isinstance(fmt, str):
            emit(region, first_row, last_row, column, fmt)
            return
        if fmt is not None:
            raise RuntimeError('Excel returned an invalid NumberFormat state')
        if column is None and columns > 1:
            for index in range(1, columns + 1):
                part = read_call('operation_capture_format_column', lambda index=index: target.Columns.Item(index))
                visit(part, 1, rows, index)
            return
        if first_row == last_row:
            if allow_unknown:
                emit(region, first_row, last_row, column, None)
                return
            raise RuntimeError('Excel returned an unknown single-cell NumberFormat')
        if split_budget is not None:
            key = column or 1
            if budgets.get(key, 0) >= split_budget:
                read_cells(first_row, last_row, key)
                return
            budgets[key] = budgets.get(key, 0) + 1
        middle = (first_row + last_row) // 2
        for start, end in ((first_row, middle), (middle + 1, last_row)):
            def subrange(start=start, end=end):
                return target.Worksheet.Range(target.Cells(start, column or 1), target.Cells(end, column or 1))
            part = read_call('operation_capture_format_run', subrange)
            visit(part, start, end, column or 1)

    visit(target, 1, rows)
    return saved


def _restore_number_formats(saved):
    # A restoration error is a partial mutation, not successful delivery.
    # Do not run in finally: that could replace a failed write's primary error.
    for region, fmt in saved:
        region.NumberFormat = fmt


class WorkbookOperations:
    def __init__(self, workbook, read_call, before_read=None, artifact_name=""):
        self._workbook = workbook
        self._read_call = read_call
        self._before_read = before_read
        # The live workbook is opened against one output basename.  Keep the
        # identity here so an optional observe artifact_name cannot silently
        # point at a different candidate or input file.  Direct unit callers
        # may omit it; a supplied artifact_name is then rejected as unknown.
        self.artifact_name = str(artifact_name or "")
        self.receipts = []
        # Operation events are the historical call log.  Operation results
        # are a separate live-state projection for the script that just ran;
        # keeping both avoids changing any existing return type or pretending
        # that a call parameter is proof of the saved workbook state.
        self.operation_results = []
        self.last_operation_result = None
        # ``pivot``/``chart`` historically returned the result of an object
        # directory scan.  Keep that dictionary shape for compatibility, but
        # do not pay for a second full scan after every mutation.  An entry is
        # populated only by an explicit ``objects(sheet)`` call.
        self._object_directory_cache = {}
        self.workbook_revision = 0
        self._operation_name = ""
        self._operation_phase = "idle"
        self._mutation_started = False

    def begin_operation(self, name: str) -> None:
        """Start a request boundary used by the service's poison policy."""

        self._operation_name = str(name or "")
        self._operation_phase = "validation"
        self._mutation_started = False
        self.last_operation_result = None

    @property
    def operation_phase(self) -> str:
        return self._operation_phase

    @property
    def mutation_started(self) -> bool:
        return self._mutation_started

    def _begin_mutation(self) -> None:
        self._mutation_started = True
        self._operation_phase = "mutation"

    def _safe_read_call(self, stage, action):
        """Run a COM read without downgrading an uncertain transport state.

        A lookup/shape validation error is raised by the caller before this
        helper. Once a COM read has started, however, a generic exception can
        mean Excel is busy or disconnected. Preserve structured ``unknown``
        side effects so the service will not publish or blindly retry a
        transaction whose state is not proven.
        """

        try:
            return self._read_call(stage, action)
        except WorkbookProtocolError:
            raise
        except Exception as exc:
            raise WorkbookProtocolError(
                'workbook_read_failed',
                'Workbook read failed before a reliable result was returned',
                operation=self._operation_name or stage,
                phase='read',
                side_effects='unknown',
                origin='unknown', model_actionable=None,
                details={
                    'stage': stage,
                    'reason': type(exc).__name__,
                    # Keep the diagnostic bounded and free of workbook paths;
                    # this is private execution evidence, not model prose.
                    'exception': str(exc)[:240],
                    'transport_error': _looks_like_transport_error(exc),
                },
            ) from exc

    def _ensure_range_values_current(self, target, stage):
        """Reuse the service's per-revision value-read calculation barrier.

        Value-consuming operations must not snapshot formula caches while the
        private Excel session is in manual calculation mode. Formula text,
        formats and proved constant-only ranges need no calculation. Off mode
        is still owned by the existing callback; do not add another calculator.
        """
        if self._before_read is None:
            return
        has_formula = self._safe_read_call(stage, lambda: getattr(target, 'HasFormula', None))
        if has_formula is not False:
            self._before_read(self.workbook_revision)

    @staticmethod
    def _a1_address(value):
        """Read a COM range address without making it a semantic guess."""

        if value is None:
            return None
        try:
            address = getattr(value, "Address")
            if callable(address):
                address = address()
        except Exception as exc:
            if _looks_like_transport_error(exc):
                raise
            return None
        if not isinstance(address, str) or not address:
            return None
        address = address.replace("$", "")
        # A live Range may report ``'Sheet'!A1:B2``.  The sheet is already
        # carried by the outer result, so keep only the range component.
        return address.rsplit("!", 1)[-1]

    def _generic_operation_result(self, receipt):
        operation = str(receipt.get("operation") or "")
        sheet = receipt.get("sheet")
        name = receipt.get("name")
        target = receipt.get("range") or receipt.get("destination")
        result_ranges = {"target": [str(target)]} if isinstance(target, str) and target else {}
        result = {
            "operation": operation,
            "sheet": str(sheet) if isinstance(sheet, str) and sheet else None,
            "object_name": str(name) if isinstance(name, str) and name else None,
            "object_kind": (
                "chart" if operation in {"chart", "update_chart"}
                else "pivot" if operation == "pivot"
                else None
            ),
            "source_state": "live",
            "workbook_revision": self.workbook_revision,
            "read_status": "complete",
            "result_ranges": result_ranges,
            "range_partition_status": "not_applicable",
            "read_errors": [],
            "changed_ranges": (
                [{"sheet": sheet, "range": target}]
                if isinstance(sheet, str) and isinstance(target, str) and target
                else []
            ),
        }
        # Keep null-free common fields compact while retaining the stable
        # operation-result shape for consumers that inspect the key.
        result = {key: value for key, value in result.items() if value is not None}
        for key in ("cells", "rows", "columns", "formulas", "mode", "field", "criteria", "operator", "criteria2"):
            if key in receipt:
                result[key] = _public_native_value(receipt[key])
        return result

    def _replace_last_operation_result(self, result):
        result = dict(result or {})
        result.setdefault("workbook_revision", self.workbook_revision)
        self.last_operation_result = result
        if self.operation_results:
            self.operation_results[-1] = result

    def _record_mutation(self, receipt):
        """Record a successful mutation with a monotonic workbook revision."""

        self._mutation_started = True
        self._operation_phase = "completed"
        self.workbook_revision += 1
        event = dict(receipt)
        event['workbook_revision'] = self.workbook_revision
        self.receipts.append(event)
        result = self._generic_operation_result(event)
        self.last_operation_result = result
        self.operation_results.append(result)

    def _optional_result_read(self, errors, key, action):
        """Read optional native state without turning success into failure."""

        try:
            return self._safe_read_call("operation_result_" + str(key), action)
        except WorkbookProtocolError as exc:
            # Unsupported/optional properties are allowed to be absent.  A
            # real transport failure (or an already-unknown side effect) must
            # still escape so the service can poison/pause the transaction.
            if bool((exc.details or {}).get("transport_error")):
                raise
            errors.append({
                "property": str(key),
                "code": exc.code,
                "error": str(exc)[:240],
            })
            return None
        except Exception as exc:
            if _looks_like_transport_error(exc):
                raise
            errors.append({"property": str(key), "error": str(exc)[:240]})
            return None

    def _collection_names(self, owner, attribute, errors):
        collection = self._optional_result_read(
            errors, attribute, lambda: getattr(owner, attribute)
        )
        if collection is None:
            return None
        try:
            count = int(self._optional_result_read(
                errors, attribute + "_count", lambda: collection.Count
            ) or 0)
        except (TypeError, ValueError):
            errors.append({"property": attribute, "error": "invalid collection count"})
            return None
        names = []
        for index in range(1, min(count, 100) + 1):
            item = self._optional_result_read(
                errors, f"{attribute}_{index}", lambda index=index: collection.Item(index)
            )
            if item is None:
                continue
            value = self._optional_result_read(
                errors, f"{attribute}_{index}_name", lambda item=item: (
                    getattr(item, "Name", None) or getattr(item, "SourceName", None)
                )
            )
            if value not in (None, ""):
                names.append(str(value))
        return names

    @staticmethod
    def _axis_runs(kinds, start):
        """Compress adjacent equal native line types without losing positions."""
        runs = []
        for offset, kind in enumerate(kinds):
            position = start + offset
            if runs and runs[-1][2] == kind:
                runs[-1] = (runs[-1][0], position, kind)
            else:
                runs.append((position, position, kind))
        return runs

    def _pivot_body_partition(self, table, address, errors, *, all_regular=False, axis_depths=(1, 1)):
        """Partition visible body cells using Excel's typed row/column lines.

        PivotCellType=Value alone is insufficient: total values also have that
        type. PivotRowAxis/ColumnAxis lines distinguish regular/subtotal/
        grand-total/blank (0/1/2/3). Never inspect localized captions. Queries
        are O(rows+columns), bounded; fragmented outputs are not silently cut.
        """
        left, top, right, bottom = range_boundaries(address)
        nr, nc = bottom-top+1, right-left+1
        if any(type(depth) is not int or depth < 0 for depth in axis_depths):
            return None, 'Native field depth unavailable'
        if all_regular and max(axis_depths) <= 1:
            row_runs, col_runs = [(top, bottom, 0)], [(left, right, 0)]
        else:
            if nr + nc > 512:
                return None, 'Native line partition exceeds 512 row/column reads; not scanned'
            body = None
            if max(axis_depths) > 1:
                measures = self._optional_result_read(errors, 'partition_measure_count', lambda: table.DataFields.Count)
                if measures != 1:
                    return None, 'Multi-level/multi-measure partition is not proven; native body remains available'
                body = self._optional_result_read(errors, 'partition_body', lambda: table.DataBodyRange)
                if body is None:
                    return None, 'Native body unavailable'
            kinds = []
            for axis, length, depth in (('row', nr, axis_depths[0]), ('column', nc, axis_depths[1])):
                lines = self._optional_result_read(errors, f'partition_{axis}_lines', lambda: (
                    table.PivotRowAxis.PivotLines if axis == 'row' else table.PivotColumnAxis.PivotLines))
                if lines is None:
                    return None, 'Native axis lines unavailable'
                count = self._optional_result_read(errors, f'partition_{axis}_count', lambda: lines.Count)
                if type(count) is not int or count != length:
                    return None, 'Native line count does not match visible body; no inferred mapping'
                current = []
                for i in range(1, length + 1):
                    def read_line(i=i, axis=axis):
                        line = lines.Item(i)
                        # The table's visible axis must cover the entire body
                        # with matching count and native sequential positions.
                        # Unlike PivotLineCells.Range this also works for a
                        # data-field-only column axis. No caption interpretation.
                        return line.LineType, line.Position
                    value = self._optional_result_read(errors, f'partition_{axis}_{i}', read_line)
                    if not isinstance(value, tuple) or len(value) != 2:
                        return None, 'Native line type unavailable; no inferred partition'
                    kind, position = value
                    if (type(kind) is not int or kind not in (0, 1, 2, 3)
                            or type(position) is not int or position != i):
                        return None, 'Native line type/order not proven for the body'
                    if kind == 0 and depth > 1:
                        # Compact-layout parent aggregates can be LineType=0.
                        # Bound member count distinguishes them from full-depth
                        # rows without interpreting labels or numeric contents.
                        def member_count(i=i, axis=axis):
                            cell = body.Cells(i, 1) if axis == 'row' else body.Cells(1, i)
                            members = cell.PivotCell.RowItems if axis == 'row' else cell.PivotCell.ColumnItems
                            return members.Count
                        count = self._optional_result_read(errors, f'partition_{axis}_{i}_members', member_count)
                        if type(count) is not int or not 0 <= count <= depth:
                            return None, 'Native member depth unavailable; no inferred leaf range'
                        if count < depth:
                            kind = 4  # explicit parent/collapsed aggregate, not a guessed subtotal
                    current.append(kind)
                kinds.append(current)
            row_runs = self._axis_runs(kinds[0], top)
            col_runs = self._axis_runs(kinds[1], left)
        if len(row_runs) * len(col_runs) > 256:
            return None, 'Native partition exceeds 256 rectangles; not truncated into a complete result'
        ranges = {'data': [], 'subtotals': [], 'grand_totals': [], 'blank': [], 'group_aggregates': []}
        for r0, r1, rk in row_runs:
            for c0, c1, ck in col_runs:
                # Blank lines have no values; grand totals dominate subtotal
                # intersections. These are disjoint body partitions.
                kind = 'blank' if 3 in (rk, ck) else (
                    'grand_totals' if 2 in (rk, ck) else (
                        'subtotals' if 1 in (rk, ck) else (
                            'group_aggregates' if 4 in (rk, ck) else 'data')))
                ranges[kind].append(f'{get_column_letter(c0)}{r0}:{get_column_letter(c1)}{r1}')
        return (ranges, row_runs, col_runs), 'Excel typed visible row/column lines (not caption matching)'

    @staticmethod
    def _pivot_regular_labels(addresses, runs, *, row_axis):
        output = []
        for address in addresses:
            left, top, right, bottom = range_boundaries(address)
            for first, last, kind in runs:
                if kind != 0:
                    continue
                r0, r1 = (max(top, first), min(bottom, last)) if row_axis else (top, bottom)
                c0, c1 = (left, right) if row_axis else (max(left, first), min(right, last))
                if r0 <= r1 and c0 <= c1:
                    output.append(f'{get_column_letter(c0)}{r0}:{get_column_letter(c1)}{r1}')
        return output

    def _pivot_operation_result(self, sheet, name, table, *, source_state="live"):
        errors = []
        whole = []
        for key in ("TableRange1", "TableRange2"):
            address = self._a1_address(
                self._optional_result_read(errors, key, lambda key=key: getattr(table, key))
            )
            if address and address not in whole:
                whole.append(address)
        result_ranges = {"whole": whole}
        for key, output in (
            ("RowRange", "row_labels"),
            ("ColumnRange", "column_labels"),
            ("PageRange", "filters"),
            # DataBodyRange is the native Excel body projection.  It is not
            # automatically a leaf/data-only range: Excel may include
            # subtotals or grand totals in the same rectangle.
            ("DataBodyRange", "native_data_body"),
        ):
            address = self._a1_address(
                self._optional_result_read(errors, key, lambda key=key: getattr(table, key))
            )
            result_ranges[output] = [address] if address else []
        row_grand = self._optional_result_read(errors, "row_grand", lambda: bool(table.RowGrand))
        column_grand = self._optional_result_read(errors, "column_grand", lambda: bool(table.ColumnGrand))
        native_data_body = list(result_ranges.get("native_data_body") or [])
        # Grand totals and field subtotals are independent Excel settings.
        # An unreadable/unsupported subtotal setting is not evidence of absence.
        subtotals_disabled = True
        axis_depths = []
        for axis in ("RowFields", "ColumnFields"):
            fields = self._optional_result_read(errors, axis, lambda axis=axis: getattr(table, axis))
            count = self._optional_result_read(errors, axis + "_count", lambda: fields.Count)
            axis_depths.append(count)
            if not isinstance(count, int) or not 0 <= count <= 100:
                subtotals_disabled = False
                continue
            for index in range(1, count + 1):
                flags = self._optional_result_read(
                    errors, f"{axis}_{index}_subtotals",
                    lambda index=index: fields.Item(index).Subtotals,
                )
                if not isinstance(flags, (list, tuple)) or len(flags) != 12 or any(
                    flag is not False and not (type(flag) is int and flag == 0)
                    for flag in flags
                ):
                    subtotals_disabled = False
        # We can expose a data range as a reusable leaf only when Excel itself
        # proves that both grand-total switches are disabled and every range
        # needed for the partition was read.  Optional layout ranges such as
        # ColumnRange are not required for this proof: some valid row-only
        # pivots reject that COM property even though DataBodyRange and the
        # total switches are reliable.  Keep those optional read errors in
        # the receipt, but do not discard an otherwise proven leaf range.
        essential_partition_errors = {
            str(item.get("property"))
            for item in errors
            if str(item.get("property")) in {"DataBodyRange", "row_grand", "column_grand"}
        }
        partition_proven = (
            bool(native_data_body)
            and not essential_partition_errors
            and row_grand is False
            and column_grand is False
            and subtotals_disabled
        )
        result_ranges["data"] = list(native_data_body) if partition_proven else []
        result_ranges["grand_totals"] = []
        partition_reason = 'Native data body unavailable'
        if len(native_data_body) == 1:
            partition, partition_reason = self._pivot_body_partition(
                table, native_data_body[0], errors, all_regular=partition_proven,
                axis_depths=tuple(axis_depths),
            )
            if partition is not None:
                ranges, row_runs, col_runs = partition
                result_ranges.update(ranges)
                result_ranges['data_row_labels'] = self._pivot_regular_labels(
                    result_ranges.get('row_labels', []), row_runs, row_axis=True)
                result_ranges['data_column_labels'] = self._pivot_regular_labels(
                    result_ranges.get('column_labels', []), col_runs, row_axis=False)
                partition_proven = True
            else:
                # A setting-only proof cannot override an unresolved visible
                # hierarchy (e.g. collapsed multi-level groups).
                result_ranges['data'] = []
                partition_proven = False
        result = {
            "operation": "pivot",
            "sheet": str(sheet),
            "object_name": str(name),
            "object_id": f"{sheet}!pivot:{name}",
            "object_kind": "pivot",
            "source_state": source_state,
            "workbook_revision": self.workbook_revision,
            "read_status": "partial" if errors else "complete",
            "result_ranges": result_ranges,
            "range_partition_status": "complete" if partition_proven else "unavailable",
            "range_partition_reason": partition_reason,
            "range_partition_scope": "visible_pivot_body",
            "grand_totals_status": {
                "row_enabled": row_grand,
                "column_enabled": column_grand,
                "ranges": result_ranges['grand_totals'],
                "reason": partition_reason,
            },
            "row_fields": self._collection_names(table, "RowFields", errors),
            "column_fields": self._collection_names(table, "ColumnFields", errors),
            "page_fields": self._collection_names(table, "PageFields", errors),
            "data_fields": self._collection_names(table, "DataFields", errors),
            "read_errors": errors,
        }
        result["read_status"] = "partial" if errors else "complete"
        return result

    def _chart_operation_result(self, sheet, name, chart, container=None):
        errors = []
        actual_name = self._optional_result_read(errors, "chart_name", lambda: container.Name) if container is not None else name
        chart_type = self._optional_result_read(errors, "chart_type", lambda: int(chart.ChartType))
        count = self._optional_result_read(errors, "series_count", lambda: int(chart.SeriesCollection().Count))
        series = []
        for index in range(1, min(int(count or 0), 100) + 1):
            line = self._optional_result_read(
                errors, f"series_{index}", lambda index=index: chart.SeriesCollection(index)
            )
            if line is None:
                continue
            x_value = self._optional_result_read(errors, f"series_{index}_x", lambda line=line: line.XValues)
            y_value = self._optional_result_read(errors, f"series_{index}_y", lambda line=line: line.Values)
            x_ref = self._a1_address(x_value)
            y_ref = self._a1_address(y_value)
            formula = self._optional_result_read(errors, f"series_{index}_formula", lambda line=line: str(line.Formula))
            try:
                x_count = len(x_value) if x_ref is None and isinstance(x_value, (list, tuple)) else None
            except TypeError:
                x_count = None
            try:
                y_count = len(y_value) if y_ref is None and isinstance(y_value, (list, tuple)) else None
            except TypeError:
                y_count = None
            point_count = self._optional_result_read(
                errors, f"series_{index}_points", lambda line=line: int(line.Points().Count)
            )
            series.append({
                "index": index,
                "name": self._optional_result_read(errors, f"series_{index}_name", lambda line=line: str(line.Name)),
                "formula": formula,
                "x_ref": x_ref,
                "y_ref": y_ref,
                "x_point_count": x_count,
                "y_point_count": y_count,
                "point_count": point_count,
            })
        title_present = self._optional_result_read(errors, "title_present", lambda: bool(chart.HasTitle))
        title = self._optional_result_read(
            errors, "title", lambda: str(chart.ChartTitle.Text)
        ) if title_present else None
        legend = self._optional_result_read(errors, "legend", lambda: bool(chart.HasLegend))
        return {
            "operation": "chart",
            "sheet": str(sheet),
            "object_name": str(actual_name or name),
            "object_id": f"{sheet}!chart:{actual_name or name}",
            "object_kind": "chart",
            "source_state": "live",
            "workbook_revision": self.workbook_revision,
            "read_status": "partial" if errors else "complete",
            "actual_chart_type": chart_type,
            "series_count": count,
            "series": series,
            "title": title,
            "legend": legend,
            "read_errors": errors,
            "result_ranges": {
                "series": [
                    {"index": item["index"], "x": item.get("x_ref"), "y": item.get("y_ref")}
                    for item in series
                ]
            },
            "range_partition_status": "complete" if not errors else "partial",
        }

    def _sheet_operation_result(self, sheet, position, copy_from=None):
        """Project the sheet identity created by ``add_sheet``.

        ``add_sheet`` keeps its historical list return value.  This additive
        result supplies the actual post-mutation identity/position and a
        bounded used range when Excel exposes it; inability to read an
        optional property is explicit and never invents a range.
        """

        errors = []
        names = self._optional_result_read(
            errors, "sheet_names", self.sheets
        )
        names = list(names or []) if isinstance(names, (list, tuple)) else []
        matches = [
            (index, value)
            for index, value in enumerate(names)
            if str(value).casefold() == str(sheet).casefold()
        ]
        actual_position = matches[0][0] if len(matches) == 1 else None
        worksheet = None
        if len(matches) == 1:
            worksheet = self._optional_result_read(
                errors,
                "sheet_object",
                lambda: self._worksheet(str(matches[0][1]), operation="add_sheet"),
            )
        used_range = self._optional_result_read(
            errors,
            "sheet_used_range",
            lambda: getattr(worksheet, "UsedRange") if worksheet is not None else None,
        ) if worksheet is not None else None
        result = {
            "operation": "add_sheet",
            "sheet": str(sheet),
            "object_name": str(sheet),
            "object_kind": "sheet",
            "source_state": "live",
            "workbook_revision": self.workbook_revision,
            "position": actual_position,
            "requested_position": position,
            "copy_from": copy_from,
            "result_ranges": {
                "used": [address] if (address := self._a1_address(used_range)) else []
            },
            "read_status": "partial" if errors or actual_position is None else "complete",
            "range_partition_status": "not_applicable",
            "read_errors": errors,
        }
        return result

    def _filter_operation_result(
        self,
        sheet,
        address,
        field,
        criteria,
        operator,
        criteria2,
        target,
    ):
        """Read the actual filter state without deleting hidden rows."""

        errors = []
        worksheet = self._optional_result_read(
            errors, "filter_worksheet", lambda: self._worksheet(sheet, operation="filter")
        )
        auto_filter_mode = self._optional_result_read(
            errors,
            "autofilter_mode",
            lambda: bool(worksheet.AutoFilterMode) if worksheet is not None else None,
        )
        filter_mode = self._optional_result_read(
            errors,
            "filter_mode",
            lambda: bool(worksheet.FilterMode) if worksheet is not None else None,
        )
        actual_range = self._optional_result_read(
            errors,
            "autofilter_range",
            lambda: getattr(worksheet.AutoFilter, "Range") if worksheet is not None else None,
        )
        visible_range = self._optional_result_read(
            errors,
            "visible_range",
            lambda: target.SpecialCells(12),
        )
        filters = self._optional_result_read(
            errors,
            "filters",
            lambda: getattr(worksheet.AutoFilter, "Filters") if worksheet is not None else None,
        )
        filter_state = {
            "field": field,
            "criteria": _public_native_value(criteria),
            "operator": operator,
            "criteria2": _public_native_value(criteria2),
            "actual_criteria1": None,
            "actual_criteria2": None,
            "actual_operator": None,
        }
        if filters is not None:
            selected = self._optional_result_read(
                errors,
                "filter_item",
                lambda: filters.Item(field),
            )
            if selected is not None:
                filter_state.update({
                    "actual_criteria1": _public_native_value(
                        self._optional_result_read(errors, "filter_criteria1", lambda: selected.Criteria1)
                    ),
                    "actual_criteria2": _public_native_value(
                        self._optional_result_read(errors, "filter_criteria2", lambda: selected.Criteria2)
                    ),
                    "actual_operator": _public_native_value(
                        self._optional_result_read(errors, "filter_operator", lambda: selected.Operator)
                    ),
                })
        return {
            "operation": "filter",
            "sheet": str(sheet),
            "object_name": "autofilter",
            "object_kind": "filter",
            "source_state": "live",
            "workbook_revision": self.workbook_revision,
            "result_ranges": {
                "requested": [str(address)],
                "actual": [actual] if (actual := self._a1_address(actual_range)) else [],
                "visible": [visible] if (visible := self._a1_address(visible_range)) else [],
            },
            "filter_state": filter_state,
            "autofilter_mode": auto_filter_mode,
            "filter_mode": filter_mode,
            "read_status": "partial" if errors else "complete",
            "range_partition_status": "partial" if errors else "complete",
            "read_errors": errors,
        }

    def _structure_operation_result(self, edit):
        """Report the requested structural edit and the resulting dimensions."""

        errors = []
        worksheet = self._optional_result_read(
            errors,
            "structure_worksheet",
            lambda: self._worksheet(edit["sheet"], operation="edit_axis"),
        )
        used_range = self._optional_result_read(
            errors,
            "structure_used_range",
            lambda: getattr(worksheet, "UsedRange") if worksheet is not None else None,
        )
        dimensions = self._optional_result_read(
            errors,
            "structure_dimensions",
            lambda: {
                "rows": int(worksheet.Rows.Count),
                "columns": int(worksheet.Columns.Count),
            } if worksheet is not None else None,
        )
        return {
            "operation": "edit_axis",
            "sheet": str(edit["sheet"]),
            "object_kind": "structure",
            "source_state": "live",
            "workbook_revision": self.workbook_revision,
            "axis": edit["axis"],
            "action": edit["action"],
            "index": edit["index"],
            "count": edit["count"],
            "dimensions": dimensions,
            "result_ranges": {
                "used": [address] if (address := self._a1_address(used_range)) else []
            },
            "read_status": "partial" if errors else "complete",
            "range_partition_status": "not_applicable",
            "read_errors": errors,
        }

    def _format_operation_result(self, sheet, address, target, requested, *, formatted_target=None):
        """Return the actual bounded format/rule state after a format edit.

        The operation event records what the caller requested.  This
        projection reads back only the affected range and the newly addressed
        conditional-format collection; it never scans the worksheet or
        treats a requested value as proof that Excel retained it.
        """

        errors = []

        def read(key, action):
            return self._optional_result_read(errors, key, action)

        # A conditional edit targets the new rule, not the underlying range.
        # Read that same object's properties; base style is not evidence that
        # Excel retained the requested conditional style.
        property_target = target if formatted_target is None else formatted_target
        properties = {}
        if requested.get("number_format") is not None:
            properties["number_format"] = read(
                "format_number_format", lambda: property_target.NumberFormat
            )
        if requested.get("fill") is not None:
            properties["fill"] = read(
                "format_fill", lambda: property_target.Interior.Color
            )
        if requested.get("font_color") is not None:
            properties["font_color"] = read(
                "format_font_color", lambda: property_target.Font.Color
            )
        if requested.get("bold") is not None:
            properties["bold"] = read("format_bold", lambda: property_target.Font.Bold)
        if requested.get("wrap") is not None:
            properties["wrap"] = read("format_wrap", lambda: property_target.WrapText)

        # Same RGB representation as format_info and format inputs. Preserve
        # the native storage alongside it; mixed/automatic values stay unknown.
        color_storage = {key: {'encoding': 'excel_ole_color', 'value': properties[key]}
            for key in ('fill', 'font_color') if key in properties}
        for key in color_storage:
            properties[key] = excel_color_to_rgb(properties[key])

        rules = []
        rule_count = None
        if requested.get("conditional_formula") is not None:
            rule_count = read(
                "format_rule_count", lambda: int(target.FormatConditions.Count)
            )
            if isinstance(rule_count, int) and rule_count > 0:
                index = rule_count
                rule = read(
                    "format_rule", lambda: target.FormatConditions.Item(index)
                )
                if rule is not None:
                    rules.append({
                        "index": index,
                        "type": read("format_rule_type", lambda: int(rule.Type)),
                        "applies_to": read(
                            "format_rule_range",
                            lambda: str(rule.AppliesTo.Address).replace("$", ""),
                        ),
                        "formula1": read(
                            "format_rule_formula1", lambda: rule.Formula1
                        ),
                        "priority": read(
                            "format_rule_priority", lambda: int(rule.Priority)
                        ),
                        "stop_if_true": read(
                            "format_rule_stop_if_true", lambda: bool(rule.StopIfTrue)
                        ),
                    })
        result = {
            "operation": "format",
            "sheet": str(sheet),
            "object_kind": "format",
            "source_state": "live",
            "workbook_revision": self.workbook_revision,
            "result_ranges": {"target": [str(address)]},
            "changed_properties": sorted(
                key for key, value in requested.items()
                if value is not None
            ),
            "properties": properties,
            "conditional_rule_count": rule_count,
            "conditional_rules": rules,
            "read_status": "partial" if errors else "complete",
            "range_partition_status": "not_applicable",
            "read_errors": errors,
        }
        if color_storage:
            result['color_storage'] = color_storage
        if requested.get('conditional_formula') is not None:
            result['properties_scope'] = 'conditional_rule'
        return result

    def sheets(self):
        count = self._safe_read_call(
            'operation_sheet_count', lambda: self._workbook.Worksheets.Count
        )
        return [
            str(
                self._safe_read_call(
                    'operation_sheet_name',
                    lambda i=i: self._workbook.Worksheets.Item(i).Name,
                )
            )
            for i in range(1, int(count) + 1)
        ]

    def add_sheet(self, name, position, copy_from=None):
        names = self.sheets()
        if (not isinstance(name, str) or not name.strip() or not 1 <= len(name) <= 31
                or any(c in name for c in ':\\/?*[]')
                or name.casefold() in {n.casefold() for n in names}
                or type(position) is not int or not 0 <= position <= len(names)):
            raise WorkbookProtocolError(
                'invalid_sheet',
                'New sheet requires a unique valid name and zero-based position',
                operation='add_sheet',
                details={'expected_position': 'zero_based', 'existing_sheets': names[:32]},
            )
        if copy_from is not None and (
            not isinstance(copy_from, str)
            or not copy_from.strip()
            or copy_from.casefold() not in {n.casefold() for n in names}
        ):
            raise WorkbookProtocolError(
                'unknown_sheet',
                'copy_from must name an existing worksheet',
                operation='add_sheet',
                details={'existing_sheets': names[:32]},
            )
        placement = ({'Before': self._safe_read_call(
                        'operation_add_sheet_placement',
                        lambda: self._workbook.Worksheets.Item(position + 1),
                    )} if position < len(names)
                     else {'After': self._safe_read_call(
                        'operation_add_sheet_placement',
                        lambda: self._workbook.Worksheets.Item(len(names)),
                    )})
        self._begin_mutation()
        if copy_from is None:
            sheet = self._workbook.Worksheets.Add(**placement)
        else:
            self._workbook.Worksheets.Item(copy_from).Copy(**placement)
            sheet = self._workbook.Worksheets.Item(position + 1)
        sheet.Name = name
        self._record_mutation({'operation': 'add_sheet', 'sheet': name, 'position': position, 'copy_from': copy_from})
        self._replace_last_operation_result(
            self._sheet_operation_result(name, position, copy_from)
        )
        return self.sheets()

    def copy_range(self, sheet, address, to_sheet, to_address, mode='all'):
        mode = normalize_enum(mode, 'mode', {'all', 'values', 'formulas', 'formats'})
        source, rows, columns = self._range(sheet, address)
        to_address = destination_range(to_address, rows, columns, repeat=True)
        target, nr, nc = self._range(to_sheet, to_address)
        saved_formats = (_capture_number_formats(target, nr, nc, self._safe_read_call)
                         if mode in {'values', 'formulas'} else [])
        if mode == 'values':
            self._ensure_range_values_current(source, 'operation_copy_has_formula')
        values = (normalize_matrix(self._safe_read_call('operation_copy_read_values', lambda: source.Value2), rows, columns)
                  if mode == 'values' else None)
        self._begin_mutation()
        if mode == 'all': source.Copy(Destination=target)
        elif mode == 'values':
            self._write_matrix(target, [[values[r % rows][c % columns]
                                        for c in range(nc)] for r in range(nr)])
        else:
            source.Copy()
            target.PasteSpecial(Paste=-4123 if mode == 'formulas' else -4122)
            self._workbook.Application.CutCopyMode = False
        _restore_number_formats(saved_formats)
        self._record_mutation({'operation': 'copy_range', 'source_sheet': sheet, 'source_range': address,
                               'sheet': to_sheet, 'range': to_address, 'mode': mode})
        self.last_operation_result.update({
            'source_sheet': sheet,
            'source_range': address,
            'copy_mode': mode,
            'result_ranges': {
                'source': [str(address)],
                'target': [str(to_address)],
            },
        })
        self.operation_results[-1] = self.last_operation_result

    def filter(self, sheet, address, field, criteria=None, *, operator=None, criteria2=None):
        """Filter an existing header-bearing list, without copying or deleting rows.

        Field is Excel's one-based column offset within address. None clears
        only that field; other column filters remain in place.
        """
        operator = prepare_filter_parameters(address, field, criteria, operator=operator, criteria2=criteria2)
        target, rows, columns = self._range(sheet, address)
        args = {'Field': field}
        if criteria is not None: args['Criteria1'] = criteria
        if operator is not None: args['Operator'] = FILTER_OPERATORS[operator]
        if criteria2 is not None: args['Criteria2'] = criteria2
        if criteria is not None:
            self._ensure_range_values_current(target, 'operation_filter_has_formula')
        self._begin_mutation()
        target.AutoFilter(**args)
        self._record_mutation({'operation': 'filter', 'sheet': sheet, 'range': address,
                               'field': field, 'criteria': criteria, 'operator': operator,
                               'criteria2': criteria2})
        self._replace_last_operation_result(
            self._filter_operation_result(
                sheet, address, field, criteria, operator, criteria2, target
            )
        )

    def pivot(self, sheet, name, *, source_sheet=None, source_range=None, destination=None,
              rows=None, columns=None, filters=None, values=None, refresh=False):
        sheet = require_string(sheet, 'sheet')
        target_sheet = self._worksheet(sheet, operation='pivot')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
            raise WorkbookProtocolError(
                'invalid_pivot_name',
                'Pivot name must be a non-empty string of at most 255 characters',
                operation='pivot',
            )
        name = name.strip()
        refresh = require_strict_bool(refresh, 'refresh', default=False)
        if refresh:
            # Resolve the existing object before marking a mutation.  A typo
            # in a refresh request is a pure validation failure and must leave
            # the current workbook usable for the next request.
            # Enumerate the actual collection instead of guessing whether a
            # localized COM Item(name) exception means "not found". Collection
            # read failures retain their existing infrastructure/unknown proof.
            count = int(self._safe_read_call('operation_pivot_count', lambda: target_sheet.PivotTables().Count))
            pivot_table = None
            for index in range(1, count + 1):
                item = self._safe_read_call('operation_pivot_item', lambda index=index: target_sheet.PivotTables(index))
                actual_name = str(self._safe_read_call('operation_pivot_name', lambda item=item: item.Name))
                if actual_name.casefold() == name.casefold():
                    pivot_table = item
                    break
            if pivot_table is None:
                raise WorkbookProtocolError(
                    'unknown_pivot',
                    f'Pivot table {name!r} was not found on worksheet {sheet!r}',
                    operation='pivot',
                    phase='validation',
                    details={'sheet': sheet, 'name': name},
                )
            if self._before_read is not None:
                self._before_read(self.workbook_revision)
            self._begin_mutation()
            pivot_table.RefreshTable()
            table = pivot_table
        else:
            # Creating a cache can leave workbook state behind even when
            # CreatePivotTable subsequently rejects its name.  Object-name
            # lookup is an Excel fact, so perform it before the first COM
            # mutation.  Do not infer extra field/caption restrictions here:
            # combinations not proved invalid are still delegated to Excel.
            pivot_count = self._safe_read_call(
                'operation_pivot_count', lambda: target_sheet.PivotTables().Count
            )
            existing_pivot_names = {
                str(
                    self._safe_read_call(
                        'operation_pivot_name',
                        lambda index=index: target_sheet.PivotTables(index).Name,
                    )
                ).casefold()
                for index in range(1, int(pivot_count) + 1)
            }
            if name.casefold() in existing_pivot_names:
                raise WorkbookProtocolError(
                    'duplicate_pivot_name',
                    f'Pivot table {name!r} already exists on worksheet {sheet!r}',
                    operation='pivot',
                    phase='validation',
                    details={'sheet': sheet, 'name': name},
                )
            source_sheet = require_string(source_sheet, 'source_sheet')
            source_range = require_string(source_range, 'source_range')
            destination = require_string(destination, 'destination')
            aggregates = PIVOT_AGGREGATES
            displays = PIVOT_DISPLAY_MODES
            source, _, _ = self._range(source_sheet, source_range)
            anchor, nr, nc = self._range(sheet, destination)
            if (nr, nc) != (1, 1): raise WorkbookProtocolError('invalid_operation', 'Pivot destination must be one anchor cell')
            source_left, source_top, source_right, source_bottom = range_boundaries(source_range)
            source_columns = source_right - source_left + 1
            # Headers may themselves be formulas. The cache captures values,
            # not formula text, so consistency precedes reading either headers
            # or the source rows. No cache/mutation has happened at this point.
            self._ensure_range_values_current(source, 'operation_pivot_source_has_formula')
            header_value = self._safe_read_call('operation_pivot_headers', lambda: source.Rows(1).Value2)
            headers = normalize_matrix(header_value, 1, source_columns)[0]
            if any(not isinstance(h, str) or not h for h in headers) or len(set(headers)) != len(headers):
                raise WorkbookProtocolError('invalid_operation', 'Pivot source needs unique, nonempty string headers')
            groups = [
                [] if group is None or group == [] else normalize_string_list(group, label)
                for group, label in ((rows, 'rows'), (columns, 'columns'), (filters, 'filters'))
            ]
            if not values:
                raise WorkbookProtocolError('invalid_operation', 'Provide field lists and at least one value field')
            for field in sum(groups, []):
                if field not in headers: raise WorkbookProtocolError('invalid_operation', f'Unknown pivot field: {field}')
            grouped_fields = [field for group in groups for field in group]
            if len({field.casefold() for field in grouped_fields}) != len(grouped_fields):
                raise WorkbookProtocolError(
                    'pivot_field_role_conflict',
                    'A pivot field cannot be assigned to more than one row, column, or filter role',
                    operation='pivot',
                    details={'fields': grouped_fields},
                )
            if isinstance(values, dict):
                values = [values]
            if not isinstance(values, (list, tuple)) or not values:
                raise WorkbookProtocolError('invalid_operation', 'values must be a nonempty array of value specifications')
            normalized_values = []
            seen_captions = set()
            for spec in values:
                if not isinstance(spec, dict):
                    raise WorkbookProtocolError('invalid_operation', 'Each pivot value specification must be an object')
                unknown = set(spec) - {'field', 'aggregate', 'show_as', 'caption'}
                if unknown:
                    raise WorkbookProtocolError(
                        'unknown_pivot_value_field',
                        f'Pivot value specification has unknown field(s): {sorted(unknown)}',
                        operation='pivot',
                        details={'allowed': ['field', 'aggregate', 'show_as', 'caption']},
                    )
                field = spec.get('field')
                if not isinstance(field, str) or not field:
                    raise WorkbookProtocolError(
                        'invalid_pivot_value_field',
                        'Pivot value field must be a non-empty header name',
                        operation='pivot',
                    )
                aggregate = normalize_enum(
                    spec.get('aggregate'), 'values.aggregate', aggregates,
                    aliases={'avg': 'average'},
                )
                show_as = normalize_enum(
                    spec.get('show_as', 'normal'), 'values.show_as', displays,
                    aliases={'percentrow': 'percent_row', 'percentcolumn': 'percent_column',
                             'percenttotal': 'percent_total'},
                )
                if field not in headers:
                    raise WorkbookProtocolError('invalid_operation', 'Invalid pivot value field')
                caption = spec.get('caption')
                if caption is not None and (not isinstance(caption, str) or not caption.strip()):
                    raise WorkbookProtocolError('invalid_operation', 'Pivot caption must be a non-empty string when supplied')
                caption = caption.strip() if isinstance(caption, str) else f'{aggregate} of {field}'
                if caption.casefold() in seen_captions:
                    raise WorkbookProtocolError('invalid_operation', 'Pivot value captions must be unique')
                seen_captions.add(caption.casefold())
                normalized_values.append({
                    'field': field,
                    'aggregate': aggregate,
                    'show_as': show_as,
                    'caption': caption,
                })
            for spec in normalized_values:
                if spec['field'] not in headers:
                    raise WorkbookProtocolError('invalid_operation', 'Invalid pivot value specification')
            source_address = "'" + source_sheet.replace("'", "''") + "'!" + source_range
            self._begin_mutation()
            cache = self._workbook.PivotCaches().Create(SourceType=1, SourceData=source_address)
            table = cache.CreatePivotTable(TableDestination=anchor, TableName=name)
            for spec in normalized_values:
                item = table.AddDataField(table.PivotFields(spec['field']),
                    spec.get('caption') or f"{spec['aggregate']} of {spec['field']}", aggregates[spec['aggregate']])
                item.Calculation = displays[spec.get('show_as', 'normal')]
            # AddDataField can move the original field out of Row/Column/Page.
            # Install value fields first, then re-establish the requested axes.
            for orientation, fields in zip((1, 2, 3), groups):
                for position, field in enumerate(fields, 1):
                    item = table.PivotFields(field)
                    item.Orientation = orientation
                    item.Position = position
            table.RefreshTable()
            self._verify_pivot_fields(table, groups, normalized_values, aggregates, displays)
        self._record_mutation({
            'operation': 'pivot',
            'sheet': sheet,
            'name': name,
            'refresh': refresh,
            'source_sheet': source_sheet,
            'source_range': source_range,
            'destination': destination,
        })
        self._replace_last_operation_result(
            self._pivot_operation_result(sheet, name, table)
        )
        return self._compat_object_directory_after_mutation(sheet, "pivot", name)

    @staticmethod
    def _verify_pivot_fields(table, groups, values, aggregates, displays):
        """Check explicit API assignments, never infer the user's business goal."""
        differences = []
        for orientation, fields in zip((1, 2, 3), groups):
            for position, field in enumerate(fields, 1):
                item = table.PivotFields(field)
                if int(item.Orientation) != orientation or int(item.Position) != position:
                    differences.append({'field': field, 'expected_orientation': orientation,
                                        'expected_position': position,
                                        'actual_orientation': int(item.Orientation),
                                        'actual_position': int(item.Position)})
        data = table.DataFields
        if int(data.Count) != len(values):
            differences.append({'expected_data_fields': len(values), 'actual_data_fields': int(data.Count)})
        else:
            for index, spec in enumerate(values, 1):
                item = data.Item(index)
                if (str(item.SourceName) != spec['field'] or str(item.Caption) != spec['caption']
                        or int(item.Function) != aggregates[spec['aggregate']]
                        or int(item.Calculation) != displays[spec['show_as']]):
                    differences.append({'data_field': index, 'expected': spec,
                                        'actual_source': str(item.SourceName),
                                        'actual_caption': str(item.Caption),
                                        'actual_function': int(item.Function),
                                        'actual_calculation': int(item.Calculation)})
        if differences:
            raise WorkbookProtocolError('pivot_assignment_mismatch',
                'Excel did not retain the explicitly requested Pivot fields',
                operation='pivot', phase='verification', side_effects='partial',
                origin='harness', model_actionable=False, details={'differences': differences})

    def chart(self, sheet, name, kind, series, *, title=None, x_title=None, y_title=None,
              markers=None, smooth=None, left=20, top=20, width=480, height=300,
              legend=None, legend_position=None, x_axis=None, y_axis=None,
              subtype=None, data_labels=None, trendlines=None, series_options=None,
              secondary_y_title=None, secondary_y_axis=None):
        sheet = require_string(sheet, 'sheet')
        kind = normalize_enum(kind, 'kind', CHART_TYPES)
        if not isinstance(name, str) or not name.strip():
            raise WorkbookProtocolError('invalid_operation', 'Chart name must be a non-empty string')
        name = name.strip()
        target_sheet = self._worksheet(sheet, operation='chart')
        chart_count = self._safe_read_call(
            'operation_chart_count', lambda: target_sheet.ChartObjects().Count
        )
        existing_chart_names = {
            str(
                self._safe_read_call(
                    'operation_chart_name',
                    lambda index=index: target_sheet.ChartObjects(index).Name,
                )
            ).casefold()
            for index in range(1, int(chart_count) + 1)
        }
        if name.casefold() in existing_chart_names:
            raise WorkbookProtocolError(
                'duplicate_chart_name',
                f'Chart {name!r} already exists on worksheet {sheet!r}',
                operation='chart',
                phase='validation',
                details={'sheet': sheet, 'name': name},
            )
        options = self._chart_options(dict(title=title, x_title=x_title, y_title=y_title,
            markers=markers, smooth=smooth, left=left, top=top, width=width, height=height,
            legend=legend, legend_position=legend_position, x_axis=x_axis, y_axis=y_axis,
            subtype=subtype, data_labels=data_labels, trendlines=trendlines,
            series_options=series_options, secondary_y_title=secondary_y_title,
            secondary_y_axis=secondary_y_axis), kind)
        sources = self._chart_sources(series)
        self._validate_series_options(options, len(sources), kind=kind)
        if any(k in options for k in ('secondary_y_title', 'secondary_y_axis')) and not any(
                s.get('axis_group') == 'secondary' for s in options.get('series_options', [])):
            raise WorkbookProtocolError('unsupported_axis', 'Declare a secondary series before configuring its axis')
        if 'data_labels' in options or 'trendlines' in options:
            self._validate_chart_series_options(options, len(sources), [int(x.Count) for _, x, _ in sources])
        # Create away from PivotTable selections: Excel otherwise may create
        # a PivotChart. Staging remains inside this private transaction.
        staging_sheet = None
        self._begin_mutation()
        try:
            staging_sheet = self._workbook.Worksheets.Add()
            container = staging_sheet.ChartObjects().Add(left, top, width, height)
            container.Name = name
            chart = container.Chart
            self._replace_chart_series(chart, sources)
            chart.ChartType = (CHART_SUBTYPES[kind][options['subtype']] if 'subtype' in options else
                (73 if options.get('markers') == 'none' else 72)
                if kind == 'scatter' and smooth is True else CHART_TYPES[kind])
            series_expectations = self._apply_series_options(chart, options.get('series_options', []))
            self._apply_chart_options(chart, container, {
                key: value for key, value in options.items()
                if key not in {'left', 'top', 'width', 'height'}
            })
            chart = chart.Location(Where=2, Name=sheet)
            container = chart.Parent
            container.Name = name
            container.Left, container.Top = left, top
            container.Width, container.Height = width, height
            self._verify_series_options(chart, series_expectations)
        finally:
            if staging_sheet is not None:
                # Keep the primary COM failure, but never publish a partially
                # mutated transaction (the service's poison policy owns that).
                import sys
                failed = sys.exc_info()[0] is not None
                try:
                    staging_sheet.Delete()
                except Exception:
                    if not failed:
                        raise
        self._record_mutation({'operation': 'chart', 'sheet': sheet, 'name': name, 'kind': kind,
                               'excel_chart_type': int(chart.ChartType)})
        operation_result = self._chart_operation_result(sheet, name, chart, container)
        if series_expectations:
            operation_result['verified_series_options'] = series_expectations
        self._replace_last_operation_result(operation_result)
        return self._compat_object_directory_after_mutation(sheet, "chart", name)

    def _chart_sources(self, series):
        if isinstance(series, dict):
            series = [series]
        if not isinstance(series, (list, tuple)) or not series:
            raise WorkbookProtocolError('invalid_operation', 'Unsupported chart type or empty series')
        sources = []
        for index, item in enumerate(series):
            if not isinstance(item, dict) or not isinstance(item.get('sheet'), str) \
                    or not isinstance(item.get('x'), str) or not isinstance(item.get('y'), str):
                raise WorkbookProtocolError('invalid_operation', f'series[{index}] requires sheet, x and y strings')
            unknown = set(item) - {'sheet', 'x', 'y', 'name'}
            if unknown:
                raise WorkbookProtocolError('invalid_operation', f'series[{index}] has unknown field(s): {sorted(unknown)}')
            if item.get('name') is not None and (
                not isinstance(item.get('name'), str) or not item.get('name').strip()
            ):
                raise WorkbookProtocolError('invalid_operation', f'series[{index}].name must be a non-empty string')
            x, xr, xc = self._range(item['sheet'], item['x'])
            y, yr, yc = self._range(item['sheet'], item['y'])
            if min(xr, xc) != 1 or min(yr, yc) != 1 or xr*xc != yr*yc:
                raise WorkbookProtocolError('invalid_operation', 'Series X/Y must be equally sized vectors')
            sources.append((item, x, y))
        return sources

    @staticmethod
    def _chart_options(parameters, kind=None):
        unknown = set(parameters) - CHART_OPTIONS
        if unknown:
            raise WorkbookProtocolError('unknown_parameter', f'Unknown chart options: {sorted(unknown)}')
        options = {key: value for key, value in parameters.items() if value is not None}
        for key in ('title', 'x_title', 'y_title', 'secondary_y_title'):
            if key in options and not isinstance(options[key], str):
                raise WorkbookProtocolError('invalid_type', f'{key} must be a string; empty string removes the title')
        for key in ('legend', 'smooth'):
            if key in options:
                require_strict_bool(options[key], key)
        for key in ('left', 'top', 'width', 'height'):
            if key in options:
                value = options[key]
                if type(value) not in (int, float) or not math.isfinite(value) or (key in {'width', 'height'} and value <= 0):
                    raise WorkbookProtocolError('invalid_dimension', f'{key} must be finite; sizes must be positive')
        for key, values in (('markers', MARKER_STYLES), ('legend_position', LEGEND_POSITIONS)):
            if key in options:
                options[key] = normalize_enum(options[key], key, values)
        if options.get('legend') is False and 'legend_position' in options:
            raise WorkbookProtocolError('conflicting_options', 'legend=False cannot have legend_position')
        for key in ('x_axis', 'y_axis', 'secondary_y_axis'):
            if key not in options:
                continue
            axis = options[key]
            if not isinstance(axis, dict) or set(axis) - {'minimum', 'maximum', 'number_format', 'reverse_order'}:
                raise WorkbookProtocolError('invalid_axis_options', f'{key} supports minimum/maximum (number or auto), number_format and reverse_order')
            for bound in ('minimum', 'maximum'):
                if bound in axis and axis[bound] != 'auto' and (
                    type(axis[bound]) not in (int, float) or not math.isfinite(axis[bound])):
                    raise WorkbookProtocolError('invalid_axis_bound', f'{key}.{bound} must be finite or auto')
            if all(type(axis.get(b)) in (int, float) for b in ('minimum', 'maximum')) and axis['minimum'] >= axis['maximum']:
                raise WorkbookProtocolError('invalid_axis_bounds', 'Axis minimum must be less than maximum')
            if 'number_format' in axis and not isinstance(axis['number_format'], str):
                raise WorkbookProtocolError('invalid_type', 'Axis number_format must be a string')
            if 'reverse_order' in axis:
                require_strict_bool(axis['reverse_order'], 'reverse_order')
        if kind == 'pie' and any(key in options for key in ('x_title', 'y_title', 'x_axis', 'y_axis', 'secondary_y_title', 'secondary_y_axis')):
            raise WorkbookProtocolError('unsupported_axis', 'Pie charts have no axes')
        if kind not in (None, 'scatter') and any(
            bound in options.get('x_axis', {}) for bound in ('minimum', 'maximum')):
            raise WorkbookProtocolError('unsupported_axis', 'Numeric x-axis bounds require a scatter chart')
        if 'subtype' in options:
            options['subtype'] = normalize_enum(options['subtype'], 'subtype', CHART_SUBTYPES.get(kind, {}))
            subtype = options['subtype']
            if kind == 'scatter':
                if 'smooth' in options and options['smooth'] != subtype.startswith('smooth'):
                    raise WorkbookProtocolError('conflicting_options', 'Scatter subtype and smooth disagree')
                if 'markers' in options and ((subtype.endswith('no_markers') and options['markers'] != 'none')
                        or (subtype in {'lines', 'smooth', 'markers'} and options['markers'] == 'none')):
                    raise WorkbookProtocolError('conflicting_options', 'Scatter subtype and markers disagree')
        if 'series_options' in options:
            specs = options['series_options']
            if not isinstance(specs, list) or not specs:
                raise WorkbookProtocolError('invalid_series', 'series_options needs a nonempty list')
            specs = [dict(s) if isinstance(s, dict) else s for s in specs]
            seen = set()
            for spec in specs:
                if not isinstance(spec, dict) or set(spec) - {'series', 'kind', 'axis_group'} or not set(spec) & {'kind', 'axis_group'}:
                    raise WorkbookProtocolError('invalid_series', 'series_options items need series and kind and/or axis_group')
                index = require_integer(spec.get('series'), 'series_options.series', minimum=1)
                if index in seen:
                    raise WorkbookProtocolError('invalid_series', 'Duplicate series_options index')
                seen.add(index)
                if 'kind' in spec:
                    spec['kind'] = normalize_enum(spec['kind'], 'series_options.kind', {'column', 'line', 'area'})
                if 'axis_group' in spec:
                    spec['axis_group'] = normalize_enum(spec['axis_group'], 'axis_group', {'primary', 'secondary'})
            options['series_options'] = specs
        if 'data_labels' in options:
            labels = options['data_labels']
            if type(labels) is bool:
                labels = {'enabled': labels}
            if not isinstance(labels, dict) or set(labels) - (set(DATA_LABEL_PROPERTIES) | {'enabled', 'series'}):
                raise WorkbookProtocolError('invalid_data_labels', 'data_labels is bool or a label property dict')
            labels = dict(labels)
            for key in ['enabled', *(k for k in DATA_LABEL_PROPERTIES if k.startswith('show_'))]:
                if key in labels:
                    require_strict_bool(labels[key], 'data_labels.' + key)
            if labels.get('enabled') is False and set(labels) - {'enabled', 'series'}:
                raise WorkbookProtocolError('conflicting_options', 'Disabled data labels cannot specify appearance')
            for key in ('number_format', 'separator'):
                if key in labels:
                    require_string(labels[key], 'data_labels.' + key, allow_empty=True)
            if 'position' in labels:
                labels['position'] = normalize_enum(labels['position'], 'data_labels.position', DATA_LABEL_POSITIONS)
            if labels.get('show_percentage') and kind != 'pie':
                raise WorkbookProtocolError('unsupported_label', 'Percentage labels require a pie chart')
            options['data_labels'] = labels
        if 'trendlines' in options:
            lines = options['trendlines']
            if not isinstance(lines, list):
                raise WorkbookProtocolError('invalid_trendlines', 'trendlines must be a list; [] explicitly clears all')
            if lines and (kind not in {'column', 'bar', 'line', 'scatter', 'area'}
                          or options.get('subtype') in {'stacked', 'percent_stacked'}):
                raise WorkbookProtocolError('unsupported_trendline', 'Trendlines need a supported non-stacked chart')
            normalized = []
            for spec in lines:
                if not isinstance(spec, dict) or set(spec) - (set(TRENDLINE_PROPERTIES) | {'series', 'type'}):
                    raise WorkbookProtocolError('invalid_trendline', 'Unknown trendline fields')
                spec = dict(spec)
                spec['type'] = normalize_enum(spec.get('type'), 'trendlines.type', TRENDLINE_TYPES)
                require_integer(spec.get('series'), 'trendlines.series', minimum=1)
                for key in ('display_equation', 'display_r_squared'):
                    if key in spec:
                        require_strict_bool(spec[key], key)
                if 'name' in spec:
                    require_string(spec['name'], 'trendlines.name')
                for key in ('forward', 'backward', 'intercept'):
                    if key in spec and (type(spec[key]) not in (int, float) or not math.isfinite(spec[key])
                                        or (key != 'intercept' and spec[key] < 0)):
                        raise WorkbookProtocolError('invalid_trendline', f'{key} must be finite; forecast lengths cannot be negative')
                for key, type_, maximum in [('order', 'polynomial', 6), ('period', 'moving_average', 100000)]:
                    if spec['type'] == type_:
                        require_integer(spec.get(key), key, minimum=2, maximum=maximum)
                    elif key in spec:
                        raise WorkbookProtocolError('invalid_trendline', f'{key} requires {type_}')
                if spec['type'] == 'moving_average' and any(spec.get(k) for k in ('display_equation', 'display_r_squared')):
                    raise WorkbookProtocolError('unsupported_trendline', 'Moving averages have no regression equation or R squared')
                if 'intercept' in spec and spec['type'] not in {'linear', 'polynomial', 'exponential'}:
                    raise WorkbookProtocolError('unsupported_trendline', 'This trendline type has no fixed intercept')
                normalized.append(spec)
            options['trendlines'] = normalized
        return options

    @staticmethod
    def _validate_chart_series_options(options, count, point_counts):
        labels = options.get('data_labels', {})
        if 'series' in labels:
            if not isinstance(labels['series'], list) or not labels['series']:
                raise WorkbookProtocolError('invalid_series', 'data_labels.series needs a nonempty list of one-based indices')
            for index in labels['series']:
                require_integer(index, 'data_labels.series', minimum=1, maximum=count)
            if len(set(labels['series'])) != len(labels['series']):
                raise WorkbookProtocolError('invalid_series', 'Duplicate label series indices')
        for spec in options.get('trendlines', []):
            index = require_integer(spec['series'], 'trendlines.series', minimum=1, maximum=count)
            if spec['type'] == 'moving_average' and spec['period'] >= point_counts[index - 1]:
                raise WorkbookProtocolError('invalid_trendline_period', 'Moving average period must be less than the series point count')

    @staticmethod
    def _validate_series_options(options, count, *, kind=None, chart=None):
        specs = options.get('series_options', [])
        if specs and kind is not None and kind not in {'column', 'line', 'area'}:
            raise WorkbookProtocolError('unsupported_combination', 'Series type/axis overrides support 2-D column, line and area charts')
        allowed = {v for k in ('column', 'line', 'area') for v in CHART_SUBTYPES[k].values()} | {65, 66, 67}
        for spec in specs:
            index = require_integer(spec['series'], 'series_options.series', minimum=1, maximum=count)
            if chart is not None and kind is None and int(chart.SeriesCollection(index).ChartType) not in allowed:
                raise WorkbookProtocolError('unsupported_combination', 'Addressed series must already be a 2-D column, line or area series')

    @staticmethod
    def _apply_series_options(chart, specs):
        if not specs:
            return []
        # Excel may reset axis groups on type changes. Apply all types first.
        groups = {i: int(chart.SeriesCollection(i).AxisGroup)
                  for i in range(1, int(chart.SeriesCollection().Count) + 1)}
        for spec in specs:
            if 'kind' in spec:
                chart.SeriesCollection(spec['series']).ChartType = CHART_TYPES[spec['kind']]
        by_index = {spec['series']: spec for spec in specs}
        expectations = []
        for index, original in groups.items():
            spec = dict(by_index.get(index, {'series': index}))
            group = spec.get('axis_group', 'secondary' if original == 2 else 'primary')
            chart.SeriesCollection(index).AxisGroup = 2 if group == 'secondary' else 1
            spec['axis_group'] = group
            expectations.append(spec)
        return expectations

    @staticmethod
    def _verify_series_options(chart, specs):
        differences = []
        for spec in specs:
            line = chart.SeriesCollection(spec['series'])
            for key, actual, expected in (
                    ('kind', lambda: int(line.ChartType), CHART_TYPES.get(spec.get('kind'))),
                    ('axis_group', lambda: int(line.AxisGroup), 2 if spec.get('axis_group') == 'secondary' else 1)):
                if key in spec and actual() != expected:
                    differences.append({'series': spec['series'], 'property': key,
                                        'expected': expected, 'actual': actual()})
        if differences:
            raise WorkbookProtocolError('chart_assignment_mismatch', 'Excel did not retain requested series properties',
                operation='chart', phase='verification', side_effects='partial', origin='harness',
                model_actionable=False, details={'differences': differences})

    @staticmethod
    def _replace_chart_series(chart, sources):
        while chart.SeriesCollection().Count:
            chart.SeriesCollection(1).Delete()
        for item, x, y in sources:
            line = chart.SeriesCollection().NewSeries()
            line.XValues, line.Values = x, y
            if item.get('name') is not None:
                line.Name = item['name']

    @staticmethod
    def _apply_chart_options(chart, container, options):
        for key in ('left', 'top', 'width', 'height'):
            if key in options:
                setattr(container, key.capitalize(), options[key])
        if 'legend' in options:
            chart.HasLegend = options['legend']
        if 'legend_position' in options:
            chart.HasLegend = True
            chart.Legend.Position = LEGEND_POSITIONS[options['legend_position']]
        if 'title' in options:
            chart.HasTitle = bool(options['title'])
            if options['title']:
                chart.ChartTitle.Text = options['title']
        for number, prefix in ((1, 'x'), (2, 'y')):
            if prefix + '_title' in options:
                axis = chart.Axes(number)
                label = options[prefix + '_title']
                axis.HasTitle = bool(label)
                if label:
                    axis.AxisTitle.Text = label
            if prefix + '_axis' in options:
                axis = chart.Axes(number)
                for key, value in options[prefix + '_axis'].items():
                    if key in ('minimum', 'maximum'):
                        attribute = key.capitalize() + 'Scale'
                        if value == 'auto':
                            setattr(axis, attribute + 'IsAuto', True)
                        else:
                            setattr(axis, attribute, value)
                    elif key == 'number_format':
                        axis.TickLabels.NumberFormat = value
                    else:
                        axis.ReversePlotOrder = value
        if 'secondary_y_title' in options:
            axis = chart.Axes(2, 2)
            label = options['secondary_y_title']
            axis.HasTitle = bool(label)
            if label:
                axis.AxisTitle.Text = label
        if 'secondary_y_axis' in options:
            axis = chart.Axes(2, 2)
            for key, value in options['secondary_y_axis'].items():
                if key in ('minimum', 'maximum'):
                    attribute = key.capitalize() + 'Scale'
                    if value == 'auto':
                        setattr(axis, attribute + 'IsAuto', True)
                    else:
                        setattr(axis, attribute, value)
                elif key == 'number_format':
                    axis.TickLabels.NumberFormat = value
                else:
                    axis.ReversePlotOrder = value
        if 'markers' in options or 'smooth' in options:
            for i in range(1, int(chart.SeriesCollection().Count) + 1):
                line = chart.SeriesCollection(i)
                if 'markers' in options:
                    line.MarkerStyle = MARKER_STYLES[options['markers']]
                if 'smooth' in options:
                    line.Smooth = options['smooth']
        if 'data_labels' in options:
            labels = options['data_labels']
            for index in labels.get('series', range(1, int(chart.SeriesCollection().Count) + 1)):
                series = chart.SeriesCollection(index)
                series.HasDataLabels = labels.get('enabled', True)
                if series.HasDataLabels:
                    obj = series.DataLabels()
                    for key, attribute in DATA_LABEL_PROPERTIES.items():
                        if key in labels:
                            setattr(obj, attribute, DATA_LABEL_POSITIONS[labels[key]] if key == 'position' else labels[key])
        if 'trendlines' in options:
            # Replace only the addressed series' trendline sets; [] clears all.
            # Omission never touches any existing trendline.
            specs = options['trendlines']
            indices = sorted({spec['series'] for spec in specs}) if specs else range(1, int(chart.SeriesCollection().Count) + 1)
            for index in indices:
                series = chart.SeriesCollection(index)
                while series.Trendlines().Count:
                    series.Trendlines(1).Delete()
                for spec in (s for s in specs if s['series'] == index):
                    parameters = {attribute: spec[key] for key, attribute in TRENDLINE_PROPERTIES.items() if key in spec}
                    series.Trendlines().Add(Type=TRENDLINE_TYPES[spec['type']], **parameters)

    def _chart_object(self, sheet, name):
        name = require_string(name, 'name')
        worksheet = self._worksheet(sheet, operation='chart')
        collection = self._safe_read_call('chart_objects', lambda: worksheet.ChartObjects())
        count = int(self._safe_read_call('chart_count', lambda: collection.Count))
        for i in range(1, count + 1):
            obj = self._safe_read_call('chart_object', lambda i=i: collection.Item(i))
            actual = self._safe_read_call('chart_name', lambda: obj.Name)
            if actual.casefold() == name.casefold():
                return obj
        raise WorkbookProtocolError('unknown_chart', f'Chart {name!r} not found on {sheet!r}')

    def update_chart(self, sheet, name, *, kind=None, series=None, **parameters):
        """Edit an existing embedded chart. Omitted fields are never reset."""
        container = self._chart_object(sheet, name)
        chart = self._safe_read_call('chart', lambda: container.Chart)
        if kind is not None:
            kind = normalize_enum(kind, 'kind', CHART_TYPES)
        current_type = int(self._safe_read_call('chart_type', lambda: chart.ChartType))
        effective_kind = kind or ('line' if current_type in {65, 66, 67} else
            next((k for k, values in CHART_SUBTYPES.items() if current_type in values.values()), None))
        inherited_subtype = next((s for s, value in CHART_SUBTYPES.get(effective_kind, {}).items() if value == current_type), None)
        if current_type in {66, 67}:
            inherited_subtype = 'stacked' if current_type == 66 else 'percent_stacked'
        if kind is None and 'subtype' not in parameters and inherited_subtype in {'stacked', 'percent_stacked'} and parameters.get('trendlines'):
            raise WorkbookProtocolError('unsupported_trendline', 'Stacked charts cannot contain trendlines')
        options = self._chart_options(parameters, effective_kind)
        sources = self._chart_sources(series) if series is not None else None
        if 'series_options' in options:
            self._validate_series_options(options, len(sources) if sources is not None else int(chart.SeriesCollection().Count),
                                          kind=kind if sources is None else kind or effective_kind,
                                          chart=chart if sources is None else None)
        if any(k in options for k in ('secondary_y_title', 'secondary_y_axis')) and not any(
                s.get('axis_group') == 'secondary' for s in options.get('series_options', [])):
            if 2 not in self._chart_axes(chart, group=2):
                raise WorkbookProtocolError('unsupported_axis', 'This chart has no secondary y axis')
        if 'data_labels' in options or 'trendlines' in options:
            count = len(sources) if sources is not None else int(chart.SeriesCollection().Count)
            points = ([int(x.Count) for _, x, _ in sources] if sources is not None else
                      [int(chart.SeriesCollection(i).Points().Count) for i in range(1, count + 1)])
            self._validate_chart_series_options(options, count, points)
        # Resolve every requested axis before mutation; nonexistent axes are a
        # parameter error, not a partially applied chart edit.
        requested_axes = [(number, prefix) for number, prefix in ((1, 'x'), (2, 'y'))
                          if any(prefix + suffix in options for suffix in ('_title', '_axis'))]
        if kind is None and requested_axes:
            axes = self._chart_axes(chart)
            for number, prefix in requested_axes:
                if number not in axes:
                    raise WorkbookProtocolError('unsupported_axis', f'This chart has no {prefix} axis')
        if not options and sources is None and kind is None:
            return {'operation': 'update_chart', 'sheet': sheet, 'name': name, 'changed': False}
        self._begin_mutation()
        if 'subtype' in options:
            chart.ChartType = CHART_SUBTYPES[effective_kind][options['subtype']]
        elif kind is not None:
            chart.ChartType = CHART_TYPES[kind]
        if sources is not None:
            self._replace_chart_series(chart, sources)
        series_expectations = self._apply_series_options(chart, options.get('series_options', []))
        self._apply_chart_options(chart, container, options)
        self._verify_series_options(chart, series_expectations)
        receipt = {'operation': 'update_chart', 'sheet': sheet, 'name': name,
                   'changed_properties': sorted([*options, *(['kind'] if kind else []),
                                                *(['series'] if sources is not None else [])])}
        self._record_mutation(receipt)
        operation_result = self._chart_operation_result(sheet, name, chart, container)
        if series_expectations:
            operation_result['verified_series_options'] = series_expectations
        self._replace_last_operation_result(operation_result)
        return receipt

    def _chart_axes(self, chart, group=1):
        # HasAxis is an indexed COM *property*. Late-bound pywin32 tries an
        # argumentless property get before HasAxis(n, 1), which can fail even
        # on a healthy chart. Enumerate the actual axes through its method.
        axes = self._safe_read_call('chart_axes', lambda: list(chart.Axes()))
        return {
            int(self._safe_read_call('chart_axis_type', lambda axis=axis: axis.Type)): axis
            for axis in axes
            if int(self._safe_read_call('chart_axis_group', lambda axis=axis: axis.AxisGroup)) == group
        }

    def chart_info(self, sheet, name, *, series_properties=False):
        """Actual current object state, on demand; no mutation or recalculation."""
        require_strict_bool(series_properties, 'series_properties')
        container = self._chart_object(sheet, name)
        chart = self._safe_read_call('chart', lambda: container.Chart)
        errors = []
        def read(key, action):
            try:
                return self._safe_read_call('chart_info_' + key, action)
            except WorkbookProtocolError as exc:
                if bool((exc.details or {}).get('transport_error')):
                    raise
                errors.append({'property': key, 'code': exc.code, 'error': str(exc)[:240]})
                return None
            except Exception as exc:
                if _looks_like_transport_error(exc):
                    raise
                errors.append({'property': key, 'error': str(exc)[:240]})
                return None
        result = {'sheet': sheet, 'name': name,
                  'object_name': name,
                  'object_id': f'{sheet}!chart:{name}',
                  'object_kind': 'chart',
                  'workbook_revision': self.workbook_revision,
                  'source': 'live_excel_object', 'excel_chart_type': read('type', lambda: int(chart.ChartType)),
                  'legend': read('legend', lambda: bool(chart.HasLegend)),
                  'title_present': read('title_present', lambda: bool(chart.HasTitle))}
        result['title'] = read('title', lambda: str(chart.ChartTitle.Text)) if result['title_present'] else None
        position = read('legend_position', lambda: int(chart.Legend.Position)) if result['legend'] else None
        result['legend_position'] = next((k for k, v in LEGEND_POSITIONS.items() if v == position), None)
        result['excel_legend_position'] = position
        result['kind'] = ('line' if result['excel_chart_type'] in {65, 66, 67} else
            next((k for k, values in CHART_SUBTYPES.items() if result['excel_chart_type'] in values.values()), None))
        result['subtype'] = ({65: 'standard', 66: 'stacked', 67: 'percent_stacked'}.get(result['excel_chart_type']) or
            next((k for k, v in CHART_SUBTYPES.get(result['kind'], {}).items() if v == result['excel_chart_type']), None))
        for key in ('left', 'top', 'width', 'height'):
            result[key] = read(key, lambda key=key: float(getattr(container, key.capitalize())))
        axes = read('axes', lambda: self._chart_axes(chart))
        for number, prefix in ((1, 'x'), (2, 'y')):
            present = number in axes if axes is not None else None
            state = {'present': present}
            if present:
                axis = axes[number]
                state['title_present'] = read(prefix + '_title_present', lambda: bool(axis.HasTitle))
                state['title'] = read(prefix + '_title', lambda: str(axis.AxisTitle.Text)) if state['title_present'] else None
                state['number_format'] = read(prefix + '_format', lambda: str(axis.TickLabels.NumberFormat))
                state['reverse_order'] = read(prefix + '_reverse', lambda: bool(axis.ReversePlotOrder))
                # Category axes need not expose numeric scales.
                if number == 2 or result['excel_chart_type'] in {-4169, 72, 73, 74, 75}:
                    for key in ('minimum', 'maximum'):
                        state[key] = read(prefix + key, lambda key=key: float(getattr(axis, key.capitalize() + 'Scale')))
                        state[key + '_auto'] = read(prefix + key + '_auto', lambda key=key: bool(getattr(axis, key.capitalize() + 'ScaleIsAuto')))
            result[prefix + '_axis'] = state
        count = read('series_count', lambda: int(chart.SeriesCollection().Count))
        result['series_count'] = count
        result['series'] = []
        for i in range(1, min(count or 0, 100) + 1):
            line = read(f'series_{i}', lambda i=i: chart.SeriesCollection(i))
            item = {'index': i, 'name': read(f'name_{i}', lambda: str(line.Name)),
                    'formula': read(f'formula_{i}', lambda: str(line.Formula))}
            if series_properties:
                item['excel_chart_type'] = read(f'series_type_{i}', lambda: int(line.ChartType))
                item['axis_group'] = read(f'series_axis_group_{i}', lambda: int(line.AxisGroup))
                item['kind'] = next((k for k, values in CHART_SUBTYPES.items()
                                     if item['excel_chart_type'] in values.values()), None)
            if result['excel_chart_type'] in {4, 63, 64, 65, 66, 67, -4169, 72, 73, 74, 75}:
                marker = read(f'marker_{i}', lambda: int(line.MarkerStyle))
                item['markers'] = next((k for k, v in MARKER_STYLES.items() if v == marker), None)
                item['excel_marker_style'] = marker
                item['smooth'] = read(f'smooth_{i}', lambda: bool(line.Smooth))
            present = read(f'labels_{i}', lambda: bool(line.HasDataLabels))
            item['data_labels'] = {'present': present}
            if present:
                labels = read(f'labels_object_{i}', lambda: line.DataLabels())
                for key, attribute in DATA_LABEL_PROPERTIES.items():
                    # Percentages are a pie-only Excel property.
                    if key == 'show_percentage' and result['kind'] != 'pie':
                        continue
                    value = read(f'label_{key}_{i}', lambda attribute=attribute: getattr(labels, attribute))
                    item['data_labels'][key] = (next((k for k, v in DATA_LABEL_POSITIONS.items() if v == value), None)
                                               if key == 'position' else value)
                item['data_labels']['scope'] = 'series defaults; individual point overrides may be mixed'
            trends = read(f'trendlines_{i}', lambda: line.Trendlines())
            trend_count = read(f'trendline_count_{i}', lambda: int(trends.Count))
            item['trendline_count'] = trend_count
            item['trendlines'] = []
            for j in range(1, min(trend_count or 0, 20) + 1):
                trend = read(f'trendline_{i}_{j}', lambda j=j: trends.Item(j))
                excel_type = read(f'trendline_type_{i}_{j}', lambda: int(trend.Type))
                type_name = next((k for k, v in TRENDLINE_TYPES.items() if v == excel_type), None)
                fact = {'index': j, 'type': type_name, 'excel_type': excel_type}
                for key, attribute in TRENDLINE_PROPERTIES.items():
                    if key == 'order' and type_name != 'polynomial' or key == 'period' and type_name != 'moving_average':
                        continue
                    if key == 'intercept' and type_name not in {'linear', 'polynomial', 'exponential'}:
                        continue
                    if type_name == 'moving_average' and key in {'display_equation', 'display_r_squared'}:
                        continue
                    fact[key] = read(f'trendline_{key}_{i}_{j}', lambda attribute=attribute: getattr(trend, attribute))
                if type_name in {'linear', 'polynomial', 'exponential'}:
                    fact['intercept_auto'] = read(f'trendline_intercept_auto_{i}_{j}', lambda: bool(trend.InterceptIsAuto))
                item['trendlines'].append(fact)
            item['trendlines_truncated'] = trend_count is not None and trend_count > 20
            result['series'].append(item)
        if series_properties:
            axes = read('secondary_axes', lambda: self._chart_axes(chart, group=2))
            secondary = {'present': 2 in axes if axes is not None else None}
            if axes is not None and 2 in axes:
                axis = axes[2]
                secondary['number_format'] = read('secondary_y_format', lambda: str(axis.TickLabels.NumberFormat))
                secondary['title_present'] = read('secondary_y_title_present', lambda: bool(axis.HasTitle))
                secondary['title'] = read('secondary_y_title', lambda: str(axis.AxisTitle.Text)) if secondary['title_present'] else None
            result['secondary_y_axis'] = secondary
        result['truncated'] = (count is not None and count > 100) or any(s['trendlines_truncated'] for s in result['series'])
        result['read_complete'] = not errors and not result['truncated']
        result['read_errors'] = errors
        return result

    def format(self, sheet, address, *, number_format=None, fill=None, bold=None,
               font_color=None, wrap=None, conditional_formula=None):
        prepared = prepare_format_parameters(number_format=number_format, fill=fill, bold=bold,
            font_color=font_color, wrap=wrap, conditional_formula=conditional_formula)
        fill, font_color = prepared['fill'], prepared['font_color']
        target, _, _ = self._range(sheet, address)
        range_target = target
        applied_number_format = number_format
        number_format_language_id = None
        if number_format is not None:
            applied_number_format, number_format_language_id = (
                _localize_number_format_color_names(self._workbook, number_format)
            )
        fill_value = rgb_to_excel_color(fill) if fill is not None else None
        font_value = rgb_to_excel_color(font_color) if font_color is not None else None
        self._begin_mutation()
        if conditional_formula is not None:
            target = target.FormatConditions.Add(Type=2, Operator=1, Formula1=conditional_formula)
        if fill_value is not None: target.Interior.Color=fill_value
        if font_value is not None: target.Font.Color=font_value
        if bold is not None: target.Font.Bold=bold
        if wrap is not None: target.WrapText=wrap
        if number_format is not None:
            try:
                target.NumberFormat = applied_number_format
            except Exception as exc:
                # Classify only Excel's explicit property rejection. RPC
                # disconnects, busy errors and unidentified COM failures keep
                # their original infrastructure/unknown path.
                info = getattr(exc, 'excepinfo', None)
                description = str(info[2] or '') if isinstance(info, tuple) and len(info) >= 6 else ''
                scode = info[5] if isinstance(info, tuple) and len(info) >= 6 else None
                if isinstance(scode, int) and scode & 0xFFFFFFFF == 0x800A03EC and 'numberformat' in description.casefold():
                    raise WorkbookProtocolError(
                        'excel_property_rejected',
                        f'Excel rejected NumberFormat={number_format!r}: {description}',
                        operation='format', phase='mutation', side_effects='partial',
                        details={'property': 'NumberFormat', 'actual': number_format,
                                 'applied': applied_number_format,
                                 'office_ui_language_id': number_format_language_id,
                                 'sheet': sheet, 'range': address, 'excel_scode': scode,
                                 'guidance': 'Check Excel format syntax and target restrictions; revise on a fresh candidate. No automatic format substitution.'},
                    ) from exc
                raise
        self._record_mutation({'operation': 'format', 'sheet': sheet, 'range': address,
                               'conditional': conditional_formula is not None})
        self._replace_last_operation_result(
            self._format_operation_result(
                sheet,
                address,
                range_target,
                {
                    'number_format': number_format,
                    'fill': fill,
                    'bold': bold,
                    'font_color': font_color,
                    'wrap': wrap,
                    'conditional_formula': conditional_formula,
                },
                formatted_target=target,
            )
        )

    def format_info(self, sheet, address):
        """Read formats, not an assertion that they satisfy the user's request.

        Native per-cell style access is expensive: this explicit query is
        bounded independently of matrix reads and never runs after every edit.
        """
        left, top, right, bottom = range_boundaries(address)
        if (right-left+1) * (bottom-top+1) > 1000:
            raise WorkbookProtocolError('range_too_large', 'format_info supports 1000 cells; split the range')
        target, rows, columns = self._range(sheet, address)
        errors = []
        def read(key, action):
            try:
                return self._safe_read_call('format_info_' + key, action)
            except WorkbookProtocolError as exc:
                if bool((exc.details or {}).get('transport_error')):
                    raise
                errors.append({'property': key, 'code': exc.code, 'error': str(exc)[:240]})
                return None
            except Exception as exc:
                if _looks_like_transport_error(exc):
                    raise
                errors.append({'property': key, 'error': str(exc)[:240]})
                return None
        def color(value):
            return excel_color_to_rgb(value)
        def style(obj, key, *, conditional=False):
            raw_fill = read(key + '_fill', lambda: obj.Interior.Color)
            raw_font = read(key + '_font_color', lambda: obj.Font.Color)
            result = {
                'fill': color(raw_fill),
                'fill_pattern': read(key + '_pattern', lambda: obj.Interior.Pattern),
                'font_color': color(raw_font),
                'bold': read(key + '_bold', lambda: obj.Font.Bold),
                'number_format': read(key + '_number_format', lambda: obj.NumberFormat),
            }
            unknown_colors = {name: {'encoding': 'excel_ole_color', 'value': value}
                for name, value in (('fill', raw_fill), ('font_color', raw_font))
                if value is not None and excel_color_to_rgb(value) is None}
            if unknown_colors:
                result['unresolved_color_storage'] = unknown_colors
            if not conditional:
                result['wrap'] = read(key + '_wrap', lambda: obj.WrapText)
            return result
        cells = []
        for row in range(rows):
            for column in range(columns):
                coordinate = f'{get_column_letter(left+column)}{top+row}'
                cell = read(coordinate, lambda r=row, c=column: target.Cells(r+1, c+1))
                cells.append({'cell': coordinate, **style(cell, coordinate)})
        rules = []
        count = read('rule_count', lambda: int(target.FormatConditions.Count))
        for i in range(1, min(count or 0, 100) + 1):
            error_count = len(errors)
            rule = read(f'rule_{i}', lambda i=i: target.FormatConditions.Item(i))
            kind = read(f'rule_type_{i}', lambda: int(rule.Type))
            item = {'index': i, 'excel_type': kind,
                    'range': read(f'rule_range_{i}', lambda: str(rule.AppliesTo.Address)),
                    'priority': read(f'priority_{i}', lambda: int(rule.Priority))}
            # Different CF classes have different properties. Do not pretend
            # a color scale or data bar is an expression rule.
            if kind in (1, 2):
                item.update(style(rule, f'rule_{i}', conditional=True))
                item['formula1'] = read(f'formula1_{i}', lambda: rule.Formula1)
                item['stop_if_true'] = read(f'stop_if_true_{i}', lambda: bool(rule.StopIfTrue))
                if kind == 1:
                    item['operator'] = read(f'operator_{i}', lambda: int(rule.Operator))
                    if item['operator'] in (1, 2):
                        item['formula2'] = read(f'formula2_{i}', lambda: rule.Formula2)
                item['details_complete'] = len(errors) == error_count
            else:
                item['details_complete'] = False
                item['limitation'] = 'Use saved conditional_formatting object inspection for this rule type'
            rules.append(item)
        truncated = count is not None and count > 100
        return {'sheet': sheet, 'range': address, 'workbook_revision': self.workbook_revision,
                'source': 'live_excel_object', 'cells': cells, 'rules': rules,
                'rule_count': count, 'truncated': truncated,
                'read_complete': not errors and not truncated and all(r['details_complete'] for r in rules),
                'read_errors': errors,
                'authority': 'Static styles and rule definitions, not evaluated conditional appearance'}

    def objects(self, sheet):
        sheet = require_string(sheet, 'sheet')
        worksheet = self._worksheet(sheet, operation='objects')
        chart_count = self._safe_read_call(
            'operation_chart_count', lambda: worksheet.ChartObjects().Count
        )
        pivot_count = self._safe_read_call(
            'operation_pivot_count', lambda: worksheet.PivotTables().Count
        )
        table_count = self._safe_read_call(
            'operation_table_count', lambda: worksheet.ListObjects.Count
        )
        charts = [
            str(
                self._safe_read_call(
                    'operation_chart_name',
                    lambda i=i: worksheet.ChartObjects(i).Name,
                )
            )
            for i in range(1, int(chart_count) + 1)
        ]
        pivots = [
            str(
                self._safe_read_call(
                    'operation_pivot_name',
                    lambda i=i: worksheet.PivotTables(i).Name,
                )
            )
            for i in range(1, int(pivot_count) + 1)
        ]
        tables = [
            str(
                self._safe_read_call(
                    'operation_table_name',
                    lambda i=i: worksheet.ListObjects.Item(i).Name,
                )
            )
            for i in range(1, int(table_count) + 1)
        ]
        result = {
            'sheet': sheet,
            'charts': charts,
            'pivots': pivots,
            'tables': tables,
            'directory_complete': True,
        }
        self._object_directory_cache[sheet.casefold()] = {
            key: (list(value) if isinstance(value, list) else value)
            for key, value in result.items()
        }
        return result

    def _compat_object_directory_after_mutation(self, sheet, object_kind, name):
        """Return the legacy directory-shaped value without implicit I/O.

        A caller that previously inspected the directory gets that cached
        snapshot updated with the object just created.  Otherwise the return
        retains the historical keys but explicitly marks the directory
        incomplete; ``w.objects(sheet)`` is the opt-in authoritative query.
        The authoritative live projection remains in ``w.last_operation_result``.
        """

        cached = self._object_directory_cache.get(str(sheet).casefold())
        if isinstance(cached, dict):
            result = {
                key: (list(value) if isinstance(value, list) else value)
                for key, value in cached.items()
            }
            result.setdefault('sheet', sheet)
            result.setdefault('charts', [])
            result.setdefault('pivots', [])
            result.setdefault('tables', [])
            names = result["charts" if object_kind == "chart" else "pivots"]
            if name not in names:
                names.append(name)
            result['directory_complete'] = False
            result['directory_status'] = 'stale_after_mutation'
            return result
        return {
            'sheet': sheet,
            'charts': [name] if object_kind == 'chart' else [],
            'pivots': [name] if object_kind == 'pivot' else [],
            'tables': [],
            'directory_complete': False,
            'directory_status': 'not_queried',
        }

    def _range(self, sheet, address):
        if not isinstance(sheet, str) or not sheet:
            raise WorkbookProtocolError('invalid_operation', 'An exact worksheet name is required')
        if not isinstance(address, str) or '!' in address or ',' in address:
            raise WorkbookProtocolError('invalid_operation', 'Use one explicit A1 rectangle')
        left, top, right, bottom = range_boundaries(address)
        if (None in (left, top, right, bottom) or not 1 <= left <= right <= 16384
                or not 1 <= top <= bottom <= 1048576):
            raise WorkbookProtocolError('invalid_operation', 'Range is outside Excel bounds')
        if (right - left + 1) * (bottom - top + 1) > MAX_READ_CELLS:
            raise WorkbookProtocolError('invalid_operation', f'Batch exceeds {MAX_READ_CELLS} cells; split into bounded ranges')
        worksheet = self._worksheet(sheet, operation=self._operation_name or 'range')
        return self._safe_read_call('operation_range', lambda: worksheet.Range(address)), bottom-top+1, right-left+1

    def _worksheet(self, sheet, *, operation: str):
        """Resolve one actual worksheet and expose a bounded name list on failure."""

        if not isinstance(sheet, str) or not sheet.strip():
            raise WorkbookProtocolError(
                'invalid_sheet',
                'An exact worksheet name is required',
                operation=operation,
            )
        try:
            return self._read_call(
                'operation_sheet',
                lambda: self._workbook.Worksheets.Item(sheet),
            )
        except Exception as exc:
            try:
                available = self.sheets()
            except Exception:
                available = None
            proven_missing = available is not None and sheet.casefold() not in {
                name.casefold() for name in available
            }
            if not proven_missing and not _is_missing_worksheet_error(exc):
                # Preserve a COM/transport failure as unknown side effects;
                # callers must not mistake it for a harmless bad sheet name.
                raise WorkbookProtocolError(
                    'worksheet_resolution_failed',
                    'Worksheet lookup failed before a reliable name match could be made',
                    operation=operation,
                    phase='read',
                    side_effects='unknown',
                    origin='unknown', model_actionable=None,
                    details={
                        'reason': type(exc).__name__,
                        'exception': str(exc)[:240],
                        'transport_error': _looks_like_transport_error(exc),
                    },
                ) from exc
            raise WorkbookProtocolError(
                'unknown_sheet',
                f'Worksheet {sheet!r} was not found',
                operation=operation,
                phase='validation',
                details={'requested_sheet': sheet, 'available_sheets': (available or [])[:32],
                    'available_sheet_count': len(available) if available is not None else None,
                    'available_sheets_truncated': len(available)>32 if available is not None else None},
            ) from exc

    def read(self, sheet, address, *, formulas=False):
        formulas = require_strict_bool(formulas, 'formulas', default=False)
        # Resolve and validate the requested range before crossing the Excel
        # calculation barrier.  A malformed read must be a pure validation
        # error, not a hidden recalculation with a potentially unknown COM
        # side effect.
        target, rows, columns = self._range(sheet, address)
        # Formula text plus literal constants does not depend on calculation.
        # Only value reads need the calculation barrier; a formula inspection
        # must not block on unrelated circular/expensive workbook calculation.
        if formulas:
            has_formula = self._safe_read_call('operation_read_has_formula', lambda: getattr(target, 'HasFormula', None))
        else:
            self._ensure_range_values_current(target, 'operation_read_has_formula')
        result = self._safe_read_call('operation_read', lambda: target.Value2)
        # COM returns a scalar for one cell, a flat vector for a one-dimensional
        # range on some Excel versions, and a tuple-of-tuples otherwise.  One
        # shared normalizer keeps the public read ABI rectangular in all cases.
        values = normalize_matrix(result, rows, columns)
        if not formulas:
            return values
        # Excel can stringify constants in a multi-cell Formula getter. Keep
        # their Value2 types, replacing only cells known to contain a formula.
        # HasFormula also distinguishes literal '=text' from an actual formula.
        if has_formula is False:
            return values
        expressions = normalize_matrix(
            self._safe_read_call('operation_read_formulas', lambda: target.Formula), rows, columns)
        if has_formula is True:
            return expressions
        for row in range(rows):
            for column in range(columns):
                expression = expressions[row][column]
                if isinstance(expression, str) and expression.startswith('='):
                    actual = self._safe_read_call(
                        'operation_read_formula_flag',
                        lambda row=row, column=column: target.Cells(row + 1, column + 1).HasFormula)
                    if actual:
                        values[row][column] = expression
        return values

    def read_facts(self, sheet, address, *, calculate=True, include_style=False, fields=None):
        """Read raw Excel values and formulas with one shared fact contract.

        ``read`` remains the compatibility API.  This explicit method is for
        cases where a model must distinguish a Value2 serial, formula text,
        display format and calculation provenance instead of parsing a date
        from a formatted string.  ``calculate=False`` is a structural read:
        formula/value/format facts are returned without crossing the Excel
        calculation barrier.  ``include_style`` adds best-effort native style
        identity per cell without changing the legacy fact shape.  ``fields``
        is an optional response projection; omitting it preserves the complete
        historical shape.  Native reads support value, formula, calculation,
        format and style.  Context, dependency and reference facts belong to
        the bounded observation queries and are rejected before Excel access.
        """

        selected_fields = None
        if fields is not None:
            selected_fields, fields_error = normalize_observation_fields(fields)
            if fields_error:
                raise WorkbookProtocolError(
                    "invalid_fields",
                    fields_error,
                    operation="read_facts",
                    phase="validation",
                    details={
                        "parameter": "fields",
                        "allowed": sorted(OBSERVATION_FIELDS),
                    },
                )
            unsupported = sorted(set(selected_fields or ()) - _NATIVE_READ_FACT_FIELDS)
            if unsupported:
                raise WorkbookProtocolError(
                    "unsupported_fields",
                    "native read_facts does not provide: " + ", ".join(unsupported),
                    operation="read_facts",
                    phase="validation",
                    details={
                        "parameter": "fields",
                        "unsupported": unsupported,
                        "supported": sorted(_NATIVE_READ_FACT_FIELDS),
                        "use": {
                            "context": "observe/inspect_table cells or ranges",
                            "dependencies": "trace_workbook_dependencies",
                            "reference_facts": "inspect_table cells with reference_facts",
                        },
                    },
                )
        calculate = require_strict_bool(calculate, 'calculate', default=True)
        include_style = require_strict_bool(include_style, 'include_style', default=False)
        # An explicit style projection asks for the optional native style
        # identity.  The legacy ``include_style`` switch remains unchanged
        # when no projection was requested.
        if selected_fields is not None and "style" in selected_fields:
            include_style = True
        target, rows, columns = self._range(sheet, address)
        calculation = None
        has_formula = self._safe_read_call('operation_read_facts_has_formula', lambda: getattr(target, 'HasFormula', None))
        if has_formula is False:
            calculation = {'mode': 'not_needed', 'reason': 'requested_range_contains_only_constants',
                           'recalculated_for_revision': None, 'workbook_revision': self.workbook_revision}
        elif not calculate:
            calculation = {
                'mode': 'not_requested',
                'reason': 'calculation_not_requested_for_structural_observation',
                'recalculated_for_revision': None,
                'workbook_revision': self.workbook_revision,
            }
        elif self._before_read is not None:
            calculation = self._before_read(self.workbook_revision)
        values = normalize_matrix(
            self._safe_read_call('operation_read_facts_values', lambda: target.Value2),
            rows,
            columns,
        )
        formulas = normalize_matrix(
            self._safe_read_call('operation_read_facts_formulas', lambda: target.Formula),
            rows,
            columns,
        )
        raw_formats = self._safe_read_call(
            'operation_read_facts_formats', lambda: target.NumberFormat,
        )
        formats, format_resolution = _number_format_matrix(
            target,
            raw_formats,
            rows,
            columns,
            self._safe_read_call,
        )
        date_system = self._safe_read_call(
            'operation_read_facts_date_system',
            lambda: 1904 if bool(self._workbook.Date1904) else 1900,
        )
        left, top, _right, _bottom = range_boundaries(address)
        cells = []
        for row_index in range(rows):
            for column_index in range(columns):
                coordinate = f'{get_column_letter(left + column_index)}{top + row_index}'
                formula = formulas[row_index][column_index]
                formula = formula if has_formula is not False and isinstance(formula, str) and formula.startswith('=') else None
                value = values[row_index][column_index]
                fact = build_cell_fact(
                    coordinate=coordinate,
                    value=value,
                    formula=formula,
                    data_type='f' if formula else '',
                    number_format=formats[row_index][column_index],
                    # Keep formula text and its live Value2 result in
                    # separate contract fields.  This aligns native facts
                    # with file/stream readers without changing ``read``.
                    raw_value=formula if formula else value,
                    raw_value_exact=True,
                    # Value2 is still useful for a structural observation, but
                    # when the caller explicitly skips the calculation
                    # barrier it may be Excel's saved/stale cache.  Do not
                    # label that value as freshly calculated.
                    calculated_value=value if formula else None,
                    calculation_status=(
                        'live_excel_read'
                        if formula and calculate
                        else 'not_requested'
                        if formula
                        else 'constant'
                    ),
                    date_system=date_system,
                    source='excel_com_value2',
                )
                if include_style:
                    try:
                        cell = self._safe_read_call(
                            'operation_read_facts_style_cell',
                            lambda row_index=row_index, column_index=column_index:
                                target.Cells(row_index + 1, column_index + 1),
                        )
                        style_value = self._safe_read_call(
                            'operation_read_facts_style',
                            lambda cell=cell: getattr(cell, 'Style'),
                        )
                        fact['has_style'] = style_value is not None
                        if isinstance(style_value, (int, float)) and not isinstance(style_value, bool):
                            fact['style_id'] = int(style_value)
                        elif style_value not in (None, ''):
                            fact['style_name'] = str(style_value)[:240]
                    except WorkbookProtocolError as exc:
                        if bool((exc.details or {}).get('transport_error')):
                            raise
                        # Style is explicitly optional.  Preserve an
                        # unavailable marker rather than turning a style read
                        # gap into a failed workbook mutation.
                        fact.setdefault('fields_unavailable', []).append('style')
                        fact.setdefault('style_read_errors', []).append({
                            'code': exc.code,
                            'message': str(exc)[:240],
                        })
                # Availability is not freshness or numerical correctness.
                # Value2 may be zero, False, empty text, blank, or an error.
                fact['value_available'] = True
                cells.append(fact)
        snapshot = {
            'schema_version': 'dataflow.processing.workbook_facts.v1',
            'cell_fact_schema_version': CONTRACT_SCHEMA_VERSION,
            'sheet': sheet,
            'range': address,
            'shape': {'rows': rows, 'columns': columns},
            'max_cells': MAX_READ_CELLS,
            'truncated': False,
            'format_resolution': format_resolution,
            'number_format_mixed': format_resolution == 'mixed_unknown',
            'workbook_revision': self.workbook_revision,
            'read_complete': True,
            'calculation': calculation if isinstance(calculation, dict) else {
                'mode': 'unknown', 'recalculated_for_revision': None,
                'workbook_revision': self.workbook_revision,
            },
            'cells': cells,
            'authority': (
                'raw Excel Value2, Formula and NumberFormat facts from the active private workbook; '
                'display hints do not infer business meaning'
            ),
        }
        if selected_fields is None:
            return snapshot
        return self._project_read_facts(snapshot, selected_fields)

    @staticmethod
    def _project_read_facts(snapshot, fields):
        """Project native facts without changing their coordinates or meaning.

        ``read_facts`` always reads one coherent Excel snapshot.  Projection is
        deliberately performed after that read so selecting fewer fields never
        changes calculation barriers, workbook revisions, date systems, or
        the distinction between an absent value and a value of ``0``/``False``.
        The metadata needed to interpret freshness and truncation remains in
        the response; only per-cell fact groups are selected.
        """

        metadata_keys = (
            'schema_version', 'cell_fact_schema_version', 'sheet', 'range',
            'shape', 'max_cells', 'truncated', 'format_resolution',
            'number_format_mixed', 'workbook_revision', 'read_complete',
            'calculation', 'authority',
        )
        projected = {
            key: snapshot[key]
            for key in metadata_keys
            if key in snapshot
        }
        projected['observation_fields'] = list(fields)
        projected_cells = []
        for fact in list(snapshot.get('cells') or []):
            if not isinstance(fact, dict):
                continue
            item = {'cell': fact.get('cell')}
            selected = set(fields)
            if 'value' in selected:
                for key in ('value', 'value_available', 'data_type'):
                    if key in fact:
                        item[key] = fact[key]
                storage = fact.get('storage')
                if isinstance(storage, dict):
                    value_storage = {
                        key: storage[key]
                        for key in (
                            'type', 'raw_value', 'raw_value_present',
                            'raw_value_type', 'raw_value_exact',
                            'typed_value', 'typed_value_kind', 'date_system',
                            'source',
                        )
                        if key in storage
                    }
                    if value_storage:
                        item['storage'] = value_storage
            if 'formula' in selected:
                for key in ('formula', 'formula_metadata'):
                    if key in fact:
                        item[key] = fact[key]
            if 'calculation' in selected:
                for key in (
                    'calculated_value', 'calculation_status',
                ):
                    if key in fact:
                        item[key] = fact[key]
                item['calculated_value_present'] = (
                    'calculated_value' in fact
                )
                storage = fact.get('storage')
                if isinstance(storage, dict) and 'date_system' in storage:
                    item['date_system'] = storage['date_system']
            if 'format' in selected:
                for key in ('number_format', 'display'):
                    if key in fact:
                        item[key] = fact[key]
                storage = fact.get('storage')
                if isinstance(storage, dict) and 'date_system' in storage:
                    item['date_system'] = storage['date_system']
            if 'style' in selected:
                for key in (
                    'style_id', 'has_style', 'style_name', 'style_detail',
                    'style_read_errors',
                ):
                    if key in fact:
                        item[key] = fact[key]
            # A valid native fact can still carry an optional-property warning;
            # retain it even when the warning's group was not selected.
            if 'fields_unavailable' in fact:
                item['fields_unavailable'] = list(fact['fields_unavailable'])
            projected_cells.append(item)
        projected['cells'] = projected_cells
        return projected

    @staticmethod
    def _project_observed_cell(fact, fields):
        """Project one live fact without inventing unavailable semantics."""

        projected = {"cell": fact.get("cell")}
        unavailable = []
        fields = list(fields or ())
        if "value" in fields:
            projected["value"] = fact.get("value")
            storage = fact.get("storage")
            if isinstance(storage, dict) and "date_system" in storage:
                # Keep the workbook epoch with a value-only observation.  It
                # explains an Excel serial without asserting that the value
                # is a date or converting it to a display string.
                projected["date_system"] = storage.get("date_system")
        if "formula" in fields:
            projected["formula"] = fact.get("formula")
        if "calculation" in fields:
            projected["calculated_value"] = fact.get("calculated_value")
            projected["calculation_status"] = fact.get("calculation_status")
            storage = fact.get("storage")
            if isinstance(storage, dict) and "date_system" in storage:
                projected["date_system"] = storage.get("date_system")
        if "format" in fields:
            projected["number_format"] = fact.get("number_format")
            display = fact.get("display")
            if isinstance(display, dict) and "hint" in display:
                projected["display_hint"] = display.get("hint")
        if "style" in fields:
            projected["style_id"] = fact.get("style_id")
            projected["has_style"] = fact.get("has_style")
            if "style_name" in fact:
                projected["style_name"] = fact.get("style_name")
        # The live COM ABI deliberately does not claim neighborhood or formula
        # lineage from a single-cell read.  Return an explicit availability
        # marker so callers can issue a separate, bounded query instead of
        # mistaking omitted data for an empty relationship.
        for field in ("context", "dependencies", "reference_facts"):
            if field in fields:
                unavailable.append(field)
        if unavailable:
            projected["fields_unavailable"] = unavailable
        return projected

    @staticmethod
    def _apply_requested_field_status(snapshot, fields):
        """Mark requested projections that this ABI did not actually return."""

        requested = [str(field) for field in (fields or [])]
        if not requested:
            return snapshot
        # A field being part of the ABI is not evidence that this particular
        # observation returned it.  In particular, optional COM properties
        # can be unsupported for a valid object/layout.  Treat nested range
        # projections as present only when the requested key is actually in
        # the returned snapshot; never silently turn a missing field into a
        # complete read merely because its name is known to the schema.
        nested = set()
        for key in ("result_ranges", "grand_totals_status"):
            value = snapshot.get(key)
            if isinstance(value, dict):
                nested.update(str(name) for name in value)
        available = {str(key) for key in snapshot} | nested
        unavailable = [field for field in requested if field not in available]
        if unavailable:
            snapshot["fields_unavailable"] = sorted(set(unavailable))
            if snapshot.get("read_status") == "complete":
                snapshot["read_status"] = "partial"
            snapshot["read_complete"] = False
        return snapshot

    @staticmethod
    def _observe_result_base(item, revision):
        result = {
            "request_index": item.get("request_index"),
            "kind": item.get("kind"),
            "status": "pending",
            "source_state": "live",
            "workbook_revision": revision,
        }
        for key in ("sheet", "object_kind", "object_id", "object_name", "artifact_name", "fields"):
            if item.get(key) not in (None, ""):
                result[key] = item[key]
        return result

    def _observe_cells_or_ranges(self, item):
        from .observation_contract import normalize_finite_range

        kind = item.get("kind")
        fields = list(item.get("fields") or (
            "value", "formula", "calculation", "format"
        ))
        addresses = list(item.get("cells") or item.get("ranges") or [])
        result = self._observe_result_base(item, self.workbook_revision)
        result["observation_fields"] = fields
        records = []
        range_records = []
        errors = []
        truncated = False
        for address in addresses:
            if kind == "ranges":
                canonical = normalize_finite_range(address)
                if canonical is None:
                    errors.append({"address": address, "code": "invalid_range"})
                    continue
                left, top, right, bottom = range_boundaries(canonical)
                area = (right - left + 1) * (bottom - top + 1)
                # A single observe request is intentionally bounded.  Large
                # workbooks should be explored with a few smaller, explicit
                # ranges instead of flooding one response/context window.
                if area > 2000:
                    errors.append({
                        "address": canonical,
                        "code": "range_too_large",
                        "message": "Split live observations into ranges of at most 2000 cells",
                    })
                    truncated = True
                    continue
            else:
                canonical = address
            try:
                facts = self.read_facts(
                    item.get("sheet"),
                    canonical,
                    calculate="calculation" in fields,
                    include_style="style" in fields,
                )
                observed = [
                    self._project_observed_cell(fact, fields)
                    for fact in (facts.get("cells") or [])
                ]
                records.extend(observed)
                if kind == "ranges":
                    range_records.append({
                        "requested_range": canonical,
                        "returned_range": facts.get("range") or canonical,
                        "range_complete": not any(
                            fact.get("fields_unavailable") for fact in observed
                        ),
                        "cell_facts": observed,
                    })
            except Exception as exc:
                if _is_transport_protocol_error(exc) or _looks_like_transport_error(exc):
                    raise
                errors.append({
                    "address": canonical,
                    "code": getattr(exc, "code", "live_read_failed"),
                    "message": str(exc)[:240],
                })
        result["cells"] = records
        unavailable_fields = sorted({
            field
            for record in records
            for field in (record.get("fields_unavailable") or [])
        })
        if unavailable_fields:
            result["fields_unavailable"] = unavailable_fields
        if kind == "ranges":
            # Keep the historical flattened ``cells`` projection while also
            # exposing the same per-range shape used by saved observations.
            result["ranges"] = range_records
        result["read_errors"] = errors
        result["truncated"] = truncated
        result["read_status"] = (
            "unavailable" if not records and errors else
            "partial" if errors or truncated or unavailable_fields else "complete"
        )
        result["read_complete"] = result["read_status"] == "complete"
        return result

    def _resolve_live_object(self, item):
        """Resolve a native object by exact identity, then unique casefold."""

        kind = str(item.get("object_kind") or "").casefold()
        sheet = item.get("sheet")
        if kind in {"workbook", "sheet", "directory", "layout"}:
            return None, None
        if not isinstance(sheet, str) or not sheet.strip():
            raise WorkbookProtocolError(
                "invalid_object_scope",
                "A worksheet is required to observe this native object kind",
                operation="observe",
                phase="validation",
            )
        worksheet = self._worksheet(sheet, operation="observe")
        if kind == "chart":
            collection = self._safe_read_call("observe_chart_objects", lambda: worksheet.ChartObjects())
            count = int(self._safe_read_call("observe_chart_count", lambda: collection.Count))
            entries = [
                (
                    self._safe_read_call("observe_chart_name", lambda index=index: collection.Item(index).Name),
                    self._safe_read_call("observe_chart_object", lambda index=index: collection.Item(index)),
                )
                for index in range(1, count + 1)
            ]
            prefix = f"{sheet}!chart:"
        elif kind == "pivot":
            collection = self._safe_read_call("observe_pivot_tables", lambda: worksheet.PivotTables())
            count = int(self._safe_read_call("observe_pivot_count", lambda: collection.Count))
            entries = [
                (
                    self._safe_read_call("observe_pivot_name", lambda index=index: collection.Item(index).Name),
                    self._safe_read_call("observe_pivot_object", lambda index=index: collection.Item(index)),
                )
                for index in range(1, count + 1)
            ]
            prefix = f"{sheet}!pivot:"
        elif kind == "table":
            collection = self._safe_read_call("observe_tables", lambda: worksheet.ListObjects)
            count = int(self._safe_read_call("observe_table_count", lambda: collection.Count))
            entries = [
                (
                    self._safe_read_call("observe_table_name", lambda index=index: collection.Item(index).Name),
                    self._safe_read_call("observe_table_object", lambda index=index: collection.Item(index)),
                )
                for index in range(1, count + 1)
            ]
            prefix = f"{sheet}!table:"
        else:
            raise WorkbookProtocolError(
                "unsupported_object_kind",
                f"Live observation of {kind!r} is not exposed by this ABI",
                operation="observe",
                phase="validation",
            )
        object_id = str(item.get("object_id") or "")
        object_name = str(item.get("object_name") or "")
        def resolve(selector, *, by_name):
            if not selector:
                return []
            exact = []
            for raw_name, raw_obj in entries:
                name = str(raw_name)
                identity = prefix + name
                value = name if by_name else identity
                if value == selector:
                    exact.append((name, identity, raw_obj))
            if exact:
                return exact
            folded = []
            for raw_name, raw_obj in entries:
                name = str(raw_name)
                identity = prefix + name
                value = name if by_name else identity
                if value.casefold() == selector.casefold():
                    folded.append((name, identity, raw_obj))
            return folded

        id_candidates = resolve(object_id, by_name=False)
        name_candidates = resolve(object_name, by_name=True)

        def candidate_identities(candidates):
            """Expose only exact identities when a selector is ambiguous."""

            return [
                {
                    "object_kind": kind,
                    "object_id": identity,
                    "object_name": name,
                    "sheet": sheet,
                }
                for name, identity, _obj in candidates[:50]
            ]

        if object_id and len(id_candidates) != 1:
            if len(id_candidates) > 1:
                raise WorkbookProtocolError(
                    "ambiguous_object",
                    "Object identity is ambiguous; use the exact object_id",
                    operation="observe",
                    phase="validation",
                    details={"selector": "object_id", "candidates": candidate_identities(id_candidates)},
                )
            raise WorkbookProtocolError(
                "object_not_found",
                "The requested object_id was not found",
                operation="observe",
                phase="validation",
            )
        if object_name and len(name_candidates) != 1:
            if len(name_candidates) > 1:
                raise WorkbookProtocolError(
                    "ambiguous_object",
                    "Object name is ambiguous; supply the exact object_id too",
                    operation="observe",
                    phase="validation",
                    details={"selector": "object_name", "candidates": candidate_identities(name_candidates)},
                )
            raise WorkbookProtocolError(
                "object_not_found",
                "The requested object_name was not found",
                operation="observe",
                phase="validation",
            )
        if object_id and object_name:
            id_identity = id_candidates[0][1]
            name_identity = name_candidates[0][1]
            if id_identity.casefold() != name_identity.casefold():
                raise WorkbookProtocolError(
                    "object_identity_mismatch",
                    "object_id and object_name identify different objects",
                    operation="observe",
                    phase="validation",
                    details={
                        "object_id": object_id,
                        "object_name": object_name,
                        "id_candidates": candidate_identities(id_candidates),
                        "name_candidates": candidate_identities(name_candidates),
                    },
                )
            name, identity, obj = id_candidates[0]
        elif object_id:
            name, identity, obj = id_candidates[0]
        elif object_name:
            name, identity, obj = name_candidates[0]
        else:
            raise WorkbookProtocolError(
                "missing_object_identity",
                "Supply object_id or object_name for a native object observation",
                operation="observe",
                phase="validation",
            )
        return obj, {"name": name, "id": identity, "kind": kind, "sheet": sheet}

    def _observe_object(self, item):
        kind = str(item.get("object_kind") or "").casefold()
        result = self._observe_result_base(item, self.workbook_revision)
        fields = list(item.get("fields") or [])
        if kind == "sheet":
            names = self.sheets()
            requested_sheet = item.get("sheet")
            if requested_sheet and requested_sheet not in names:
                result.update({
                    "status": "not_found",
                    "sheets": names,
                    "read_complete": False,
                    "read_errors": [{"code": "sheet_not_found", "sheet": requested_sheet}],
                })
            else:
                result.update({"status": "complete", "sheets": names, "read_complete": True})
            self._apply_requested_field_status(result, fields)
            return result
        if kind == "workbook":
            names = self.sheets()
            result.update({
                "status": "complete", "sheets": names,
                "sheet_count": len(names), "read_complete": True,
            })
            self._apply_requested_field_status(result, fields)
            return result
        if kind in {"directory", "layout"}:
            sheets = [str(item.get("sheet"))] if item.get("sheet") else self.sheets()
            directories = []
            for sheet in sheets:
                try:
                    directories.append(self.objects(sheet))
                except Exception as exc:
                    if _is_transport_protocol_error(exc) or _looks_like_transport_error(exc):
                        raise
                    directories.append({
                        "sheet": sheet, "read_status": "unavailable",
                        "read_errors": [{"message": str(exc)[:240]}],
                    })
            complete = all(
                item.get("read_status") not in {"unavailable", "partial"}
                for item in directories
            )
            result.update({
                "status": "complete" if complete else "partial",
                "directories": directories,
                "read_complete": complete,
            })
            self._apply_requested_field_status(result, fields)
            return result
        obj, identity = self._resolve_live_object(item)
        if kind == "chart":
            snapshot = self._chart_operation_result(item.get("sheet"), identity["name"], obj.Chart, obj)
        elif kind == "pivot":
            snapshot = self._pivot_operation_result(item.get("sheet"), identity["name"], obj)
        elif kind == "table":
            errors = []
            ranges = {}
            for attribute, key in (
                ("Range", "whole"), ("HeaderRowRange", "header"),
                ("DataBodyRange", "data"), ("TotalsRowRange", "totals"),
            ):
                value = self._optional_result_read(errors, attribute, lambda attribute=attribute: getattr(obj, attribute))
                address = self._a1_address(value)
                ranges[key] = [address] if address else []
            snapshot = {
                "operation": "observe", "object_kind": "table",
                "object_name": identity["name"], "object_id": identity["id"],
                "sheet": item.get("sheet"), "source_state": "live",
                "workbook_revision": self.workbook_revision,
                "result_ranges": ranges,
                "read_status": "partial" if errors else "complete",
                "read_complete": not errors, "read_errors": errors,
                "show_totals": self._optional_result_read(errors, "ShowTotals", lambda: bool(obj.ShowTotals)),
            }
        else:
            snapshot = {"object_kind": kind, "source_state": "live", "read_status": "unavailable"}
        if fields:
            snapshot["requested_fields"] = fields
        self._apply_requested_field_status(snapshot, fields)
        result.update(snapshot)
        result["status"] = "complete" if snapshot.get("read_status") == "complete" else snapshot.get("read_status", "unavailable")
        result["read_complete"] = bool(snapshot.get("read_complete", result["status"] == "complete"))
        return result

    def observe(self, requests):
        """Batch live cell/range/object observations in one IPC request.

        This is a read-only projection of the current private workbook.  It
        never increments ``workbook_revision`` and never creates an Excel
        process or an implicit candidate.  Invalid items remain visible beside
        valid siblings so a typo cannot discard useful live facts.
        """

        from .observation_contract import normalize_observe_requests

        normalized, error = normalize_observe_requests(requests, max_requests=8, max_cells=20)
        if error:
            raise WorkbookProtocolError(
                "invalid_observe", error, operation="observe", phase="validation"
            )
        results = []
        for item in normalized or []:
            if item.get("status") == "invalid_request":
                result = self._observe_result_base(item, self.workbook_revision)
                result.update({"status": "invalid_request", "reason": item.get("reason")})
            elif item.get("artifact_name"):
                result = self._observe_result_base(item, self.workbook_revision)
                requested_artifact = str(item.get("artifact_name"))
                if not self.artifact_name:
                    result.update({
                        "status": "invalid_request",
                        "reason": "current live artifact identity is unavailable",
                        "read_complete": False,
                    })
                elif requested_artifact.casefold() != self.artifact_name.casefold():
                    result.update({
                        "status": "invalid_request",
                        "reason": "artifact_name does not match the current live workbook",
                        "expected_artifact_name": self.artifact_name,
                        "read_complete": False,
                    })
                else:
                    try:
                        result = (
                            self._observe_cells_or_ranges(item)
                            if item.get("kind") in {"cells", "ranges"}
                            else self._observe_object(item)
                        )
                    except Exception as exc:
                        if _is_transport_protocol_error(exc) or _looks_like_transport_error(exc):
                            raise
                        result = self._observe_result_base(item, self.workbook_revision)
                        result.update({
                            "status": "unavailable",
                            "read_complete": False,
                            "read_errors": [{
                                "code": getattr(exc, "code", "live_observation_failed"),
                                "message": str(exc)[:240],
                            }],
                        })
            else:
                try:
                    result = (
                        self._observe_cells_or_ranges(item)
                        if item.get("kind") in {"cells", "ranges"}
                        else self._observe_object(item)
                    )
                except Exception as exc:
                    if _is_transport_protocol_error(exc) or _looks_like_transport_error(exc):
                        raise
                    result = self._observe_result_base(item, self.workbook_revision)
                    result.update({
                        "status": "unavailable",
                        "read_complete": False,
                        "read_errors": [{
                            "code": getattr(exc, "code", "live_observation_failed"),
                            "message": str(exc)[:240],
                        }],
                    })
            results.append(result)
        return {
            "schema_version": "tableflow.processing.observation.v1",
            "source_state": "live",
            "workbook_revision": self.workbook_revision,
            "request_count": len(results),
            "read_complete": all(item.get("read_complete") is True for item in results),
            "results": results,
        }

    def write(self, sheet, address, matrix, *, formulas=False):
        address, matrix, formulas = prepare_write_matrix(address, matrix, formulas)
        rows, columns = len(matrix), len(matrix[0])
        target, _, _ = self._range(sheet, address)
        saved_formats = _capture_number_formats(target, rows, columns, self._safe_read_call)
        # Never retry a mutation whose completion is uncertain.
        self._begin_mutation()
        try:
            self._write_matrix(target, matrix, formulas=formulas)
        except Exception as exc:
            # Keep the original native rejection as a structured request fact.
            # Transport failures remain non-actionable; deterministic Excel
            # parameter/property rejections are safe to return to the model
            # for a bounded script repair.  The service will add request and
            # cleanup ownership facts around this exception.
            native = _native_exception_summary(exc)
            transport = bool(native.get("transport"))
            if native.get("resource_failure"):
                raise WorkbookProtocolError(
                    "native_write_resource_failure", "Excel reported an execution resource failure",
                    operation="write", phase="mutation", side_effects="unknown",
                    origin="unknown", model_actionable=None,
                    details={"address": address, "matrix_shape": [rows, columns],
                             "native_exception": native},
                ) from exc
            if not native.get("is_com_shaped") and not transport:
                # A Python exception raised by this adapter after mutation
                # began is not evidence that the model supplied a bad Excel
                # argument.  Keep it on the harness side so the event router
                # cannot spend a model repair turn on an implementation bug.
                raise WorkbookProtocolError(
                    "native_write_internal_error",
                    "The workbook adapter failed while applying the write",
                    operation="write",
                    phase="mutation",
                    side_effects="unknown",
                    origin="harness",
                    model_actionable=False,
                    details={
                        "address": address,
                        "matrix_shape": [rows, columns],
                        "formulas": bool(formulas),
                        "native_exception": native,
                    },
                ) from exc
            raise WorkbookProtocolError(
                "native_write_transport_failure" if transport else "native_write_rejected",
                (
                    "Excel/COM transport failed while writing the matrix"
                    if transport
                    else "Excel rejected the write matrix or formula payload"
                ),
                operation="write",
                phase="mutation",
                side_effects="unknown",
                origin="unknown" if transport else "model_program",
                model_actionable=None if transport else True,
                details={
                    "address": address,
                    "matrix_shape": [rows, columns],
                    "formulas": bool(formulas),
                    "matrix_position": None,
                    "formula_samples": [
                        str(value)[:240]
                        for row in matrix
                        for value in row
                        if isinstance(value, str) and value.startswith("=")
                    ][:8],
                    "native_exception": native,
                },
            ) from exc
        _restore_number_formats(saved_formats)
        self._record_mutation({'operation': 'write_formulas' if formulas else 'write_values',
                               'sheet': sheet, 'range': address, 'cells': rows * columns,
                               'rows': rows, 'columns': columns,
                               'formulas': bool(formulas)})

    @staticmethod
    def _write_matrix(target, matrix, *, formulas=False):
        """One batch assignment, with text identity independent of cell format.

        Value2 assignment still invokes Excel's input coercion. Formula's quote
        prefix encodes literal strings (including a literal leading quote);
        it is not part of the value. Only formulas=True plus '=' is executable.
        Numbers, booleans and null keep their types. The caller restores the
        destination formats because Excel may auto-format Formula assignments.
        """
        values = tuple(tuple("'" + value if isinstance(value, str)
            and not (formulas and value.startswith('=')) else value for value in row)
            for row in matrix)
        payload = values[0][0] if len(values) == len(values[0]) == 1 else values
        if formulas or any(isinstance(v, str) for row in matrix for v in row):
            target.Formula = payload
        else:
            target.Value2 = payload

    def edit_axis(self, sheet, axis, action, index, count=1):
        from .workbook_structure import validate_structure_plan
        from .excel_recalculation import _apply_structure_edits
        axis = normalize_enum(axis, 'axis', {'row', 'column'})
        action = normalize_enum(action, 'action', {'insert', 'delete'})
        index = require_integer(
            index,
            'index',
            minimum=1,
            maximum=1048576 if axis == 'row' else 16384,
        )
        count = require_integer(
            count,
            'count',
            minimum=1,
            maximum=(1048576 if axis == 'row' else 16384) - index + 1,
        )
        sheet = require_string(sheet, 'sheet')
        edit = {'sheet': sheet, 'axis': axis, 'action': action, 'index': index, 'count': count}
        validate_structure_plan({'workbook.xlsx': [edit]})
        self._begin_mutation()
        _apply_structure_edits(self._workbook, [edit], self._safe_read_call)
        self._record_mutation({'operation': 'edit_axis', **edit})
        self._replace_last_operation_result(self._structure_operation_result(edit))
