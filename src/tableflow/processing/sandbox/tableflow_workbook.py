"""Script-side client for the runner's private workbook service (JSON only)."""
import copy
import json
import os
import numbers
from pathlib import Path
import re
import threading
import time
import uuid


class WorkbookOperationError(RuntimeError):
    """Runtime-visible workbook error with structured service metadata."""

    def __init__(self, message, *, method='', request_id='', details=None):
        self.method = str(method or '')
        self.request_id = str(request_id or '')
        self.details = dict(details or {})
        super().__init__(str(message))

    def to_dict(self):
        return {
            'message': str(self),
            'method': self.method,
            'request_id': self.request_id,
            'details': dict(self.details),
        }


# Operation results are additive response metadata.  Keep the transport
# return value untouched for existing scripts while allowing the Workbook
# facade to expose the latest native live-state projection.  Thread-local
# storage avoids cross-talk if a caller performs independent reads in worker
# threads.
_CALL_STATE = threading.local()


def _clear_last_operation_result() -> None:
    _CALL_STATE.operation_result = None


def _take_last_operation_result():
    value = getattr(_CALL_STATE, "operation_result", None)
    _CALL_STATE.operation_result = None
    return value


def _safe_service_marker(value, *, fallback):
    """Return a compact marker safe to include in a generated traceback."""

    text = str(value or fallback)
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", text)[:120] or fallback


def _service_failure_marker(*, request_id, method, code):
    """Identify a response error observed by the generated-code client.

    The marker is intentionally small and contains no paths, parameters or
    credentials.  The owning runner uses it to correlate an uncaught client
    exception with the service event; a service state alone is insufficient
    because a later, unrelated script error can occur after a caught request
    failure.
    """

    return (
        "[tableflow_service_failure "
        f"request_id={_safe_service_marker(request_id, fallback='unknown')} "
        f"method={_safe_service_marker(method, fallback='unknown')} "
        f"code={_safe_service_marker(code, fallback='service_error')}]"
    )


def _json_scalar(value):
    if isinstance(value, os.PathLike): return os.fspath(value)
    if isinstance(value, numbers.Integral): return int(value)
    if isinstance(value, numbers.Real): return float(value)
    raise TypeError(f'Unsupported workbook parameter type: {type(value).__name__}')


def _service_state_facts(root):
    """Read bounded lifecycle evidence; never expose paths or internal hashes."""

    try:
        payload = json.loads((Path(root) / 'service-state.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    allowed = {
        'schema_version', 'stage', 'state', 'code', 'origin', 'side_effects',
        'recovery', 'model_actionable', 'active_request_id', 'active_method',
        'last_completed_request_id', 'last_completed_method', 'cause_evidence',
    }
    return {key: payload[key] for key in allowed if key in payload}


def _service_progress_marker(root, request_id):
    """Return private progress identity for the current request, if readable."""

    try:
        payload = json.loads((Path(root) / 'service-state.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    active = str(payload.get('active_request_id') or '')
    completed = str(payload.get('last_completed_request_id') or '')
    if request_id not in {active, completed}:
        return None
    return (
        active,
        completed,
        str(payload.get('stage') or ''),
        str(payload.get('updated_monotonic') or ''),
    )


def _call(method, **params):
    _clear_last_operation_result()
    folder = os.environ.get('DF_WORKBOOK_MAILBOX')
    if not folder:
        raise WorkbookOperationError(
            "Native workbook service is not active. In run_python edit/finish, put "
            "`import tableflow_workbook` directly in the submitted code before calling "
            "a saved script/helper; imports only inside helpers are not detected. "
            "Inspect mode cannot start this service. Standalone entry scripts need "
            "the same explicit import and the TableFlow SDK runner.",
            method=method,
            details={
                'code': 'workbook_runtime_unavailable',
                'phase': 'validation',
                'side_effects': 'none',
            },
        )
    root = Path(folder)
    identity = uuid.uuid4().hex
    request = root / (identity + '.request')
    temporary = root / (identity + '.tmp')
    envelope = {
        'request_id': identity,
        'method': method,
        'params': params,
    }
    try:
        encoded = json.dumps(envelope, allow_nan=False, default=_json_scalar)
    except (TypeError, ValueError, OverflowError) as exc:
        raise WorkbookOperationError(
            'Workbook request contains an unsupported or non-finite value',
            method=method,
            request_id=identity,
            details={
                'code': 'invalid_request_payload',
                'phase': 'validation',
                'side_effects': 'none',
                'reason': type(exc).__name__,
            },
        ) from exc
    try:
        temporary.write_text(encoded, encoding='utf-8')
        temporary.replace(request)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise WorkbookOperationError(
            'Workbook request could not be delivered to the private worker',
            method=method,
            request_id=identity,
            details={
                'code': 'request_delivery_failed',
                'phase': 'transport',
                'side_effects': 'none',
                'reason': type(exc).__name__,
            },
        ) from exc
    response = root / (identity + '.response')
    try:
        timeout = float(os.environ.get('DF_WORKBOOK_TIMEOUT', '180'))
    except (TypeError, ValueError):
        timeout = 180.0
    # This is an inactivity deadline, not a total request deadline.  A close
    # can legitimately perform candidate calculation, baseline calculation,
    # save, and publication in sequence.  Each service-state transition is
    # positive progress and earns a fresh bounded wait window.
    wait_window = max(1.0, timeout + 5.0)
    deadline = time.monotonic() + wait_window
    progress_marker = None
    while not response.exists():
        current_marker = _service_progress_marker(root, identity)
        if current_marker is not None and current_marker != progress_marker:
            progress_marker = current_marker
            deadline = time.monotonic() + wait_window
        fatal = root / 'fatal'
        if fatal.exists():
            message = fatal.read_text(encoding='utf-8')[:1200]
            state_facts = _service_state_facts(root)
            raise WorkbookOperationError(message, method=method, request_id=identity,
                                         details={
                                             'phase': state_facts.get('stage', 'lifecycle'),
                                             'side_effects': state_facts.get('side_effects', 'unknown'),
                                             'service_state': state_facts,
                                         })
        if time.monotonic() > deadline:
            state_facts = _service_state_facts(root)
            raise WorkbookOperationError(
                'Workbook operation timed out; do not blindly repeat a mutation',
                method=method,
                request_id=identity,
                details={
                    'code': 'operation_timeout',
                    'phase': state_facts.get('stage', 'transport'),
                    'side_effects': state_facts.get('side_effects', 'unknown'),
                    'service_state': state_facts,
                },
            )
        time.sleep(.05)
    try:
        payload = json.loads(response.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        response.unlink(missing_ok=True)
        state_facts = _service_state_facts(root)
        raise WorkbookOperationError(
            f'Workbook service returned an invalid response: {type(exc).__name__}',
            method=method,
            request_id=identity,
            details={
                'code': 'malformed_response', 'phase': 'transport',
                'side_effects': state_facts.get('side_effects', 'unknown'),
                'service_state': state_facts,
            },
        ) from exc
    response.unlink(missing_ok=True)
    if not isinstance(payload, dict) or type(payload.get('ok')) is not bool:
        raise WorkbookOperationError(
            'Workbook service returned an invalid response envelope',
            method=method,
            request_id=identity,
            details={'code': 'malformed_response', 'phase': 'transport', 'side_effects': 'unknown'},
        )
    # A stale response from another request must never be accepted as the
    # result of this operation.  The worker echoes both fields on success and
    # failure; mismatches are transport corruption, not a model-repair case.
    if payload.get('request_id') != identity or payload.get('method') != method:
        raise WorkbookOperationError(
            'Workbook service returned a response for a different request',
            method=method,
            request_id=identity,
            details={
                'code': 'response_identity_mismatch',
                'phase': 'transport',
                'side_effects': 'unknown',
                'expected_request_id': identity,
                'actual_request_id': payload.get('request_id'),
                'expected_method': method,
                'actual_method': payload.get('method'),
            },
        )
    if not payload['ok']:
        details = payload.get('error_details') if isinstance(payload.get('error_details'), dict) else {}
        error_code = details.get('code') or 'service_operation_failed'
        marker = _service_failure_marker(
            request_id=identity,
            method=method,
            code=error_code,
        )
        # The marker is the only process-visible causality signal.  It lets
        # the owning runner distinguish an uncaught service response error
        # from a later unrelated Python exception; the full details remain in
        # the structured exception and private service state.
        details = {
            **details,
            'service_failure_marker': {
                'request_id': identity,
                'method': method,
                'code': str(error_code),
            },
        }
        raise WorkbookOperationError(
            f"{str(payload.get('error') or 'Workbook operation failed')} {marker}",
            method=method,
            request_id=str(payload.get('request_id') or identity),
            details=details,
        )
    operation_result = payload.get('operation_result')
    if isinstance(operation_result, dict):
        _CALL_STATE.operation_result = operation_result
    return payload.get('result')


class Workbook:
    def __init__(self, input_name, output_name, *, commit=True):
        if type(commit) is not bool:
            raise WorkbookOperationError('commit must be a boolean',method='open',
                details={'code':'invalid_boolean','phase':'validation','side_effects':'none'})
        self._commit_on_success = commit
        self.input_name, self.output_name = input_name, output_name
        self.output_path = None
        self.receipt = None
        self.last_operation_result = None
        self.operation_results = []
        self.cleanup_error = None
        self._closed = False

    def _invoke(self, method, **params):
        """One IPC call; return the operation's actual state for composition.

        The wire ABI is unchanged. Read calls keep their original responses;
        successful mutations expose the already-returned operation metadata,
        without an extra scan or model round trip. Old dict fields remain as
        compatibility keys. History is isolated from caller-side mutation.
        """

        _clear_last_operation_result()
        result = _call(method, **params)
        operation_result = _take_last_operation_result()
        self.last_operation_result = copy.deepcopy(operation_result)
        if isinstance(operation_result, dict):
            self.operation_results.append(copy.deepcopy(operation_result))
            if method == 'add_sheet':
                return operation_result['sheet']
            if isinstance(result, dict):
                return {**result, **copy.deepcopy(operation_result)}
            return copy.deepcopy(operation_result)
        return result

    def __enter__(self):
        try:
            opened = _call('open', input_name=self.input_name, output_name=self.output_name)
            if not isinstance(opened, dict) or not isinstance(opened.get('output_path'), str):
                raise WorkbookOperationError(
                    'Workbook service returned an invalid open result',
                    method='open',
                    details={
                        'code': 'invalid_open_result',
                        'phase': 'lifecycle',
                        'side_effects': 'unknown',
                    },
                )
            self.output_path = Path(opened['output_path'])
            return self
        except BaseException as primary:
            # A successful worker-side open followed by a malformed response
            # must still release the private workbook.  A confirmed pure
            # validation rejection did not open anything, so avoid creating a
            # misleading second close failure for that path.
            details = getattr(primary, 'details', {})
            side_effects = details.get('side_effects') if isinstance(details, dict) else None
            may_have_opened = not (
                isinstance(primary, WorkbookOperationError)
                and side_effects == 'none'
            )
            if may_have_opened:
                try:
                    _call('close', commit=False)
                except BaseException as cleanup:
                    self.cleanup_error = cleanup
                    if hasattr(primary, 'add_note'):
                        primary.add_note(
                            'Workbook cleanup failed after an open error: '
                            f'{type(cleanup).__name__}: {cleanup}'
                        )
            self._closed = True
            raise

    def __exit__(self, kind, value, traceback):
        if self._closed:
            return False
        if kind is not None:
            # Preserve the script's primary exception.  A failed rollback or
            # close is valuable audit evidence, but must not make a real
            # script error look like a close error.
            try:
                self.receipt = _call('close', commit=False)
            except BaseException as cleanup:
                self.cleanup_error = cleanup
                if value is not None and hasattr(value, 'add_note'):
                    value.add_note(
                        'Workbook cleanup failed after the primary exception: '
                        f'{type(cleanup).__name__}: {cleanup}'
                    )
            finally:
                self._closed = True
            return False
        try:
            self.receipt = _call('close', commit=self._commit_on_success)
        finally:
            self._closed = True
        return False

    def read(self, sheet, address, *, formulas=False):
        """Return a 2-D matrix: Value2 (dates are serials), or formulas/constants."""
        return self._invoke('read', sheet=sheet, address=address, formulas=formulas)

    def read_facts(self, sheet, address, *, calculate=True, include_style=False, fields=None):
        """Return a dict; ['cells'] is a FLAT row-major list of cell dicts.

        Coordinates use cell['cell'] (e.g. 'I2'), not 'row' or 'address'.
        Read by coordinate: {c['cell']: c['value'] for c in facts['cells']}.
        Each cell also has formula, number_format and storage.date_system.
        Value2 dates remain numeric Excel serials, never Python datetime objects.
        ``calculate=False`` reads formula/value/format facts without waiting
        for a workbook recalculation.  ``include_style=True`` adds optional
        native style identity; omitted arguments preserve the legacy request
        envelope exactly.  ``fields`` is an optional projection of the
        returned cell facts (value, formula, calculation, format, style); it
        is applied after one coherent read and does not change recalculation
        or workbook revision behavior.  Context, dependency and reference
        facts are obtained through the observation query tools instead.
        """
        params = {'sheet': sheet, 'address': address}
        if calculate is not True:
            params['calculate'] = calculate
        if include_style is not False:
            params['include_style'] = include_style
        if fields is not None:
            params['fields'] = fields
        return self._invoke('read_facts', **params)

    def write(self, sheet, address, matrix, *, formulas=False):
        """Write contents, preserving destination number formats.

        formulas=True accepts mixed formulas/constants. Use format() explicitly
        for a requested change of numeric/date/percentage display.
        """
        return self._invoke('write', sheet=sheet, address=address, matrix=matrix, formulas=formulas)

    def edit_axis(self, sheet, axis, action, index, count=1):
        return self._invoke('edit_axis', sheet=sheet, axis=axis, action=action, index=index, count=count)

    def sheets(self): return self._invoke('sheets')
    def add_sheet(self, name, position, copy_from=None):
        """Create a sheet; return its actual name, usable by other methods.

        name = w.add_sheet('New', 0); w.write(name, 'A1', [[1]]).
        Use sheets() for the whole directory. Details remain in last_operation_result.
        Workbook is an IPC facade, not an openpyxl Workbook or COM object.
        """
        return self._invoke('add_sheet', name=name, position=position, copy_from=copy_from)
    def copy_range(self, sheet, address, to_sheet, to_address, mode='all'):
        """Values/formulas preserve target formats; all/formats copy source formats."""
        return self._invoke('copy_range', sheet=sheet, address=address, to_sheet=to_sheet, to_address=to_address, mode=mode)
    def pivot(self, sheet, name, **parameters):
        """Return native result_ranges and partition status; no caption guessing.

        data excludes totals only when range_partition_status is complete.
        data_row_labels/data_column_labels align to regular visible lines;
        they may contain multiple ranges or multiple label fields.
        """
        return self._invoke('pivot', sheet=sheet, name=name, **parameters)
    def chart(self, sheet, name, kind, series, **parameters):
        """Create a native chart; update_chart accepts the same options.

        data_labels: bool, or dict with enabled, series (one-based indices;
        omitted=all), show_value/show_category_name/show_series_name/
        show_percentage (pie only)/show_legend_key (bool), number_format,
        separator, position (above/below/best_fit/center/inside_base/inside_end/
        left/outside_end/right; supported positions depend on chart type).
        Omitted label properties remain unchanged; enabled=False removes labels.

        trendlines: list of {series: one-based index, type: linear/logarithmic/
        power/exponential/polynomial/moving_average}. Polynomial needs order
        2..6; moving_average needs period>=2 and below point count. Optional
        forward/backward>=0, intercept (linear/polynomial/exponential), name,
        display_equation/display_r_squared bool (not moving averages).
        Replaces trends ONLY on addressed series; [] clears all; omission
        preserves all. Stacked/pie charts do not support trendlines.

        subtype: column/bar clustered/stacked/percent_stacked; line/area
        standard/stacked/percent_stacked; scatter markers/lines/lines_no_markers/
        smooth/smooth_no_markers; pie standard. Omitted subtype preserves the
        legacy default. Do not combine a subtype with contradictory marker or
        smooth options. For 2-D column/line/area combinations, series_options
        is a list of {series: one-based index, kind?: column/line/area,
        axis_group?: primary/secondary}. Only supplied series properties change.
        secondary_y_title and secondary_y_axis configure an explicitly created
        or existing secondary value axis; axis options match y_axis.
        Native 3-D, scatter/pie/bar combinations are not supported.
        """
        return self._invoke('chart', sheet=sheet, name=name, kind=kind, series=series, **parameters)
    def update_chart(self, sheet, name, **parameters):
        """Change only supplied properties of an existing chart; series replaces all series."""
        return self._invoke('update_chart', sheet=sheet, name=name, **parameters)
    def chart_info(self, sheet, name, *, series_properties=False):
        """Read actual chart/legend/axis/series properties in this native session."""
        parameters = {} if series_properties is False else {'series_properties': series_properties}
        return self._invoke('chart_info', sheet=sheet, name=name, **parameters)
    def format_info(self, sheet, address):
        """Read bounded per-cell static formats and intersecting conditional rules."""
        return self._invoke('format_info', sheet=sheet, address=address)
    def format(self, sheet, address, **parameters): return self._invoke('format', sheet=sheet, address=address, **parameters)
    def objects(self, sheet): return self._invoke('objects', sheet=sheet)
    def filter(self, sheet, address, field, criteria=None, *, operator=None, criteria2=None):
        return self._invoke('filter', sheet=sheet, address=address, field=field, criteria=criteria,
                     operator=operator, criteria2=criteria2)
    def observe(self, requests):
        """Batch live observations without recalculation or revision changes.

        Each request is a small ``cells``/``ranges``/``objects`` dictionary.
        Invalid items are returned as per-item facts by the worker; the
        response remains the selected observation facts. Mutating calls return
        native operation state directly, also retained in last_operation_result.
        """
        return self._invoke('observe', requests=requests)


def open_workbook(input_name, output_name, *, commit=True):
    """Save a clean context by default; commit=False closes without publication.

    The owned private workbook and read/calculation behavior are unchanged.
    Exception exits still close with commit=False under either setting.
    """
    return Workbook(input_name, output_name,commit=commit)
