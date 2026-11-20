"""One owner for workspace execution, exact observations and explicit delivery."""
from __future__ import annotations

import asyncio
import ast
import csv
import copy as copying
import hashlib
import inspect
import json
import os
import re
import queue
import subprocess
from pathlib import Path
import shutil
import sys
import threading
import time
import traceback
import uuid
import zipfile
from xml.etree import ElementTree

from openpyxl import load_workbook

from ..sandbox.python_runner import run_workspace_python
from .ooxml_preflight import OOXML_SUFFIXES, stage_public_input, validate_workbook_package
from .workbook_contract import WORKBOOK_PARAMETER_CONTRACTS, WorkbookProtocolError


STDOUT_WINDOW_CHARS = 10_000
STDERR_WINDOW_CHARS = 3_500
# JSON envelopes and escaped Unicode may exceed the plain-text window. Named
# tools already own their bounds; controller history also preserves full JSON.
MAX_OBSERVATION_CHARS = 6 * (STDOUT_WINDOW_CHARS + STDERR_WINDOW_CHARS) + 8_192
# Only methods whose shared implementation does not mutate the workbook.
# read_facts can calculate, observe delegates queries, and calculate saves caches;
# those must not be inferred read-only from their names.
NATIVE_READ_ONLY_METHODS = frozenset({'read', 'sheets', 'chart_info', 'objects', 'format_info'})
NATIVE_SAVED_READ_METHODS = frozenset({'read', 'sheets'})

# Optional bridge readback; no implicit global scan or submission gate.
# The same declaration is projected into the provider and validates admission.
CALCULATION_CHECK_SCHEMA = {'type': 'object', 'additionalProperties': False,
    'properties': {
        'focus_cells': {'type': 'array',
                        'items': {'type': 'string'}, 'description': 'Requested Sheet!A1 cells or Sheet!A1:B2 rectangles after calculation; large scopes return immutable pages without another calculation.'},
        'baseline': {'type': 'string', 'description': 'Existing workspace workbook for advisory new-cycle comparison.'}}}

# A value snapshot is not a precise-query request. Only explicit saved output
# rectangles are accepted; the same declaration drives admission and providers.
READBACK_SCHEMA = {'type': 'array', 'maxItems': 8, 'items': {
    'type': 'object', 'additionalProperties': False, 'required': ['path','sheet','address'],
    'properties': {**{key: {'type':'string','minLength':1} for key in ('path','sheet','address')},
        'baseline': {'type':'string','minLength':1,
            'description':'Optional before-workbook: add formula/label/source evidence, at most 32 selected cells per call.'}}}}
_READBACK_MAX_CELLS = 262_144
_READBACK_MAX_BYTES = 16_000_000


class WorkspaceRequestError(ValueError):
    """An explicitly checked request, not an arbitrary implementation exception."""


class WorkspacePolicyError(PermissionError):
    """An observed workspace violation, not an operating-system access denial."""


class WorkspacePythonSyntaxError(SyntaxError):
    """Syntax failure from the explicitly parsed model program."""


def _reader_worker(root, private):
    """Own existing SDK handlers in a persistent, killable process; no new reader ABI."""
    from .candidate_probe import CandidateProbeSession
    from ..tools.processing_tools import build_processing_mcp_server
    protocol = sys.stdout
    sys.stdout = sys.stderr  # Library prints belong in private diagnostics.
    session = CandidateProbeSession(workspace_root=Path(root),
        probe_root=Path(private) / 'observations', excel_recalculation_mode='off')
    tools = {tool.name: tool for tool in build_processing_mcp_server(
        Path(root), candidate_probe_session=session, as_tool_definitions=True)}
    loop = asyncio.new_event_loop()
    directory = Path(private) / 'reader-ipc'
    try:
        for line in sys.stdin:
            identity = line.strip()
            if identity == 'close':
                break
            if not re.fullmatch(r'[0-9a-f]{32}', identity):
                raise RuntimeError('Invalid private reader request identity')
            request = json.loads((directory / (identity + '.request.json')).read_text(encoding='utf8'))
            try:
                response = loop.run_until_complete(tools[request['name']].handler(request['arguments']))
                packet = {'response': response}
            except Exception as exc:
                packet = {'worker_error': {'type': type(exc).__name__, 'message': str(exc),
                    'traceback': traceback.format_exc()}}
            target = directory / (identity + '.response.json')
            temporary = target.with_suffix('.tmp')
            temporary.write_text(json.dumps(packet, ensure_ascii=False, allow_nan=False), encoding='utf8')
            temporary.replace(target)
            protocol.write(identity + '\n'); protocol.flush()
    finally:
        loop.close()


def capture_window(path, *, tail=False):
    """Return a bounded, Unicode-safe window without changing line endings."""
    limit = STDERR_WINDOW_CHARS if tail else STDOUT_WINDOW_CHARS
    size = path.stat().st_size if path.exists() else 0
    if not path.exists():
        return '', size, False, 0
    with path.open(encoding='utf-8', errors='replace', newline='') as stream:
        if not tail:
            text = stream.read(limit)
            return text, size, bool(stream.read(1)), 0
        text, total = '', 0
        for chunk in iter(lambda: stream.read(8192), ''):
            total += len(chunk)
            text = (text + chunk)[-limit:]
        return text, size, total > limit, total - len(text)


def saved_text_summary(path, tail_chars=STDOUT_WINDOW_CHARS // 2):
    """Bounded-memory Unicode length and tail of a persisted capture."""
    total, tail = 0, ''
    with path.open(encoding='utf8', errors='replace', newline='') as stream:
        for chunk in iter(lambda: stream.read(8192), ''):
            total += len(chunk)
            tail = (tail + chunk)[-tail_chars:]
    return total, tail


def saved_literal_positions(path, literal, offset, maximum=33):
    """Scan saved text, retaining only chunk overlap and bounded hit offsets."""
    positions, overlap, total, next_allowed = [], '', 0, offset
    with path.open(encoding='utf8', errors='replace', newline='') as stream:
        for chunk in iter(lambda: stream.read(8192), ''):
            buffer = overlap + chunk
            base = total - len(overlap)
            start = max(0, next_allowed - base)
            while len(positions) < maximum:
                index = buffer.find(literal, start)
                if index < 0:
                    break
                absolute = base + index
                positions.append(absolute)
                next_allowed = absolute + len(literal)
                start = next_allowed - base
            total += len(chunk)
            overlap = buffer[-(len(literal) - 1):] if len(literal) > 1 else ''
    return positions, total


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def error(code, message, *, origin='request', actionable=True, path=None, **extra):
    payload = {'status': 'blocked' if origin in {'harness', 'infrastructure'} else 'rejected',
               'error': {'code': code, 'origin': origin, 'message': str(message),
                         'model_actionable': actionable, **extra}}
    if path is not None:
        payload['error']['path'] = str(path)
    return payload


def compact_native_preflight_details(details):
    """Group exactly equal failures, preserving every index and distinct fact.

    Only a renderer: admission and private evidence retain the full errors.
    Unknown encodings/collisions/non-JSON data fall back without data loss.
    """
    if not isinstance(details, dict) or details.get('execution_started') is not False:
        return details
    errors = details.get('errors')
    reserved = {'errors_encoding', 'error_count', 'diagnostic_cursor'}
    if not isinstance(errors, list) or len(errors) < 2 or reserved & details.keys():
        return details
    if any(not isinstance(item, dict) or 'operation_index' not in item
           or 'operation_indices' in item for item in errors):
        return details
    def canonical(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    try:
        buckets = {}
        for item in errors:
            common = {key: value for key, value in item.items() if key != 'operation_index'}
            buckets.setdefault(canonical(common), []).append(item)
        if len(buckets) == len(errors):
            return details
        grouped = []
        for members in buckets.values():
            row = dict(members[0])
            if len(members) > 1:
                row['operation_indices'] = [member['operation_index'] for member in members]
            grouped.append(row)
        compact = dict(details, errors=grouped, error_count=len(errors),
            errors_encoding='identical_errors_grouped_v1: operation_indices lists all failed operations; none executed')
        # Remove only aliases of the first error's help/details. The first
        # index and execution boundary remain explicit in the envelope.
        first = errors[0]
        aliases = dict(first.get('details') or {})
        if 'help' in first:
            aliases['help'] = first['help']
        for key, value in aliases.items():
            if key not in {'execution_started', 'operation_index', 'errors'} and key in compact:
                if canonical(compact[key]) == canonical(value):
                    compact.pop(key)
        return compact if len(canonical(compact).encode('utf8')) < len(canonical(details).encode('utf8')) else details
    except (TypeError, ValueError):
        return details


class WorkspaceOwner:
    def __init__(self, task, run_dir, *, execution_timeout=600, deadline=None, native_enabled=False, precise_queries=False,
                 label_locator=False, named_scripts=False, formula_patterns=True):
        if type(precise_queries) is not bool:
            raise ValueError('precise_queries must be a boolean')
        self.precise_queries = precise_queries
        for name, value in (('label_locator', label_locator), ('named_scripts', named_scripts),
                            ('formula_patterns', formula_patterns)):
            if type(value) is not bool:
                raise ValueError(name+' must be a boolean')
        self.label_locator = label_locator
        self.named_scripts = named_scripts
        self.formula_patterns = formula_patterns
        self.hidden_native_methods = {'open', 'close'} | (set() if precise_queries else {'read_facts', 'observe'})
        self.task, self.run_dir = task, Path(run_dir).resolve()
        self.root, self.private = self.run_dir / 'workspace', self.run_dir / 'private'
        self.run_dir.mkdir(parents=True, exist_ok=False)
        for path in (self.root / 'input', self.root / 'work', self.root / 'output', self.private):
            path.mkdir(parents=True)
        self.deadline, self.execution_timeout = deadline, execution_timeout
        self.events, self.submission = [], None
        self.inputs, self.originals = {}, {}
        self._lock = threading.RLock()
        # Shell submit runs on the request-owner thread while dispatch holds the
        # execution lock. A distinct seal lock avoids deadlock and duplicate seals.
        self._submission_lock = threading.RLock()
        self._reader_process, self._reader_queue, self._reader_log = None, None, None
        self._logs = {}
        self._public_versions = {}
        self._calculations = {}
        self._calculation_reports = {}
        self._candidates = {}
        self._native_verification = 'not_started'
        self._task_excel_host = None
        for index, source in enumerate(task.input_paths):
            source = Path(source).resolve()
            if not source.is_file():
                raise WorkspaceRequestError('Input must be an existing file: ' + str(source))
            name = source.name
            if name.casefold() in {p.name.casefold() for p in self.inputs.values()}:
                name = f'{index}_{name}'
            target = self.root / 'input' / name
            stage_public_input(source, target)
            self.inputs[target.relative_to(self.root).as_posix()] = target
            self.originals[str(source)] = digest(source)
        self.input_hashes = {name: digest(path) for name, path in self.inputs.items()}
        self.preserve_targets = []
        caller = task.workbook_task_contract.get('task_contract', task.workbook_task_contract)
        if 'preserve_targets' in caller:
            if not isinstance(caller['preserve_targets'], list):
                raise WorkspaceRequestError('Caller preserve_targets must be an array')
            from .candidate_probe import _ground_declared_preserve_ranges_detailed
            self.preserve_targets, issues = _ground_declared_preserve_ranges_detailed(self.root / 'input', caller)
            if issues:
                raise WorkspaceRequestError('Caller preservation constraints could not be bound: ' + ';'.join(issues))
        self.output_bindings = caller.get('output_bindings', {})
        if not isinstance(self.output_bindings, dict):
            raise WorkspaceRequestError('Caller output_bindings must map input basenames to output basenames')
        self.native_available = False
        native_policy = os.getenv('DF_PROCESSING_SDK_SWE_NATIVE')
        permitted = native_enabled if native_policy is None else native_policy.casefold() in {'1','true','yes','on'}
        if permitted:
            from .excel_recalculation import find_microsoft_excel
            self.native_available = os.name == 'nt' and find_microsoft_excel() is not None
        if self.native_available and os.getenv('TABLEFLOW_EXCEL_TASK_REUSE', '1').strip().casefold() not in {'0','false','off','no'}:
            from .excel_recalculation import TaskExcelHost
            self._task_excel_host = TaskExcelHost(self.private / 'excel-host')
        from .swe_shell import WorkspaceShell
        self.shell = WorkspaceShell(self)
        from .public_profile import lightweight_workspace_profile
        self.profile = lightweight_workspace_profile(self.inputs, self.input_hashes, task.data_profiling)
        if self.shell.kind in {'docker', 'podman'}:
            # Both ordinary Python and Shell must use this same verified image.
            try:
                self.shell._container()
            except Exception:
                self.shell.close()
                raise

    def path(self, value, *, exists=True, area=None):
        if not isinstance(value, str) or not value.strip():
            raise WorkspaceRequestError('A nonempty workspace path is required')
        if value.startswith('/workspace/'):
            if self.shell.kind not in {'docker', 'podman'}:
                raise WorkspaceRequestError('Container paths require a configured container')
            value = value[len('/workspace/'):]
        raw = Path(value)
        path = raw if raw.is_absolute() else self.root / raw
        for node in (path, *path.parents):
            if node.is_symlink() or getattr(node, 'is_junction', lambda: False)():
                raise WorkspaceRequestError('Workspace links are not permitted')
        result = path.resolve()
        areas = (area,) if isinstance(area, str) else tuple(area) if area else ()
        boundaries = [self.root / name for name in areas] if areas else [self.root]
        if not any(result.is_relative_to(boundary) for boundary in boundaries):
            scope = ', '.join(name+'/' for name in areas) if areas else 'this task workspace'
            raise WorkspaceRequestError(f'Path {value!r} is outside authorized areas: {scope}')
        if exists and not result.is_file():
            raise WorkspaceRequestError('Requested file does not exist: ' + value)
        return result

    def capabilities(self):
        isolated = self.shell.kind in {'docker', 'podman'}
        return {'python': {'interpreter': 'python', 'os_isolation': isolated},
                'shell': self.shell.capabilities(),
                'native_excel': {'registered': self.native_available,
                    'availability': 'enabled_on_demand' if self.native_available else 'unavailable',
                    'verification': self._native_verification,
                    'usage': ('Use table_native directly; it starts owned Microsoft Excel on demand. Signatures: table_help(topic="native", name=method).'
                              if self.native_available else 'Native backend is disabled or absent; ordinary Python remains available.')},
                'workspace': {'input': 'input/', 'writable': ['work/', 'output/'], 'cwd': '.'},
                'persistent_state': 'files; Python processes and shell variables are fresh per call'}

    def model_view(self, value):
        """Public runtime path labels, not a security boundary or a fact rewrite.

        Keep the raw receipt/log in private evidence. Alias known runtime prefixes
        only at the provider boundary, including continuation windows. Exact
        spreadsheet literals/formulas/preview matrices are never path-rewritten.
        Raw character offsets still refer to the saved original log.
        """
        prefixes = [(self.root, '.'), (self.private, '[runtime]'),
                    (Path(__file__).resolve().parents[1], '[runtime]'),
                    (Path(sys.executable).resolve().parent, '[python]'),
                    (Path(sys.prefix), '[python]'), (Path(sys.base_prefix), '[python]')]
        for prior in getattr(self,'_restored_workspaces',[]):
            prefixes.extend(((Path(prior),'.'),(Path(prior).parent/'private','[runtime]')))
        cwd = Path.cwd().resolve()
        if cwd != self.root and not cwd.is_relative_to(self.root):
            prefixes.append((cwd, '[host]'))
        for source in self.originals:
            prefixes.append((Path(source).resolve().parent, '[input-source]'))
        variants = set()
        for path, label in prefixes:
            text = str(path).rstrip('/\\')
            if len(text) > 3:
                variants.update((form, label) for form in {text, text.replace('\\', '/'), text.replace('/', '\\')})
        patterns = [(re.compile(re.escape(prefix) + r'(?=[/\\\s\"\'\):,]|$)', re.IGNORECASE if os.name == 'nt' else 0), label)
                    for prefix, label in sorted(variants, key=lambda x: -len(x[0]))]
        facts = {'value', 'values', 'formula', 'display', 'raw_value', 'preview', 'value_rows',
                 'formula_rows', 'format_rows', 'number_format_rows', 'number_format'}
        include_axes=True
        def save_diagnostic(payload):
            raw=json.dumps(payload,ensure_ascii=False,default=str)
            identity='log_'+hashlib.sha256(raw.encode()).hexdigest()[:16]
            try:
                folder=self.private/'diagnostics';folder.mkdir(exist_ok=True)
                path=folder/(identity+'.json')
                if not path.exists():path.write_text(raw,encoding='utf8')
            except OSError:return None
            self._logs[identity]=path
            return identity+':0'
        def diagnostic_alerts(payload, path=''):
            # Executor events are protocol, not spreadsheet data. A nominally
            # successful process may still report cleanup/capture warnings.
            alerts=[]
            if isinstance(payload,dict):
                for key,child in payload.items():
                    pointer=path+'/'+str(key).replace('~','~0').replace('/','~1')
                    if (key in {'warning','warnings','error','errors'} and child) or (key=='capture_complete' and child is False):
                        alerts.append({'path':pointer,'value':child})
                    else:alerts.extend(diagnostic_alerts(child,pointer))
            elif isinstance(payload,list):
                for i,child in enumerate(payload):alerts.extend(diagnostic_alerts(child,path+'/'+str(i)))
            return alerts
        def public_identity(node):
            # Called only on protocol dictionaries, never on cell matrices,
            # formula/value payloads or printed text. Hashes are for the host's
            # integrity checks; the model needs stable version equality only.
            fingerprint = node.get('workbook_sha256')
            if isinstance(fingerprint, str) and re.fullmatch(r'[0-9a-f]{64}', fingerprint):
                versions = getattr(self, '_public_versions', None)
                if versions is None:
                    self._public_versions = versions = {}
                version = versions.setdefault(fingerprint, 'workbook_v' + str(len(versions) + 1))
                if 'workbook_version' not in node or node['workbook_version'] == version:
                    node = dict(node, workbook_version=version)
                    node.pop('workbook_sha256')
            if isinstance(node.get('handle'), str) and node['handle'].startswith('log_'):
                node = dict(node)
                for key in ('snapshot_sha256', 'sha256'):
                    if isinstance(node.get(key), str) and re.fullmatch(r'[0-9a-f]{64}', node[key]):
                        node.pop(key)
            return node

        def calculation_failure_view(report):
            """Keep failure and workbook facts; retain host telemetry at a cursor."""
            if (not isinstance(report, dict) or report.get('engine') != 'microsoft_excel'
                or report.get('status') not in {'failed', 'unavailable', 'blocked', 'timeout'}
                or any(key in report for key in ('details_cursor', 'diagnostic_cursor', 'diagnostic_alerts'))):
                return report
            telemetry = {'startup_method', 'engine_identity', 'isolation', 'queue_wait_seconds',
                         'com_retry_events', 'stage_timings', 'last_stage',
                         'copy_recovery_attempts', 'copy_recovery_events'}
            reported_items = report.get('items')
            primary_item_failure = isinstance(reported_items, list) and any(
                isinstance(item, dict) and item.get('error') for item in reported_items)
            if not (report.get('error') or report.get('failures') or report.get('lifecycle_failures')
                    or primary_item_failure):
                # Recovery history may be the only description of a failure.
                telemetry -= {'copy_recovery_attempts', 'copy_recovery_events',
                              'com_retry_events', 'stage_timings', 'last_stage'}
            cleanup = report.get('cleanup')
            if not telemetry.intersection(report) and not (
                isinstance(cleanup, dict) and 'terminated_owned_excel_pids' in cleanup):
                return report
            cursor = save_diagnostic(report)
            if cursor is None:
                return report
            result = dict(report)
            alerts = []
            for key in telemetry:
                if key in result:
                    alerts.extend(diagnostic_alerts(result.pop(key), '/' + key))
            if isinstance(cleanup, dict):
                result['cleanup'] = {k: v for k, v in cleanup.items()
                                     if k != 'terminated_owned_excel_pids'}
            for key in ('failures', 'lifecycle_failures', 'items'):
                if not isinstance(result.get(key), list):
                    continue
                result[key] = [
                    {k: v for k, v in item.items()
                     if k not in {'worker_returncode', 'terminated_owned_excel_pids', 'elapsed_seconds'}
                     and not (k == 'recovery_kind' and v is None)}
                    if isinstance(item, dict) and item.get('error') and item.get('stage')
                    else item for item in result[key]]
            failures = result.get('failures')
            if isinstance(failures, list) and failures:
                if result.get('lifecycle_failures') == failures:
                    result.pop('lifecycle_failures')
                items = result.get('items')
                if (isinstance(items, list) and items and
                    all(isinstance(item, dict) and item.get('ok') is False for item in items)
                    and [{k: v for k, v in item.items() if k != 'ok'} for item in items] == failures):
                    result.pop('items')
            if alerts:
                # Alert paths refer to the full report kept at this cursor.
                result['diagnostic_alerts'] = [*result.get('diagnostic_alerts', []), *alerts]
            result['details_cursor'] = cursor
            return result

        def project(node, *, raw_matrices=False):
            if isinstance(node, str):
                for pattern, label in patterns:
                    node = pattern.sub(lambda _: label, node)
                return node
            if isinstance(node, dict):
                if node.get('encoding') in {'cell_styles_v1', 'style_regions_v1'}:
                    return public_identity(copying.deepcopy(node))
                node = dict(node)
                successful = False
                calculated_success = False
                raw_matrices = raw_matrices or node.get('read_encoding') == 'raw'
                # Raw evidence is recorded before this boundary. Reuse the
                # existing log continuation instead of adding a diagnostic API.
                if isinstance(node.get('execution'), dict):
                    execution = dict(node['execution'])
                    event = execution.get('event')
                    successful = (execution.get('ok') is True and not node.get('error')
                        and node.get('status') not in {'blocked','rejected','failed','unavailable'}
                        and ('returncode' not in execution or
                             type(execution['returncode']) is int and execution['returncode']==0)
                        and (not isinstance(event,dict) or event.get('state') not in {'failed','interrupted'}))
                    if successful and isinstance(event, dict) and event and not execution.get('diagnostic_cursor'):
                        cursor=save_diagnostic(event)
                        if cursor is None:
                            # Presentation must not turn an executed operation
                            # into a failure, or discard evidence not persisted.
                            execution['diagnostic_unavailable'] = 'Private diagnostic persistence failed; full event remains inline.'
                        else:
                            alerts=diagnostic_alerts(event)
                            if alerts:
                                execution['diagnostic_cursor'] = cursor
                                execution['diagnostic_alerts']=alerts
                            execution.pop('event')
                    if successful:
                        # Only proved-success protocol constants/empty output.
                        # Never trim warnings, continuation or side-effect facts.
                        execution.pop('returncode',None)
                        for key in ('stdout','stderr'):
                            if execution.get(key)=='' and type(execution[key]) is str:execution.pop(key)
                        for key in ('stdout_truncated','stderr_truncated'):
                            if execution.get(key) is False:execution.pop(key)
                        if execution.get('event')=={}:execution.pop('event')
                    # A native receipt already has an explicit top-level status,
                    # commit state, path and ordered operation results.  In that
                    # exact case ``execution: {ok:true}`` adds no fact.  Python
                    # receipts have no equivalent top-level success state and
                    # therefore retain the small execution marker.
                    if successful and node.get('status')=='ok' and execution=={'ok':True}:
                        node.pop('execution',None)
                    else:
                        node['execution'] = execution
                # Calculation reports have a second operational envelope.
                # Keep semantic items, warnings and all unknown fields; only
                # move named startup/cleanup/timing diagnostics after confirmed
                # successful calculation AND cleanup. Failure reports stay full.
                calculation=node.get('calculation')
                if (node.get('status')=='ok' and isinstance(node.get('path'),str)
                    and isinstance(calculation,dict) and calculation.get('status')=='available'
                    and calculation.get('engine')=='microsoft_excel'
                    and type(calculation.get('processed')) is int and calculation['processed']==1
                    and calculation.get('failures')==[] and calculation.get('lifecycle_failures')==[]
                    and isinstance(calculation.get('cleanup'),dict) and calculation['cleanup'].get('confirmed') is True):
                    calculated_success=True
                    # Reserved-field collision is an unknown encoding: retain
                    # the full report rather than overwrite or reinterpret it.
                    cursor=None if 'diagnostic_alerts' in calculation else save_diagnostic(calculation)
                    if cursor:
                        calculation=dict(calculation)
                        if calculation.pop('copy_recovery_events', None):
                            # Recovery succeeded: do not present old failures
                            # as new work for the model. Full history is at cursor.
                            calculation['infrastructure_recovered'] = True
                        calculation.pop('copy_recovery_attempts', None)
                        alerts=[]
                        for key in ('startup_method','engine_identity','queue_wait_seconds','isolation',
                                    'com_retry_count','com_retry_events','cleanup','last_stage','stage_timings'):
                            if key in calculation:
                                alerts.extend(diagnostic_alerts(calculation[key], '/'+key))
                            calculation.pop(key,None)
                        if isinstance(calculation.get('items'),list):
                            calculation['items']=copying.deepcopy(calculation['items'])
                            for index,item in enumerate(calculation['items']):
                                if isinstance(item,dict) and isinstance(item.get('calculation'),dict):
                                    # Keep the final calculation state and iteration/
                                    # circular-reference semantics, not polling/timing logs.
                                    for key in ('calculation_seconds','calculation_states'):
                                        if key in item['calculation']:
                                            alerts.extend(diagnostic_alerts(item['calculation'][key],
                                                f'/items/{index}/calculation/{key}'))
                                        item['calculation'].pop(key,None)
                                    details=item['calculation']
                                    # These values are already prerequisites for
                                    # the parent ``available`` success state.  The
                                    # immutable full report remains at cursor.
                                    if (details.get('calculation_method')=='automatic'
                                        and details.get('effective_calculation_method')=='automatic'):
                                        details.pop('calculation_method',None)
                                        details.pop('effective_calculation_method',None)
                                    if (details.get('calculation_state')==0
                                        and details.get('completion_basis')=='xl_done'):
                                        details.pop('calculation_state',None)
                                        details.pop('completion_basis',None)
                                    if details.get('explicit_pass_returned') is False:
                                        details.pop('explicit_pass_returned')
                                    circular=details.get('circular_reference')
                                    if isinstance(circular,dict) and circular.get('status')=='not_reported':
                                        # Coverage counters are operational scan
                                        # telemetry, not evidence of an observed
                                        # cycle. Preserve the truthful status.
                                        details['circular_reference']={'status':'not_reported'}
                                    settings=details.get('calculation_settings')
                                    if (details.get('iteration_enabled') is False
                                        and details.get('iteration_convergence')=='not_applicable'):
                                        details.pop('iteration_convergence')
                                        if (isinstance(settings,dict)
                                            and settings.get('status')=='explicit'
                                            and settings.get('iteration_enabled') is False):
                                            details.pop('calculation_settings')
                                if isinstance(item,dict) and item.get('ok') is True and item.get('saved') is True:
                                    item.pop('ok')
                                    item.pop('saved')
                        calculation.pop('engine',None)
                        calculation.pop('processed',None)
                        if calculation.get('calculation_method')=='automatic':
                            calculation.pop('calculation_method')
                        if alerts:
                            # Pointers resolve against the original calculation
                            # diagnostic, not the projected report. Never scan
                            # cell values for protocol-looking warning keys.
                            calculation['diagnostic_alerts']=[*calculation.get('diagnostic_alerts',[]),*alerts]
                        # Normal lifecycle detail is still retrievable without
                        # keeping it in every later model request. Alerts use the
                        # established field; quiet success exposes only a terse
                        # optional details cursor.
                        if alerts:calculation['diagnostic_cursor']=cursor
                        else:calculation['details_cursor']=cursor
                        for key in ('failures','lifecycle_failures'):
                            if calculation.get(key)==[]:calculation.pop(key)
                        node['calculation']=calculation
                # Native mutation receipts repeat executor metadata per operation.
                # Do not visit workbook matrices, stdout, or arbitrary user data.
                # Only remove named, proved-success protocol details; keep actual
                # affected ranges, counts, formula mode, warnings and new fields.
                operations=node.get('operations')
                if (isinstance(operations,list) and operations
                    and (successful or calculated_success)
                    and not node.get('error') and node.get('status') not in {'blocked','failed','rejected','unavailable'}):
                    cleaned=[];changed=False;complete_writes=set();details_persisted=False
                    for position,operation in enumerate(operations):
                        if not isinstance(operation,dict):
                            cleaned.append(operation);continue
                        item=dict(operation);detail=item.get('result')
                        if (item.get('method') in {'write','format','filter','chart','update_chart','pivot','add_sheet','copy_range','edit_axis'}
                            and isinstance(detail,dict) and detail.get('read_status')=='complete'
                            and detail.get('read_errors')==[]):
                            detail=dict(detail)
                            index=item.get('operation_index',position)
                            if item.get('method')=='write' and type(index) is int:
                                complete_writes.add(index)
                            for key in ('read_status','read_errors'):
                                detail.pop(key,None)
                            if detail.get('range_partition_status')=='not_applicable':
                                detail.pop('range_partition_status')
                            ranges=detail.get('result_ranges')
                            affected=detail.get('changed_ranges')
                            if (isinstance(ranges,dict) and set(ranges)=={'target'}
                                and isinstance(affected,list) and affected
                                and all(isinstance(r,dict) and r.get('sheet')==detail.get('sheet') for r in affected)
                                and ranges['target']==[r.get('range') for r in affected]):
                                detail.pop('result_ranges')
                            item['result']=detail
                        # Equal dictionaries may still differ in Boolean/number
                        # type, so use canonical JSON, not Python ==, for aliases.
                        if 'operation_result' in item and 'result' in operation:
                            canonical=lambda x:json.dumps(x,sort_keys=True,ensure_ascii=False,default=str)
                            if canonical(item['operation_result'])==canonical(operation['result']):
                                item.pop('operation_result')
                        changed=changed or item!=operation
                        cleaned.append(item)
                    if changed:
                        cursor=save_diagnostic({'operations':operations})
                        if cursor:
                            node['operations']=cleaned
                            details_persisted=True
                    # Preserve execution chronology and existing JSON pointers.
                    node['operations']=[dict(op,operation_index=i) if isinstance(op,dict)
                        and 'operation_index' not in op else op for i,op in enumerate(node['operations'])]
                    self._deduplicate_focus(node)
                    # Lossless defaults, NOT fewer logical operations. Keeping
                    # the array positions and every changed range means existing
                    # readback JSON pointers still address the very same result.
                    # Only exact, version-known, fully completed writes qualify;
                    # richer/unknown/object/partial receipts remain ordinary JSON.
                    items=node['operations']
                    if (successful and node.get('status')=='ok' and node.get('committed') is True
                        and details_persisted and len(complete_writes)>=2
                        and 'operation_result_defaults' not in node
                        and all(isinstance(op,dict) for op in items)):
                        indexed=copying.deepcopy(items)
                        if all('operation_index' not in op for op in indexed):
                            for i,op in enumerate(indexed):op['operation_index']=i
                        indices=[op.get('operation_index') for op in indexed]
                        if (all(type(i) is int and i>=0 for i in indices)
                            and len(set(indices))==len(indices)):
                            buckets={}
                            keys={'operation','sheet','changed_ranges','cells','rows','columns','formulas'}
                            version_keys={'source_state','workbook_revision'}
                            for op in indexed:
                                detail=op.get('result')
                                if (op.get('method')!='write' or op['operation_index'] not in complete_writes
                                    or set(op)!={'method','result','operation_index'}
                                    or not isinstance(detail,dict) or not keys<=set(detail)
                                    or set(detail)-keys-version_keys):continue
                                if (not isinstance(detail['sheet'],str) or not detail['sheet']
                                    or type(detail['formulas']) is not bool
                                    or detail['operation']!=('write_formulas' if detail['formulas'] else 'write_values')
                                    or any(type(detail[k]) is not int or detail[k]<=0 for k in ('cells','rows','columns'))
                                    or not isinstance(detail['changed_ranges'],list) or not detail['changed_ranges']):continue
                                ranges=detail['changed_ranges']
                                if any(not isinstance(r,dict) or set(r)!={'sheet','range'}
                                    or r['sheet']!=detail['sheet'] or not isinstance(r['range'],str)
                                    or not re.fullmatch(r'\$?[A-Za-z]{1,3}\$?[1-9][0-9]*(?::\$?[A-Za-z]{1,3}\$?[1-9][0-9]*)?',r['range'])
                                    for r in ranges):continue
                                common={k:detail[k] for k in ('operation','sheet','formulas','rows','columns')}
                                if 'source_state' in detail:common['source_state']=detail['source_state']
                                identity=json.dumps(common,sort_keys=True,ensure_ascii=False)
                                buckets.setdefault(identity,[]).append(op)
                            defaults=[]
                            for members in buckets.values():
                                if len(members)<2:continue
                                common={k:members[0]['result'][k] for k in ('operation','sheet','formulas','rows','columns')}
                                if 'source_state' in members[0]['result']:common['source_state']=members[0]['result']['source_state']
                                defaults.append({'operation_indices':[op['operation_index'] for op in members],
                                    'result':common})
                                for op in members:
                                    for key in common:op['result'].pop(key)
                            if defaults:
                                # Compare the complete public payload, including
                                # index/encoding overhead; small batches fall back.
                                candidate=dict(node,operations=indexed,operation_result_defaults=defaults)
                                encoded=lambda x:len(json.dumps(x,ensure_ascii=False,separators=(',',':'),default=str).encode('utf8'))
                                if encoded(candidate)<encoded(node):node=candidate
                    node.pop('execution_stages',None)
                # Native read has matrix semantics, not cell_facts semantics.
                # Never trim a requested rectangle or conflate 0/False/''/null.
                if node.get('method') == 'read' and isinstance(node.get('result'), list):
                    matrix = node['result']
                    if not raw_matrices:
                        node['result'] = self._compact_read_matrix(matrix, node.get('address'))
                    direct_cells=isinstance(node['result'],dict) and node['result'].get('encoding')=='cell_matrix_v1'
                    if direct_cells:
                        node.pop('axes',None)  # Every cell is already directly bound.
                    elif include_axes and 'axes' not in node:
                        axes=self._read_matrix_axes(matrix,node.get('address'),node['result'])
                        if axes is not None:node['axes']=axes
                    if direct_cells or 'axes' in node:
                        try:
                            c1,r1,_,_=self._readback_bounds(node['address'])
                            if node.get('origin')=={'row':r1,'column':c1}:node.pop('origin')
                        except (KeyError,WorkspaceRequestError):pass
                    return {key:child if key=='result' else project(child,raw_matrices=raw_matrices)
                            for key,child in public_identity(node).items()}
                # A saved read can cross this presentation boundary twice. Its
                # encoded cell values remain opaque facts, including strings
                # that look like host paths or protocol fields.
                if (node.get('method') == 'read' and isinstance(node.get('result'), dict)
                    and node['result'].get('encoding') in {'sparse_matrix_v1','cell_matrix_v1'}):
                    return {key:child if key=='result' else project(child,raw_matrices=raw_matrices)
                            for key,child in public_identity(node).items()}
                # Only the known snapshot envelope contains readback regions.
                # Do not reinterpret arbitrary workbook dictionaries as reads.
                if (include_axes and not raw_matrices and node.get('encoding') == 'value_snapshot_v1'
                    and node.get('status') == 'available' and isinstance(node.get('regions'), list)):
                    regions=[]
                    for region in node['regions']:
                        if (isinstance(region,dict) and isinstance(region.get('sheet'),str)
                            and isinstance(region.get('values'),list)):
                            axes=self._read_matrix_axes(region['values'],region.get('address'))
                            if axes is not None and 'axes' not in region:region=dict(region,axes=axes)
                        regions.append(region)
                    node['regions']=regions
                # Operational verification belongs to private evidence. Public
                # availability remains truthful, not a fabricated live COM test.
                if isinstance(node.get('native_excel'), dict) and 'persistent_state' in node:
                    native = dict(node['native_excel'])
                    native.pop('verification', None)
                    native['usage'] = ('table_native starts owned Microsoft Excel on demand.'
                        if native.get('registered') else 'Native backend unavailable; use Python.')
                    node['native_excel'] = native
                    if 'python' in node:
                        python = dict(node['python'])
                        python.pop('os_isolation', None)
                        node['python'] = python
                    shell = dict(node.get('shell', {}))
                    shell.pop('warning', None)
                    if shell.get('registered'):
                        shell = {'registered': True, 'dialect': shell.get('dialect'),
                                 'scope': 'input/, work/, output/'}
                    else:
                        shell = {'registered': False}
                    node['shell'] = shell
                # Only flatten an explicit workbook error envelope. Preserve
                # origin/actionability, phase and side effects; omit only empty
                # identity fields and exact duplicates. Unknown conflicts retain
                # the original envelope rather than overwriting facts.
                if isinstance(node.get('error'), dict):
                    err = dict(node['error'])
                    protocol = err.get('protocol')
                    if isinstance(protocol, dict) and all(
                        key not in err or err[key] == val
                        for key, val in protocol.items()):
                        err.pop('protocol')
                        for key, val in protocol.items():
                            if key in {'request_id', 'workbook_revision', 'operation'} and val in ('', None):
                                continue
                            if key == 'details':
                                if val: err[key] = val
                            else:
                                err.setdefault(key, val)
                        node['error'] = err
                        if (err.get('phase') == 'validation' and err.get('side_effects') == 'none'
                            and err.get('origin') == 'request'):
                            compact = compact_native_preflight_details(err.get('details'))
                            if compact is not err.get('details'):
                                cursor = save_diagnostic(err)
                                if cursor:
                                    err['details'] = dict(compact, diagnostic_cursor=cursor)
                    if err.get('origin') == 'harness' and 'model_actionable' in err:
                        if 'diagnostic_id' in err and 'details_cursor' not in err:
                            cursor = save_diagnostic(err)
                            if cursor:
                                err.pop('diagnostic_id')
                                err['details_cursor'] = cursor
                        err['origin'] = 'runtime'
                        if err.get('code') == 'harness_failure':
                            err['code'] = 'runtime_failure'
                    if isinstance(err.get('calculation'), dict):
                        err['calculation'] = calculation_failure_view(err['calculation'])
                    if isinstance(node.get('schema_version'), str) and node['schema_version'] in {
                        'tableflow.processing.error.v1', 'dataflow.processing.error.v1'}:
                        node.pop('schema_version')
                    node['error'] = err
                if isinstance(node.get('calculation'), dict):
                    node['calculation'] = calculation_failure_view(node['calculation'])
                # Method help retains the canonical execution signature when
                # it differs (notably **parameters options). JSON bridge examples
                # replace duplicate facade examples; Python factory help stays.
                if node.get('json_example') and node.get('argument_encoding'):
                    node.pop('usage', None)
                    if node.get('execution_signature') == node.get('signature'):
                        node.pop('execution_signature', None)
                    node.pop('contract_source', None)
                if 'bridge_operations' in node and 'methods' in node:
                    node.pop('contract_source', None)
                    node.pop('not_a_com_handle', None)
                submission = node.get('submission')
                if (node.get('status') == 'accepted' and isinstance(submission, dict)
                    and isinstance(submission.get('names'), list)
                    and all(isinstance(name, str) for name in submission['names'])
                    and submission.get('correctness_verified') is False):
                    node['submission'] = {key: child for key, child in submission.items()
                                          if key != 'correctness_verified'}
                # Requested results precede success bookkeeping; errors precede
                # results on failure. Dictionary order alone changes no facts.
                if (node.get('schema_version') == 'tableflow.processing.execution-event.v2'
                    and {'stage', 'code', 'state', 'origin', 'effects'} <= node.keys()):
                    node.pop('schema_version')
                    if node.get('origin') == 'harness':
                        node['origin'] = 'runtime'
                node = public_identity(node)
                first=('error','readback','operations','regions','stdout','stderr','execution','status','committed','submitted','path')
                order=[key for key in first if key in node]+[key for key in node if key not in first]
                return {key:node[key] if key in facts or (key=='rows' and node.get('encoding')=='formula_runs_v1') or (key=='text' and node.get('encoding') in {'value_snapshot_v1','native_receipt_v1'})
                        else project(node[key],raw_matrices=raw_matrices) for key in order}
            if isinstance(node, list):
                return [project(child,raw_matrices=raw_matrices) for child in node]
            return node
        projected=project(value)
        # Optional coordinate labels must not turn a previously deliverable
        # receipt into a size-limit failure. Keep the existing origin/address
        # instead; do not drop any matrix, formula, error or requested result.
        if len(json.dumps(projected,ensure_ascii=False,separators=(',',':'),default=str).encode('utf8'))>_READBACK_MAX_BYTES:
            include_axes=False
            projected=project(value)
        return projected

    @staticmethod
    def _compact_read_matrix(matrix, address=None):
        if not matrix or not isinstance(matrix[0],list) or not matrix[0]:return matrix
        columns=len(matrix[0])
        if any(not isinstance(row,list) or len(row)!=columns for row in matrix):return matrix
        if address and len(matrix)*columns<=8:
            axes=WorkspaceOwner._read_matrix_axes(matrix,address)
            if axes:
                return {'encoding':'cell_matrix_v1',
                    'cells':[[f'{col}{row}',matrix[r][c]] for r,row in enumerate(axes['rows'])
                             for c,col in enumerate(axes['columns'])]}
        if len(matrix)*columns<64:return matrix
        entries=[[r,c,value] for r,row in enumerate(matrix) for c,value in enumerate(row) if value is not None]
        compact={'encoding':'sparse_matrix_v1','shape':[len(matrix),columns],
                 'default':None,'indices':'zero-based row/column offsets in the requested rectangle','entries':entries}
        size=lambda x:len(json.dumps(x,ensure_ascii=False,separators=(',',':'),default=str).encode())
        return compact if size(compact)<.8*size(matrix) else matrix

    def _receipt_version(self, receipt):
        """Recover host identity after an internal presentation pass, if known."""
        fingerprint = receipt.get('workbook_sha256')
        if fingerprint:
            return fingerprint
        label = receipt.get('workbook_version')
        return next((key for key,value in getattr(self,'_public_versions',{}).items() if value == label), None)

    def _deduplicate_focus(self, receipt):
        """Share exact value facts only within one proven calculated version.

        Never match formula-text reads, saved-cache reads, prior candidates or
        different operation states. Unversioned legacy receipts are retained.
        """
        checks=receipt.get('checks')
        if not isinstance(checks,dict):return
        focus=checks.get('focus')
        if not isinstance(focus,dict) or focus.get('value_source')!='calculated_copy':return
        version=self._receipt_version(focus)
        if not version or version!=self._receipt_version(receipt):return
        operations=receipt.get('operations',[])
        calculate_indices=[op.get('operation_index',i) for i,op in enumerate(operations)
                           if isinstance(op,dict) and op.get('method')=='calculate']
        if len(calculate_indices)!=1:return
        regions=copying.deepcopy(focus.get('regions',[]));removed=0
        for region in regions:
            if not isinstance(region,dict) or not isinstance(region.get('values'),list):continue
            for i,op in enumerate(operations):
                if (not isinstance(op,dict) or op.get('method')!='read' or op.get('view')!='values'
                    or op.get('operation_index',i)<=calculate_indices[0]
                    or op.get('source')!=receipt.get('path')
                    or op.get('value_source')!='calculated_copy'
                    or self._receipt_version(op)!=version or op.get('sheet')!=region.get('sheet')
                    or not isinstance(op.get('result'),list)):continue
                try:
                    c1,r1,c2,r2=self._readback_bounds(op['address'])
                    fc1,fr1,fc2,fr2=self._readback_bounds(region['address'])
                except (WorkspaceRequestError,KeyError):continue
                matrix=op['result']
                if (not (c1<=fc1<=fc2<=c2 and r1<=fr1<=fr2<=r2)
                    or len(matrix)!=r2-r1+1 or any(not isinstance(row,list) or len(row)!=c2-c1+1 for row in matrix)):continue
                extracted=[row[fc1-c1:fc2-c1+1] for row in matrix[fr1-r1:fr2-r1+1]]
                canonical=lambda value:json.dumps(value,ensure_ascii=False,sort_keys=True,allow_nan=False)
                try:
                    if canonical(extracted)!=canonical(region['values']):continue
                except (ValueError,TypeError):continue
                region.pop('values')
                region['values_from']=f'/operations/{i}/result'
                region['value_sources']=['calculate.focus_cells','read']
                removed+=(fr2-fr1+1)*(fc2-fc1+1)
                break
        if removed:
            try:
                with (self.private/'projection_audit.jsonl').open('a',encoding='utf8') as stream:
                    stream.write(json.dumps({'focus_values_deduplicated':removed,'workbook_sha256':version})+'\n')
            except OSError:
                return  # Retain both facts if the private audit cannot be saved.
            receipt['checks']={**checks,'focus':{**focus,'regions':regions}}

    @staticmethod
    def _read_matrix_axes(matrix, address, encoded=None):
        """Model presentation only; preserve the exact rectangle and all types.

        Unanchored or malformed receipts retain their original matrix. Never
        guess a coordinate from an incomplete/mismatched executor result.
        """
        if not isinstance(address,str):return None
        try:
            c1,r1,c2,r2=WorkspaceOwner._readback_bounds(address)
        except (ValueError, WorkspaceRequestError, TypeError):
            return None
        if (not isinstance(matrix,list) or len(matrix)!=r2-r1+1
            or any(not isinstance(row,list) or len(row)!=c2-c1+1 for row in matrix)):
            return None
        # Avoid a second enormous output just listing coordinates. Oversized
        # axes retain the original A1 rectangle and one-based origin.
        if len(matrix)+(c2-c1+1)>4096:return None
        from openpyxl.utils.cell import get_column_letter
        columns=[get_column_letter(c) for c in range(c1,c2+1)]
        axes={'rows':list(range(r1,r2+1)),'columns':columns}
        if (isinstance(encoded,dict) and encoded.get('encoding')=='sparse_matrix_v1'
            and len(encoded['entries'])<=512):
            # Same order as entries; no value or formula is duplicated.
            axes['nonempty_cells']=[f'{columns[c]}{r1+r}' for r,c,_ in encoded['entries']]
        return axes

    def timeout(self, requested=None):
        value = self.execution_timeout if requested is None else requested
        if type(value) not in (int, float) or not 0 < value <= self.execution_timeout:
            raise WorkspaceRequestError('timeout_seconds must be positive and within the configured execution limit')
        remaining = self.deadline - time.monotonic() if self.deadline else value
        if remaining <= 0:
            raise TimeoutError('Task deadline reached')
        return max(.01, min(value, remaining))

    def assert_inputs(self):
        for name, path in self.inputs.items():
            if digest(path) != self.input_hashes[name]:
                raise WorkspacePolicyError('Protected input changed: ' + name)
        for name, expected in self.originals.items():
            if digest(name) != expected:
                raise WorkspacePolicyError('Original input changed')

    def record(self, tool, result, started, arguments=None):
        item = {'tool': tool, 'seconds': time.monotonic() - started, 'result': result}
        self.events.append(item)
        with (self.private / 'tool_events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(item, ensure_ascii=False, default=str) + '\n')
        # Optional progress observer (e.g. the web timeline). Observation can
        # never affect execution: failures are swallowed entirely. Arguments
        # are passed so observers can surface the generated source itself;
        # they are NOT written to tool_events.jsonl, whose shape is relied on
        # by existing readers.
        listener = getattr(self, 'tool_listener', None)
        if callable(listener):
            try:
                listener(str(tool), float(item['seconds']), result, arguments)
            except Exception:
                pass

    def dispatch(self, tool, arguments):
        started = time.monotonic()
        with self._lock:
            try:
                if tool not in {'run_python', 'shell', 'view_xlsx', 'table_native', 'table_observe', 'table_help', 'submit'}:
                    raise WorkspaceRequestError('Unknown tool')
                self.assert_inputs()
                if self.submission and tool not in {'submit', 'table_observe', 'table_help'}:
                    return error('already_submitted', 'This workspace already has an accepted submission')
                fn = getattr(self, {'table_native': 'native', 'table_observe': 'observe',
                    'table_help': 'help', 'submit': 'submit_artifacts', 'shell': 'run_shell'}.get(tool, tool))
                if not isinstance(arguments, dict):
                    raise WorkspaceRequestError('Tool arguments must be an object')
                try:
                    inspect.signature(fn).bind(**arguments)
                except TypeError as exc:
                    raise WorkspaceRequestError(str(exc)) from exc
                result = fn(**arguments)
                self.assert_inputs()
            except WorkspacePythonSyntaxError as exc:
                result = error('python_syntax_error', ''.join(traceback.format_exception_only(exc)),
                               origin='model_program')
            except WorkspacePolicyError as exc:
                result = error('workspace_policy_violation', exc, origin='request')
            except WorkspaceRequestError as exc:
                result = error('invalid_request', exc)
            except WorkbookProtocolError as exc:
                declared = exc.to_dict()
                result = error(declared['code'], exc, origin=declared['origin'],
                               actionable=declared['model_actionable'], protocol=declared)
            except TimeoutError as exc:
                result = error('task_timeout', exc, origin='infrastructure', actionable=False)
            except Exception as exc:
                # Preserve internal diagnostics, never teach the model to fix its valid request.
                identifier = uuid.uuid4().hex
                (self.private / (identifier + '.traceback')).write_text(traceback.format_exc(), encoding='utf-8')
                result = error('harness_failure', f'{type(exc).__name__}: {exc}', origin='harness',
                               actionable=False, diagnostic_id=identifier)
            self.record(tool, result, started, arguments)
            # Compose transactions using full results, then page at the public
            # boundary. Never hide commit/failure status behind a data preview.
            if tool == 'table_native' and not result.get('handle'):
                return self._snapshot_delivery(result, native_receipt=True)
            return result

    def view_xlsx(self, path, sheet=None, address=None, mode=None, formulas=True, find=None):
        """Read a labeled saved rectangle without Excel, sparse compaction or writes."""
        from openpyxl.utils.cell import get_column_letter
        from .workbook_streaming import StreamingWorkbook
        from .workbook_evidence_store import _resolve_sheet_name
        source=self.path(path)
        if source.suffix.lower() not in OOXML_SUFFIXES:
            raise WorkspaceRequestError('view_xlsx requires an OOXML workbook; read other formats with Python')
        if type(formulas) is not bool:
            raise WorkspaceRequestError('formulas must be a boolean')
        if find is not None or mode == 'find':
            if not self.label_locator:
                raise WorkspacePolicyError('Label locator is disabled')
            if mode not in (None, 'find') or formulas is not True:
                raise WorkspaceRequestError('find cannot be combined with list/content mode or saved-values mode')
            if sheet is not None and not isinstance(sheet, str):
                raise WorkspaceRequestError('sheet must be a string')
            if address is not None and sheet is None:
                raise WorkspaceRequestError('find with address requires sheet')
            bounds = self._readback_bounds(address) if address is not None else None
            from .workbook_locator import locate_labels
            before = digest(source)
            try:
                result = locate_labels(source, find, sheet=sheet, bounds=bounds)
            except ValueError as exc:
                raise WorkspaceRequestError(str(exc)) from exc
            if digest(source) != before:
                return {'status':'unavailable', 'reason':'source_changed'}
            result.update(source=output_path(self.root,source), workbook_sha256=before, read_only=True)
            return self._snapshot_delivery(result)
        mode=mode or ('content' if sheet is not None or address is not None else 'list')
        if mode not in {'list','content','styles'}:
            raise WorkspaceRequestError('mode must be list, content or styles')
        if mode=='styles' and formulas is not True:
            raise WorkspaceRequestError('formulas selects content views; omit it for styles')
        if mode=='list' and (sheet is not None or address is not None):
            raise WorkspaceRequestError('list mode does not accept sheet or address')
        before=digest(source)
        public_path=output_path(self.root,source)
        cached=next((item for item in self.profile.get('inputs',[])
            if item.get('path')==public_path and self.input_hashes.get(public_path)==before),{})
        bounds_by_sheet={item['sheet']:item for item in cached.get('sheets',[])}
        with StreamingWorkbook(source) as workbook:
            if mode=='list':
                result={'status':'available','source':output_path(self.root,source),'read_only':True,
                    'sheets':[{'sheet':name,'stored_range':workbook.worksheet_dimension(name),
                        'content_used_range':bounds_by_sheet.get(name,{}).get('content_used_range')}
                        for name in workbook.sheet_names]}
                if digest(source)!=before:return {'status':'unavailable','reason':'source_changed'}
                return self._snapshot_delivery(result)
            if sheet is None:
                if len(workbook.sheet_names)!=1:
                    raise WorkspaceRequestError('Choose a sheet from view_xlsx(path, mode="list")')
                sheet=workbook.sheet_names[0]
            if not isinstance(sheet,str):raise WorkspaceRequestError('sheet must be a string')
            resolved,resolution=_resolve_sheet_name(workbook.sheet_names,sheet)
            if resolved is None:
                raise WorkspaceRequestError('Requested sheet is '+resolution+': '+sheet)
            if address is None:
                address=(bounds_by_sheet.get(resolved,{}).get('style_used_range') if mode=='styles' else None)
                address=address or bounds_by_sheet.get(resolved,{}).get('content_used_range')
                if address is None:
                    # Never expand a declared million-row styled rectangle.
                    if workbook.worksheet_xml_bytes>8*1024*1024:
                        raise WorkspaceRequestError('Large workbook: specify an A1 address for a bounded matrix read')
                    extent=workbook.actual_sheet_extent(resolved)
                    address=(extent.get('style_used_range') if mode=='styles' else None) or extent['content_used_range']
                if address is None:
                    if digest(source)!=before:return {'status':'unavailable','reason':'source_changed'}
                    return {'status':'available','source':output_path(self.root,source),
                        'sheet':resolved,'empty':True,'values':[],'read_only':True}
        c1,r1,c2,r2=self._readback_bounds(address)
        end_c,end_r=min(c1+19,c2),min(r1+49,r2)
        rectangle=lambda a,b,c,d:f'{get_column_letter(a)}{b}:{get_column_letter(c)}{d}'
        returned=rectangle(c1,r1,end_c,end_r)
        remaining=[]
        if end_c<c2:remaining.append(rectangle(end_c+1,r1,c2,end_r))
        if end_r<r2:remaining.append(rectangle(c1,end_r+1,c2,r2))
        if mode=='styles':
            from .style_observation import read_saved_styles, project
            try:
                result=read_saved_styles(source,resolved,returned)
            except (ValueError, KeyError, IndexError) as exc:
                return {'status':'unavailable','reason':'saved_style_unavailable','detail':str(exc),
                        'hint':'Inspect the requested formatting with Python; ordinary content views remain available.'}
            if digest(source)!=before:return {'status':'unavailable','reason':'source_changed'}
            result.update(source=output_path(self.root,source),workbook_sha256=before,
                          requested_address=address,complete=not remaining,remaining_ranges=remaining,
                          read_only=True,submitted=False)
            return self._snapshot_delivery(project(result))
        formula_metadata = [] if formulas and self.formula_patterns else None
        snapshot=self._value_snapshot(source,[{'sheet':resolved,'address':returned,'_formulas':formulas}],
                                      deliver=False, formula_metadata=formula_metadata)
        if snapshot.get('status')!='available':return snapshot
        if snapshot.get('workbook_sha256')!=before:return {'status':'unavailable','reason':'source_changed'}
        region=snapshot['regions'][0]
        if region.get('status')=='unavailable':return region
        # Top-level values are immutable cell facts in model_view: keep the
        # rectangular blank slots even when sparse encoding would be smaller.
        result={'status':'available','encoding':'worksheet_matrix_v1','source':output_path(self.root,source),
            'sheet':resolved,'address':returned,'requested_address':address,
            'view':'formulas' if formulas else 'saved_values','value_source':snapshot['value_source'],
            'date_system':snapshot['date_system'],'workbook_sha256':before,
            'axes':{'rows':list(range(r1,end_r+1)),
                'columns':[get_column_letter(c) for c in range(c1,end_c+1)]},
            'values':region['values'],'complete':not remaining,'remaining_ranges':remaining,
            'read_only':True,'submitted':False}
        if formula_metadata:
            from .formula_observation import project
            result = project(result, **formula_metadata[0]).payload
        return self._snapshot_delivery(result)

    def run_python(self, code=None, script=None, observe=None, timeout_seconds=None, readback=None, save_as=None):
        if (code is None) == (script is None):
            raise WorkspaceRequestError('Provide exactly one of code or script')
        if code is not None and (not isinstance(code, str) or not code.strip()):
            raise WorkspaceRequestError('code must be nonempty Python source')
        named_path = None
        if save_as is not None:
            if not self.named_scripts:
                raise WorkspacePolicyError('Named script creation is disabled')
            if code is None:
                raise WorkspaceRequestError('save_as requires code, not script')
            named_path = self.path(save_as, exists=False, area='work')
            if named_path.suffix.lower() != '.py':
                raise WorkspaceRequestError('save_as requires a new work/*.py path')
            if named_path.exists() or not named_path.parent.is_dir():
                raise WorkspaceRequestError('save_as requires a new file in an existing work directory; edit existing scripts with shell')
        requests = observe if observe is not None else []
        self._validate_queries(requests, require_path=True, exists=False)
        snapshots = self._validate_readback(readback) if readback is not None else []
        call_id = uuid.uuid4().hex[:12]
        path = named_path or (self.path(script, area='work') if script else self.root / 'work' / ('_call_' + call_id + '.py'))
        if code is not None:
            try:
                ast.parse(code)
            except SyntaxError as exc:
                raise WorkspacePythonSyntaxError(str(exc)) from exc
            if named_path is not None:
                try:
                    with path.open('x', encoding='utf-8') as handle:
                        handle.write(code)
                except FileExistsError as exc:
                    raise WorkspaceRequestError('save_as cannot overwrite an existing file') from exc
            else:
                path.write_text(code, encoding='utf-8')
        seconds = self.timeout(timeout_seconds)
        folder = self.private / 'execution' / call_id
        if self.shell.kind in {'docker', 'podman'}:
            completed = self.shell.run_container_python(path, seconds, folder)
        else:
            completed = run_workspace_python(script_path=path, workspace_root=self.root,
                execution_dir=folder, timeout_sec=seconds, total_timeout_sec=seconds,
                native_enabled=self.native_available,
                **({'task_excel_host':self._task_excel_host} if self._task_excel_host is not None else {}))
        receipt = self._capture_receipt(completed, self.private / 'execution' / call_id)
        if named_path is not None:
            receipt['execution']['script'] = output_path(self.root, path)
        if completed.returncode == 0 and requests:
            # Execution has already happened. A failed optional read must not
            # replace its receipt and invite the caller to execute it again.
            try:
                receipt['requested_observation'] = self.observe(requests=requests)
            except WorkspacePolicyError as exc:
                receipt['requested_observation'] = error('workspace_policy_violation', exc, origin='request')
            except WorkspaceRequestError as exc:
                receipt['requested_observation'] = error('invalid_request', exc)
            except WorkbookProtocolError as exc:
                declared = exc.to_dict()
                receipt['requested_observation'] = error(declared['code'], exc,
                    origin=declared['origin'], actionable=declared['model_actionable'], protocol=declared)
            except TimeoutError as exc:
                receipt['requested_observation'] = error('task_timeout', exc, origin='infrastructure', actionable=False)
            except Exception as exc:
                identifier = uuid.uuid4().hex
                diagnostic = {'diagnostic_id': identifier}
                try:
                    (self.private / (identifier + '.traceback')).write_text(traceback.format_exc(), encoding='utf-8')
                except OSError:
                    diagnostic = {'diagnostic_unavailable': 'Observation traceback could not be persisted'}
                receipt['requested_observation'] = error('harness_failure', f'{type(exc).__name__}: {exc}',
                    origin='harness', actionable=False, **diagnostic)
        if completed.returncode == 0 and snapshots:
            receipt['readback'] = self._readback_outputs(snapshots)
        receipt['submitted'] = False
        return receipt

    @staticmethod
    def _readback_bounds(address):
        from openpyxl.utils.cell import range_boundaries
        if not isinstance(address,str) or not re.fullmatch(
                r'\$?[A-Za-z]{1,3}\$?[1-9][0-9]*(?::\$?[A-Za-z]{1,3}\$?[1-9][0-9]*)?', address):
            raise WorkspaceRequestError('readback address requires an A1 cell or rectangle')
        bounds = range_boundaries(address.replace('$','').upper())
        c1,r1,c2,r2 = bounds
        if not (1 <= c1 <= c2 <= 16384 and 1 <= r1 <= r2 <= 1048576):
            raise WorkspaceRequestError('readback rectangle is outside Excel bounds or reversed')
        return bounds

    def _native_read_identity(self, source, operation, index, *, sheet=None, address=None):
        """Bind a matrix to its admitted request, without inspecting its values.

        origin uses one-based Excel coordinates; sparse entry offsets remain
        zero-based. Live sheet is the requested identifier, not a fabricated
        claim about COM's canonical spelling. Saved snapshots can supply their
        resolved sheet name. operation_index identifies the state *at that
        operation*, not the final state of a later edit in the same batch.
        """
        args=operation['arguments']
        address=address or args['address']
        c1,r1,_,_=self._readback_bounds(address)
        return {'source':output_path(self.root,source),
                'sheet':sheet if sheet is not None else args['sheet'],
                'address':address,'view':'formulas' if args.get('formulas') else 'values',
                'operation_index':index,'origin':{'row':r1,'column':c1}}

    def _validate_readback(self, requests):
        from jsonschema import Draft202012Validator
        issue = next(Draft202012Validator(READBACK_SCHEMA).iter_errors(requests),None)
        if issue:
            raise WorkspaceRequestError('readback: '+issue.message)
        total, review_total = 0, 0
        for request in requests:
            path = self.path(request['path'], exists=False)
            if not path.is_relative_to(self.root/'work') and not path.is_relative_to(self.root/'output'):
                raise WorkspaceRequestError('readback requires a work/ or output/ workbook')
            if path.suffix.lower() not in OOXML_SUFFIXES:
                raise WorkspaceRequestError('readback supports saved OOXML workbooks; print other formats in Python')
            c1,r1,c2,r2 = self._readback_bounds(request['address'])
            total += (c2-c1+1)*(r2-r1+1)
            if 'baseline' in request:
                baseline = self.path(request['baseline'])
                if baseline.suffix.lower() not in OOXML_SUFFIXES:
                    raise WorkspaceRequestError('readback baseline requires an existing workspace OOXML workbook')
                review_total += (c2-c1+1)*(r2-r1+1)
        if total > _READBACK_MAX_CELLS:
            raise WorkspaceRequestError('readback exceeds 262144 cells; select regions or read in Python')
        if review_total > 32:
            raise WorkspaceRequestError('readback with baseline supports at most 32 selected cells; ordinary value reads remain available')
        return requests

    def _readback_outputs(self, requests, *, snapshots=None):
        # Batch requests per file so overlapping/multiple regions share one read.
        grouped = {}
        for request in requests:
            grouped.setdefault(request['path'],[]).append(request)
        results = []
        for name, regions in grouped.items():
            try:
                workspace_path = self.path(name,exists=False)
                path = snapshots[name] if snapshots is not None else workspace_path
                # Version checks across separate value/evidence reads are only
                # needed for the opt-in comparison, not ordinary value reads.
                version = digest(path) if any('baseline' in r for r in regions) else None
                calculated = (self._calculations.get(str(workspace_path)) == digest(path)) if snapshots is not None else False
                result = self._value_snapshot(path, regions, calculated=calculated, deliver=False)
                result['path'] = name if snapshots is not None else output_path(self.root,path)
                selected = {}
                for region in regions:
                    if 'baseline' in region:
                        from openpyxl.utils.cell import get_column_letter
                        c1,r1,c2,r2 = self._readback_bounds(region['address'])
                        selected.setdefault(region['baseline'],[]).extend(
                            {'sheet':region['sheet'],'cell':f'{get_column_letter(c)}{r}'}
                            for r in range(r1,r2+1) for c in range(c1,c2+1))
                if selected:
                    from .workbook_evidence_store import WorkbookEvidenceStore
                    result['formula_review'] = []
                    for baseline, cells in selected.items():
                        try:
                            report = WorkbookEvidenceStore().review_cells(path,cells,
                                baseline_path=self.path(baseline),calculated=(calculated
                                    or self._calculations.get(str(path)) == digest(path)))
                            report['baseline'] = output_path(self.root,self.path(baseline))
                        except Exception as exc:
                            # Optional evidence failing must not erase a successful
                            # execution or the independent selected value snapshot.
                            identity = uuid.uuid4().hex
                            (self.private/(identity+'.traceback')).write_text(traceback.format_exc(),encoding='utf8')
                            report = {'status':'unavailable','origin':'harness','model_actionable':False,
                                'exception_type':type(exc).__name__,'diagnostic_id':identity}
                        result['formula_review'].append(report)
                if version is not None and digest(path)!=version:
                    result={'status':'unavailable','path':name,'reason':'source_changed',
                        'origin':'artifact','model_actionable':False}
                result = self._snapshot_delivery(result)
            except FileNotFoundError:
                result = {'status':'unavailable','path':name,'origin':'artifact',
                          'model_actionable':True,'reason':'output_missing'}
            except (zipfile.BadZipFile,ElementTree.ParseError) as exc:
                result = {'status':'unavailable','path':name,'origin':'artifact',
                          'model_actionable':True,'reason':'invalid_workbook','exception_type':type(exc).__name__}
            except (WorkspaceRequestError,WorkspacePolicyError) as exc:
                result = {'status':'unavailable','path':name,'origin':'request',
                          'model_actionable':True,'reason':str(exc)}
            except Exception as exc:
                identity = uuid.uuid4().hex
                (self.private/(identity+'.traceback')).write_text(traceback.format_exc(),encoding='utf8')
                result = {'status':'unavailable','path':name,'origin':'harness',
                    'model_actionable':False,'exception_type':type(exc).__name__,'diagnostic_id':identity}
            results.append(result)
        return results

    def _value_snapshot(self, path, requests, *, calculated=False, deliver=True, formula_metadata=None):
        """Read stored values/cache values, not style/dependency/cell-fact views.

        Every requested cell remains in the rectangle, including stored blanks.
        Formula caches with no value are explicitly unknown, never fabricated nulls.
        A private immutable snapshot backs continuation; no workbook reread.
        """
        from .workbook_streaming import StreamingWorkbook
        from .workbook_evidence_store import _resolve_sheet_name, _formula_cache_status, _formula_cache_value
        before = digest(path)
        result = {'status':'available','encoding':'value_snapshot_v1','value_source':'calculated_copy' if calculated
                  or self._calculations.get(str(path)) == before else 'saved_values_cache_unverified',
                  'workbook_sha256':before,
                  'regions':[]}
        with StreamingWorkbook(path) as workbook:
            result['date_system'] = workbook.date_system
            grouped, metadata_by_region = {}, {}
            for request in requests:
                sheet, resolution = _resolve_sheet_name(workbook.sheet_names,request['sheet'])
                region = {'sheet':sheet or request['sheet'],'address':request['address']}
                result['regions'].append(region)
                if formula_metadata is not None:
                    info = {'formula_cells':set(), 'style_ids':{}}
                    formula_metadata.append(info)
                    metadata_by_region[id(region)] = info
                if sheet is None:
                    names = list(workbook.sheet_names)
                    region.update(status='unavailable',reason='sheet_'+resolution,
                        requested_sheet=request['sheet'], available_sheets=names[:32],
                        available_sheet_count=len(names), available_sheets_truncated=len(names)>32)
                    continue
                bounds = self._readback_bounds(request['address'])
                if request.get('_formulas'):region['view']='formulas'
                c1,r1,c2,r2 = bounds
                region['values'] = [[None]*(c2-c1+1) for _ in range(r2-r1+1)]
                grouped.setdefault(sheet,[]).append((region,bounds))
            for sheet, regions in grouped.items():
                for cell in workbook.iter_cells(sheet):
                    targets = [(region,bounds) for region,bounds in regions if
                        bounds[0] <= cell.column <= bounds[2] and bounds[1] <= cell.row <= bounds[3]]
                    if not targets:
                        continue
                    value = cell.value
                    unknown = False
                    if cell.formula is not None:
                        status = _formula_cache_status(cached_value=cell.value,
                            cache_present=bool(cell.formula_cache_present),
                            cache_value_present=bool(cell.formula_cache_value_present),cache_data_type=cell.data_type)
                        unknown = status in {'formula_cache_unavailable','saved_workbook_cache_error_unknown'}
                        if status == 'saved_workbook_cache_empty_ambiguous':
                            value = {'ambiguous':'empty_or_uncached'}
                        else:
                            value = ({'unavailable':'formula_cache'} if unknown else _formula_cache_value(
                                cell.value,cache_value_present=bool(cell.formula_cache_value_present),cache_data_type=cell.data_type))
                    for region,bounds in targets:
                        info = metadata_by_region.get(id(region))
                        if info is not None:
                            info['style_ids'][cell.coordinate] = cell.style_id
                            if cell.formula is not None and cell.formula_type in {'normal','shared'}:
                                info['formula_cells'].add(cell.coordinate)
                        region['values'][cell.row-bounds[1]][cell.column-bounds[0]] = (
                            cell.formula if region.get('view')=='formulas' and cell.formula is not None else
                            cell.value if region.get('view')=='formulas' else value)
                        if cell.formula is not None:
                            region['formula_count'] = region.get('formula_count',0)+1
                        if cell.data_type == 'e' and not unknown:
                            region.setdefault('error_cells',[]).append(cell.coordinate)
        if digest(path) != before:
            return {'status':'unavailable','reason':'source_changed','model_actionable':False}
        return self._snapshot_delivery(result) if deliver else result

    def _snapshot_delivery(self, result, *, native_receipt=False):
        # Persist evidence before presentation; every page uses the same
        # projected snapshot. Native transaction status remains inline.
        native_receipt = native_receipt or 'operations' in result or 'execution' in result or 'committed' in result
        prefix = 'native-receipt' if native_receipt else 'value-snapshot'
        raw_path=self.private/(prefix+'-raw-'+uuid.uuid4().hex+'.json')
        try:
            raw = json.dumps(result,ensure_ascii=False,separators=(',',':'),allow_nan=False)
            raw_path.write_text(raw,encoding='utf8')
            projected=self.model_view(result)
            text = json.dumps(projected,ensure_ascii=False,separators=(',',':'),allow_nan=False)
            if not native_receipt and len(text.encode('utf8')) > _READBACK_MAX_BYTES:
                return {'status':'unavailable','reason':'snapshot_size_limit',
                        'model_actionable':True,'hint':'Select smaller regions or read/aggregate in Python'}
            path = self.private / (prefix+'-'+uuid.uuid4().hex+'.json')
            path.write_text(text,encoding='utf8')
            snapshot_hash = digest(path)
        except (OSError, TypeError, ValueError):
            # Presentation/storage failure is not a failed workbook operation.
            # Preserve completed work and all evidence in the caller's receipt.
            return dict(result, diagnostic_unavailable='Snapshot delivery failed; full receipt remains inline.')
        result=projected
        if len(text) <= STDOUT_WINDOW_CHARS:
            return result
        handle = 'log_'+uuid.uuid4().hex
        self._logs[handle] = path
        half=STDOUT_WINDOW_CHARS//2
        # Do not manufacture provenance: some native receipts have per-operation
        # hashes only. Retain every top-level field other than paged payloads.
        envelope = ({key:value for key,value in result.items()
                     if key not in {'operations','readback','text'}} if native_receipt else
                    {key:result[key] for key in ('status','value_source','workbook_version') if key in result})
        return {**envelope,'encoding':'native_receipt_v1' if native_receipt else 'value_snapshot_v1','complete':False,
            'text':text[:half]+'\n[... middle omitted; search saved output ...]\n'+text[-half:],
            'handle':handle,'next_cursor':f'{handle}:{half}:{len(text)-half}','window':'head_tail',
            'tail_offset':len(text)-half,
            'characters':len(text),'snapshot_sha256':snapshot_hash}

    def _capture_receipt(self, completed, folder):
        capture = {}
        for label in ('stdout', 'stderr'):
            file = folder / (label + '.log')
            text, size, truncated, start = capture_window(file, tail=label == 'stderr')
            capture[label] = text
            capture[label + '_truncated'] = truncated
            if truncated:
                handle = 'log_' + uuid.uuid4().hex[:12]
                self._logs[handle] = file
                total,tail=saved_text_summary(file)
                if label=='stdout':
                    half=STDOUT_WINDOW_CHARS//2
                    capture[label]=text[:half]+'\n[... middle omitted; search saved output ...]\n'+tail
                    start,end=0,half
                else:end=start+len(text)
                cursor = f'{handle}:{end}:{total-half}' if label == 'stdout' else f'{handle}:0:{start}'
                capture[label + '_continuation'] = {'handle': handle, 'bytes': size,
                    'characters':total,'sha256':digest(file),
                    'truncated': True, 'window': 'head_tail' if label=='stdout' else 'tail',
                    'character_offset': start, 'character_end': end,
                    **({'tail_offset':total-half} if label=='stdout' else {}),
                    'next_cursor': cursor,
                    'read': f'table_observe(cursor="{cursor}") reads the unseen interval; find or explicit offset reads the saved full text'}
        return {'execution': {'ok': completed.returncode == 0, 'returncode': completed.returncode,
            **capture, 'event': getattr(completed, 'execution_event', {})},
            'workspace_state': 'working' if completed.returncode == 0 else 'may_contain_partial_files'}

    def _validate_queries(self, requests, *, require_path=False, exists=True):
        if not isinstance(requests, list):
            raise WorkspaceRequestError('requests must be an array')
        if requests and not self.precise_queries:
            raise WorkspaceRequestError('Precise queries are disabled for this task; use Python, native read or an existing cursor')
        for request in requests:
            if not isinstance(request, dict) or {'candidate_id', 'artifact_name'} & request.keys():
                raise WorkspaceRequestError('Use workspace paths, not candidate selectors')
            from ..tools.tool_surface import workspace_query_contract
            from jsonschema import Draft202012Validator
            try:
                contract = workspace_query_contract(request.get('kind'))
            except ValueError as exc:
                raise WorkspaceRequestError(str(exc)) from exc
            issue = next(Draft202012Validator(contract['schema']).iter_errors(request), None)
            if issue:
                raise WorkspaceRequestError('Invalid workbook query: ' + issue.message)
            if require_path and not request.get('path'):
                raise WorkspaceRequestError('Workbook queries require an explicit workspace path')
            if request.get('path'):
                self.path(request['path'], exists=exists)

    def _sdk(self, name, arguments):
        try:
            return self._sdk_query(name, arguments)
        except TimeoutError as exc:
            return error('reader_timeout', exc, origin='infrastructure', actionable=False,
                         execution_repeated=False)
        except Exception as exc:
            from ..tools.processing_tools import ReaderResponseProtocolError
            identity = uuid.uuid4().hex
            (self.private / (identity + '.traceback')).write_text(traceback.format_exc(), encoding='utf-8')
            code = 'reader_protocol_failure' if isinstance(exc, ReaderResponseProtocolError) else 'reader_failure'
            return error(code, f'{type(exc).__name__}: {exc}',
                         origin='harness', actionable=False, diagnostic_id=identity)

    def _sdk_query(self, name, arguments):
        from ..tools.processing_tools import _decode_reader_response, ReaderResponseProtocolError
        status, public = _decode_reader_response(self._reader_response(name, arguments, self.timeout()))
        # Older generic readers may return arrays; workspace SDK tools promise
        # objects. Enforce that here without changing the canonical decoder.
        if not isinstance(public, dict):
            raise ReaderResponseProtocolError('Workspace SDK response must be an object')
        if status != 'error' and name in {'inspect_table', 'read_observation'}:
            from ..tools.observation_transport import continuation_model_text
            encoded = json.dumps(public, ensure_ascii=False, allow_nan=False)
            projected = continuation_model_text(encoded)
            if projected != encoded:
                # The canonical adapter validates the ROOT page and its own
                # continuation. Never traverse/rewrite workbook fact values.
                public = json.loads(projected)
                public['continuation']['tool'] = 'table_observe'
        if name in {'inspect_table', 'read_observation'}:
            from ..tools.tool_surface import workspace_continuations
            public = workspace_continuations(public)
        return dict(public, isError=True) if status == 'error' else public

    def _reader_response(self, name, arguments, timeout):
        started = time.monotonic()
        if self._reader_process is None:
            directory = self.private / 'reader-ipc'
            directory.mkdir(exist_ok=True)
            source = Path(__file__).resolve().parents[3]
            # Explicit overlay and inherited search paths avoid stale repo SDK
            # imports in both source and installed-wheel deployments.
            bootstrap = ('import sys; '
                f'sys.path[:] = {list(sys.path)!r}; '
                'import tableflow; '
                f'tableflow.__path__.insert(0, {str(source / "tableflow")!r}); '
                'from tableflow.processing.runtime.swe_workspace import _reader_worker; '
                f'_reader_worker({str(self.root)!r}, {str(self.private)!r})')
            self._reader_log = (directory / 'worker.stderr.log').open('ab')
            options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
            try:
                process = subprocess.Popen([sys.executable, '-u', '-c', bootstrap],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._reader_log,
                    text=True, encoding='utf8', cwd=self.root, **options)
            except Exception:
                self._stop_reader()
                raise
            self._reader_process = process
            responses = self._reader_queue = queue.Queue()
            def receive():
                try:
                    for line in process.stdout:
                        responses.put(line.strip())
                finally:
                    responses.put(None)
            threading.Thread(target=receive, name='table-reader-ipc', daemon=True).start()
        process, responses = self._reader_process, self._reader_queue
        identity = uuid.uuid4().hex
        directory = self.private / 'reader-ipc'
        request = directory / (identity + '.request.json')
        request.write_text(json.dumps({'name': name, 'arguments': arguments},
            ensure_ascii=False, allow_nan=False), encoding='utf8')
        try:
            process.stdin.write(identity + '\n'); process.stdin.flush()
            try:
                reply = responses.get(timeout=max(.01, timeout - (time.monotonic() - started)))
            except queue.Empty as exc:
                raise TimeoutError('SDK reader exceeded execution budget; owned worker stopped') from exc
            if reply != identity:
                raise RuntimeError('SDK reader exited or returned an unmatched private response')
            packet = json.loads((directory / (identity + '.response.json')).read_text(encoding='utf8'))
            if 'worker_error' in packet:
                detail = packet['worker_error']
                raise RuntimeError(detail['type'] + ': ' + detail['message'] + '\n' + detail['traceback'])
            return packet['response']
        except Exception:
            self._stop_reader()
            raise

    def _stop_reader(self):
        process, self._reader_process = self._reader_process, None
        if process is not None:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=2)
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()
        if self._reader_log is not None:
            self._reader_log.close(); self._reader_log = None
        self._reader_queue = None

    def observe(self, requests=None, cursor=None, find=None, offset=None, limit=STDOUT_WINDOW_CHARS):
        if (requests is None) == (cursor is None):
            raise WorkspaceRequestError('Provide requests or cursor')
        if type(limit) is not int or not 1<=limit<=STDOUT_WINDOW_CHARS:
            raise WorkspaceRequestError(f'limit must be 1..{STDOUT_WINDOW_CHARS} characters')
        if offset is not None and (type(offset) is not int or offset<0):
            raise WorkspaceRequestError('offset must be a nonnegative integer')
        if find is not None and (not isinstance(find,str) or not find):
            raise WorkspaceRequestError('find must be nonempty literal text')
        if requests is not None and (find is not None or offset is not None or limit!=STDOUT_WINDOW_CHARS):
            raise WorkspaceRequestError('find/offset/limit select saved output, not workbook requests')
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor:
                raise WorkspaceRequestError('cursor must be a nonempty returned cursor string')
            head, _, tail = cursor.partition(':')
            if head in self._logs:
                if self._logs[head].name.startswith('focus-plan-'):
                    if find is not None or offset is not None or limit != STDOUT_WINDOW_CHARS:
                        raise WorkspaceRequestError('Use a focus page cursor as returned; find/offset/limit select saved text handles')
                    try:
                        position = int(tail or 0)
                    except ValueError as exc:
                        raise WorkspaceRequestError('Invalid focus page cursor') from exc
                    return self._snapshot_delivery(self._focus_page(head, position))
                try:
                    parts=(tail or '0').split(':')
                    if len(parts)>2:raise ValueError('Too many cursor bounds')
                    cursor_offset=int(parts[0])
                    stop=int(parts[1]) if len(parts)==2 else None
                    if stop is not None and (cursor_offset<0 or stop<cursor_offset):
                        raise ValueError('Invalid cursor interval')
                except ValueError as exc:
                    raise WorkspaceRequestError('Log cursor requires a nonnegative integer offset or start:end interval') from exc
                if offset is not None or find is not None:stop=None
                offset=cursor_offset if offset is None else offset
                if offset < 0:
                    raise WorkspaceRequestError('Cursor offset must not be negative')
                path = self._logs[head]
                if find is not None:
                    # Saved model-visible output only. Search never executes a
                    # tool or reopens a workbook; offsets are Unicode characters.
                    positions,total=saved_literal_positions(path,find,offset)
                    hits=[];position=offset;remaining=limit
                    for index in positions[:32]:
                        if remaining<=0:break
                        left=max(0,index-120) if len(find)+120<=remaining else index
                        right=min(total,index+len(find)+120)
                        with path.open(encoding='utf8',errors='replace',newline='') as stream:
                            for _ in range(left//8192):stream.read(8192)
                            stream.read(left%8192)
                            excerpt=stream.read(min(right-left,remaining))
                        hits.append({'offset':index,'context_offset':left,'text':excerpt,
                                     'context_complete':len(excerpt)==right-left})
                        remaining-=len(excerpt);position=index+len(find)
                    more=len(positions)>len(hits)
                    return {'handle':head,'find':find,'matches':hits,'characters':total,
                        'sha256':digest(path),'complete':not more,
                        'next_cursor':head+':'+str(position) if more else None}
                # Character offsets preserve UTF-8 across page boundaries.
                with path.open(encoding='utf-8', errors='replace', newline='') as stream:
                    remaining=offset
                    while remaining:
                        skipped=stream.read(min(8192,remaining))
                        if not skipped:break
                        remaining-=len(skipped)
                    page = stream.read(min(limit,max(0,stop-offset)) if stop is not None else limit)
                    more = bool(stream.read(1)) and (stop is None or offset+len(page)<stop)
                end = offset + len(page)
                return {'handle': head, 'text': page, 'character_offset': offset,
                    **({'encoding':'value_snapshot_v1'} if path.name.startswith('value-snapshot-') else {}),
                    **({'encoding':'native_receipt_v1'} if path.name.startswith('native-receipt-') else {}),
                    'next_cursor': (f'{head}:{end}:{stop}' if stop is not None else head+':'+str(end)) if more else None}
            if find is not None or offset is not None or limit!=STDOUT_WINDOW_CHARS:
                raise WorkspaceRequestError('find/offset/limit require a saved output handle returned by this workspace')
            return self._sdk('read_observation', {'cursor': cursor})
        self._validate_queries(requests, require_path=True)
        # Materialize precise workspace selectors. No accidental fallback to input.
        mapped = [dict(r, path=str(self.path(r['path']))) if r.get('path') else r for r in requests]
        return self._sdk('inspect_table', {'requests': mapped})

    def _native_example(self, name):
        """Reuse the core facade example without executing a help/reader call."""
        if name == 'calculate':
            return {'source':'work/draft.xlsx','output':'output/result.xlsx',
                    'operations':[{'method':'calculate'}]}
        from ..tools.processing_tools import _NATIVE_HELP_EXAMPLES
        example = _NATIVE_HELP_EXAMPLES.get(name)
        if not example:
            return None
        from .workbook_operations import WorkbookOperations
        variables, operations = {}, []
        def literal(node):
            return variables[node.id] if isinstance(node, ast.Name) else ast.literal_eval(node)
        for statement in ast.parse(example).body:
            call = statement.value if isinstance(statement, (ast.Expr, ast.Assign)) else None
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                continue
            method = call.func.attr
            bound = inspect.signature(getattr(WorkbookOperations, method)).bind(
                None, *(literal(a) for a in call.args),
                **{k.arg:literal(k.value) for k in call.keywords})
            arguments = {k:v for k,v in bound.arguments.items() if k != 'self'}
            arguments.update(arguments.pop('parameters', {}))
            operations.append({'method':method,'arguments':arguments})
            if isinstance(statement, ast.Assign) and method == 'add_sheet':
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        variables[target.id] = arguments['name']
        if not operations:
            return None
        # Bind help to an actual workbook when one exists. Sheet/target names
        # remain illustrative, as the existing synthetic-example note states.
        example_source = next((path for path in self.inputs
                               if Path(path).suffix.lower() in OOXML_SUFFIXES),'input/book.xlsx')
        result = {'source':example_source,'operations':operations}
        if not all(op['method'] in NATIVE_READ_ONLY_METHODS for op in operations):
            result['output'] = 'output/result.xlsx'
        return result

    def _native_method_hint(self, name):
        """Suggest a supported name; never silently rename or execute it."""
        import difflib
        methods = [m for m in WORKBOOK_PARAMETER_CONTRACTS if m not in self.hidden_native_methods] + ['calculate']
        if name == 'freeze_panes':
            return {'supported':False,'fallback':{'tool':'run_python',
                'message':'No native freeze_panes method. openpyxl Worksheet.freeze_panes is available in Python.'}}
        related = {'copy':'copy_range','sheet':'sheets','fill':'format'}
        suggestions = [related[name]] if name in related else difflib.get_close_matches(name, methods, n=1, cutoff=.65)
        return {'available_methods':methods, **({'did_you_mean':suggestions[0]} if suggestions else {})}

    def help(self, topic, name=None):
        # A repeated method help is a reference to the previously delivered,
        # persisted contract. The model may always reread it via table_observe.
        key='log_help_'+hashlib.sha256(str((topic,name)).encode()).hexdigest()[:16]
        if topic=='native' and name is not None and key in self._logs:
            from .workbook_contract import native_method_contract
            contract=(native_method_contract(name,calculate_arguments=CALCULATION_CHECK_SCHEMA['properties'])
                      if name in WORKBOOK_PARAMETER_CONTRACTS or name=='calculate' else {'method':name})
            return {**contract,'already_shown':True,'full_help_cursor':key+':0'}
        result=self._help_uncached(topic,name)
        if topic=='native' and name is not None and not result.get('error'):
            path=self.private/(key+'.json')
            try:
                path.write_text(json.dumps(self.model_view(result),ensure_ascii=False,allow_nan=False),encoding='utf8')
            except OSError:
                return result
            self._logs[key]=path
        return result

    def _help_uncached(self, topic, name=None):
        if not isinstance(topic, str) or topic not in {'environment', 'native', 'query'}:
            raise WorkspaceRequestError('topic must be native, query or environment')
        if name is not None and not isinstance(name, str):
            raise WorkspaceRequestError('name must be a method or query kind string')
        if not self.precise_queries and (topic == 'query' or (topic == 'native' and name in {'read_facts', 'observe'})):
            raise WorkspaceRequestError('Precise queries are disabled for this task')
        if topic == 'environment':
            return self.capabilities()
        if topic == 'query':
            from ..tools.tool_surface import WORKSPACE_QUERY_KINDS, workspace_query_contract
            if name is None:
                return {'kinds': list(WORKSPACE_QUERY_KINDS), 'tool': 'table_observe',
                        'usage': 'table_observe(requests=[{"kind":"cells","path":"output/result.xlsx","sheet":"Sheet1","cells":["A1"]}])',
                        'ordinary_analysis': 'Use run_python(code=...) for rows, counts, joins and computations.'}
            try:
                return workspace_query_contract(name)
            except ValueError as exc:
                raise WorkspaceRequestError(str(exc)) from exc
        if topic == 'native' and name=='diagnostics':
            return {'optional':True,'correctness_verified':False,
                'calculate_arguments_schema':CALCULATION_CHECK_SCHEMA,
                'readback_schema':READBACK_SCHEMA,
                'submission':{'paths':['output/result.xlsx'],
                    'description':'Submit existing files directly. Use readback on an execution tool before submission when values are needed.'},
                'limits':'Baseline formula labels/precursors and cycle analysis are requested facts, not business verdicts or automatic submission blockers.'}
        if topic == 'native' and name is not None and name not in WORKBOOK_PARAMETER_CONTRACTS and name not in {'calculate','open_workbook'}:
            return error('unknown_method','Unknown native method; use the suggestion or Python fallback',
                         origin='request',actionable=True,**self._native_method_hint(name))
        if topic == 'native' and name == 'calculate':
            return {'method': 'calculate', 'surface': 'table_native bridge (not w.calculate)',
                'source': 'Existing input/, work/ or output/ workbook path',
                'output': 'work/ or output/ workbook destination; may equal a writable source',
                'operations': [{'method': 'calculate', 'arguments': {}}],
                'timeout_seconds': 'At least 30 seconds, within the environment execution limit',
                'arguments_schema': CALCULATION_CHECK_SCHEMA,
                'constraints': ['At most one calculate; edits may precede it, only read operations may follow it; arguments may be omitted or empty',
                    'read_state=saved reads file caches; live uses Excel. When omitted, sheets-only uses package metadata, unchanged calculated read/sheets reuse saved values, and other reads use Excel',
                    'Requires enabled Microsoft Excel backend',
                    'Optional focus_cells returns compact requested values, error locations and unavailable formula caches after this calculation',
                    'Optional baseline compares static A1 cycles; diagnostics never infer required targets or reject submission',
                    'Publishes only after successful calculation; no automatic submission'],
                'example': {'source': 'output/result.xlsx', 'output': 'output/result.xlsx',
                    'operations': [{'method': 'calculate', 'arguments': {}}]}}
        args = {'topic': topic}
        if name is not None:
            args['name'] = name
        result = self._sdk('processing_help', args)
        if topic == 'native':
            if name in WORKBOOK_PARAMETER_CONTRACTS:
                from .workbook_contract import native_method_contract, workbook_operation_schema
                contract=native_method_contract(name)
                result.update({k:v for k,v in contract.items() if k!='signature'})
                result['bridge_signature']=contract['signature']
                schema=workbook_operation_schema([name])
                result['arguments_schema']={**schema['properties']['arguments'],
                    **schema['oneOf'][0]['properties']['arguments']}
            if name == 'open_workbook':
                # The shared core help uses its injected inputs/outputs globals;
                # ordinary workspace Python deliberately has no such globals.
                result['documentation'] = ('For run_python on the enabled host backend. Explicitly import tableflow_workbook in the entry code, also when calling a saved helper. A clean context exit saves; an exception rolls back this native draft. Close other libraries before entering. Use resolved workspace Paths for input/work sources and output destinations; process variables do not persist.')
                result['usage'] = ['from pathlib import Path\nimport tableflow_workbook\nwith tableflow_workbook.open_workbook(Path("input/book.xlsx").resolve(), Path("output/result.xlsx").resolve()) as w:\n    w.write("Sheet1", "A1", [[1]])']
            if name is None:
                result['methods'] = [m for m in WORKBOOK_PARAMETER_CONTRACTS if m not in self.hidden_native_methods] + ['calculate']
                result['bridge_operations'] = {'calculate': 'table_help(topic="native", name="calculate")'}
                result['usage'] = 'table_native(source="input/book.xlsx", operations=[{"method":"sheets"}]); edits also require output="work/draft.xlsx" or "output/result.xlsx". Request name=METHOD for advanced options.'
            elif name in WORKBOOK_PARAMETER_CONTRACTS and name not in {'open', 'close'}:
                example = self._native_example(name)
                if example:
                    result['json_example'] = example
                result['argument_encoding'] = 'Use JSON arrays, booleans and numbers, not item wrappers or strings for typed values. All method parameters belong inside arguments.'
                if not result.get('documentation'):
                    descriptions={'edit_axis':'Insert/delete rows or columns; index is one-based.',
                        'sheets':'Return sheet names in workbook order.',
                        'format':'Change only specified formatting properties in an A1 range.',
                        'objects':'Return object metadata for the selected sheet.',
                        'filter':'Apply AutoFilter; field is one-based within the selected range.'}
                    if name in descriptions:result['documentation']=descriptions[name]
                if name in {'chart','update_chart'}:
                    result.setdefault('parameter_notes',{})['markers/smooth']='Global marker string / smoothing boolean for all series; per-series marker/smoothing overrides are not supported.'
                if name == 'pivot':
                    result['prerequisites'] = ['Destination sheet must exist; add_sheet(name,position) first only if absent.',
                        'Field names are source headers, not column letters; no inferred business grouping.']
            result['deployment_note'] = ('Paths are relative to the task workspace. Read-only operations need no output; edits write work/ or output/. The optional Python facade requires an explicit import tableflow_workbook in the entry script; it is enabled for host Python, not container Python. Use name="open_workbook" for its workspace Path example.')
        return result

    @staticmethod
    def _bridge_operation(operation):
        """Normalize lossless syntax only; shared contracts still check semantics.

        Never infer formula mode, business targets, values or a missing method.
        Mixed flat/nested parameters and duplicate selectors remain errors.
        """
        if not isinstance(operation, dict) or not isinstance(operation.get('method'), str):
            raise WorkspaceRequestError('Each operation requires a string method')
        method = operation['method']
        if 'arguments' in operation:
            if set(operation) - {'method','arguments'}:
                raise WorkspaceRequestError('Do not mix flat parameters with arguments')
            args = operation['arguments']
            if not isinstance(args, dict):
                raise WorkspaceRequestError(('calculate ' if method=='calculate' else '')+'arguments must be an object')
            args = dict(args)
        else:
            args = {k:v for k,v in operation.items() if k != 'method'}
        if method == 'write' and 'values' in args:
            if 'matrix' in args:
                raise WorkspaceRequestError('write: provide matrix or its values alias, not both')
            args['matrix'] = args.pop('values')
        has_raw = method == 'read' and 'raw' in args
        read_raw = args.pop('raw') if has_raw else None
        if has_raw and type(read_raw) is not bool:
            raise WorkspaceRequestError('read raw must be a boolean')
        return {'method':method, 'arguments':args}, read_raw

    def native(self, source, output=None, operations=None, timeout_seconds=None, raw=False, readback=None, read_state=None):
        if not self.native_available:
            return error('native_unavailable', 'Microsoft Excel backend is disabled or its executable is unavailable; ordinary Python remains available',
                         origin='infrastructure', actionable=False)
        if not isinstance(operations, list) or not operations:
            raise WorkspaceRequestError('operations must be a nonempty array')
        if type(raw) is not bool:raise WorkspaceRequestError('raw must be a boolean')
        if read_state is not None and (not isinstance(read_state,str) or read_state not in {'saved','live'}):
            raise WorkspaceRequestError('read_state must be saved or live')
        snapshots = self._validate_readback(readback) if readback is not None else []
        # Validate the whole sequence BEFORE opening Excel or making a draft.
        # Calculate is not an early-return shortcut that bypasses later checks.
        errors, admitted, read_modes = [], [], []
        from .workbook_operations import validate_native_arguments, prepare_write_matrix
        for index, operation in enumerate(operations):
            method = operation.get('method') if isinstance(operation, dict) else None
            try:
                operation, read_raw = self._bridge_operation(operation)
                if not isinstance(method, str):
                    raise WorkspaceRequestError('method must be a string')
                if method in self.hidden_native_methods:
                    raise WorkspaceRequestError('Method is not enabled for this task')
                if method == 'calculate':
                    args = operation.get('arguments', {})
                    if any(not isinstance(op,dict) or op.get('method')!='read' for op in operations[index+1:]):
                        raise WorkspaceRequestError('At most one calculate is allowed; only read operations may follow it')
                    from jsonschema import Draft202012Validator
                    issue = next(Draft202012Validator(CALCULATION_CHECK_SCHEMA).iter_errors(args), None)
                    if issue:
                        raise WorkspaceRequestError('calculate arguments: ' + issue.message)
                    from .focus_observation import normalize_focus
                    try:
                        normalize_focus(args.get('focus_cells', []), self._readback_bounds)
                    except ValueError as exc:
                        raise WorkspaceRequestError(str(exc)) from exc
                    if 'baseline' in args:
                        baseline = self.path(args['baseline'])
                        if baseline.suffix.lower() not in OOXML_SUFFIXES:
                            raise WorkspaceRequestError('baseline must be an existing workspace OOXML workbook')
                else:
                    # A genuinely parameter-free public method needs no empty
                    # wrapper. Derive that from the existing shared contract.
                    if method not in WORKBOOK_PARAMETER_CONTRACTS or method in {'open','close'}:
                        raise WorkspaceRequestError('Unknown public native method; consult table_help')
                    allowed, required = WORKBOOK_PARAMETER_CONTRACTS[method]
                    args = operation.get('arguments', {})
                    if not isinstance(args, dict):
                        raise WorkspaceRequestError('arguments must be an object')
                    if set(args)-allowed or required-set(args):
                        raise WorkspaceRequestError(f'required={sorted(required)}, allowed={sorted(allowed)}; put parameters inside arguments')
                    validate_native_arguments(method, args)
                    if method == 'write' and args.get('formulas') is None:
                        _, matrix, _ = prepare_write_matrix(args['address'],args['matrix'])
                        if any(isinstance(v,str) and v.startswith('=') for row in matrix for v in row):
                            raise WorkbookProtocolError('formula_mode_required',
                                'write contains = strings: set formulas=true for formulas or false for literal text; none executed',
                                operation=method,origin='request',details={'parameter':'formulas'})
                admitted.append({'method':method, 'arguments':args})
                read_modes.append(raw if read_raw is None else read_raw)
            except (WorkspaceRequestError, WorkbookProtocolError) as exc:
                guidance = dict(getattr(exc,'details',{}))
                if isinstance(method, str):
                    if method == 'calculate' or (method in WORKBOOK_PARAMETER_CONTRACTS and method not in self.hidden_native_methods):
                        from .workbook_contract import native_method_contract
                        guidance.update(native_method_contract(method,
                            calculate_arguments=CALCULATION_CHECK_SCHEMA['properties']))
                    else:
                        guidance.update(self._native_method_hint(method))
                errors.append({'operation_index':index, 'method':method,
                    'code':getattr(exc,'code','invalid_request'), 'message':str(exc),
                    'details':guidance,
                    'help':{'topic':'native','name':method} if isinstance(method,str) else {'topic':'native'}})
        # Check independent selectors too, so an invalid path cannot hide an
        # invalid operation and force another request merely to discover it.
        try:
            src=self.path(source,area=('input','work','output'))
        except WorkspaceRequestError as exc:
            errors.append({'operation_index':None,'method':None,'code':'invalid_request',
                'message':'source: '+str(exc),'details':{'parameter':'source','value':source,
                'allowed_areas':['input/','work/','output/']},'help':{'topic':'environment'}})
        read_only=all(op['method'] in NATIVE_READ_ONLY_METHODS for op in admitted) and len(admitted)==len(operations)
        if read_state is not None and not read_only:
            errors.append({'operation_index':None,'method':None,'code':'invalid_request',
                'message':'read_state selects read-only calls; edit/calculate readback uses its newly calculated output',
                'details':{'parameter':'read_state'},'help':{'topic':'native','name':'read'}})
        if read_state == 'saved':
            for index, op in enumerate(admitted):
                if op['method'] in NATIVE_READ_ONLY_METHODS - NATIVE_SAVED_READ_METHODS:
                    errors.append({'operation_index':index,'method':op['method'],'code':'invalid_request',
                        'message':'saved supports read/sheets only; use read_state="live" for Excel object state',
                        'details':{'parameter':'read_state','execution_started':False},
                        'help':{'topic':'native','name':op['method']}})
        target=None
        if output is not None:
            try:target=self.path(output,exists=False,area=('work','output'))
            except WorkspaceRequestError as exc:
                errors.append({'operation_index':None,'method':None,'code':'invalid_request',
                    'message':'output: '+str(exc),'details':{'parameter':'output','value':output,
                    'allowed_areas':['work/','output/']},'help':{'topic':'environment'}})
        elif not read_only and not errors:
            errors.append({'operation_index':None,'method':None,'code':'invalid_request',
                'message':'output is required for edits/calculation; use work/<filename> or output/<filename>',
                'details':{'parameter':'output','allowed_areas':['work/','output/']},'help':{'topic':'environment'}})
        calculate_index = next((i for i,op in enumerate(admitted) if op['method']=='calculate'), None)
        if calculate_index is not None and len(admitted)>calculate_index+1 and not errors:
            # No sheet/range ambiguity or malformed trailing read may consume
            # an Excel lifecycle before admission is complete.
            from .workbook_streaming import StreamingWorkbook
            from .workbook_evidence_store import _resolve_sheet_name
            with StreamingWorkbook(src) as workbook:
                # Earlier admitted add_sheet operations are part of the staged
                # workbook. Validate names without opening Excel to discover them.
                names = list(workbook.sheet_names)
                for op in admitted[:calculate_index]:
                    if op['method']=='add_sheet':names.append(op['arguments']['name'])
                total = 0
                for index,op in enumerate(admitted[calculate_index+1:],calculate_index+1):
                    try:
                        args=op['arguments'];bounds=self._readback_bounds(args['address'])
                        total+=(bounds[2]-bounds[0]+1)*(bounds[3]-bounds[1]+1)
                        sheet,resolution=_resolve_sheet_name(names,args['sheet'])
                        if sheet is None:
                            raise WorkbookProtocolError('unknown_sheet',
                                'read sheet '+resolution+': '+args['sheet'], operation='read',
                                details={'requested_sheet':args['sheet'], 'available_sheets':names[:32],
                                    'available_sheet_count':len(names), 'available_sheets_truncated':len(names)>32})
                    except (WorkspaceRequestError, WorkbookProtocolError) as exc:
                        errors.append({'operation_index':index,'method':'read','code':'invalid_request',
                            'message':str(exc),'details':dict(getattr(exc,'details',{})),
                            'help':{'topic':'native','name':'read'}})
                if total > _READBACK_MAX_CELLS:
                    errors.append({'operation_index':None,'method':'read','code':'invalid_request',
                        'message':'calculate+read exceeds 262144 cells; select regions or read in Python',
                        'details':{},'help':{'topic':'native','name':'read'}})
        if errors:
            first=errors[0]
            raise WorkbookProtocolError(first['code'] if len(errors)==1 else 'native_preflight_failed',
                first['message'] if len(errors)==1 else f'{len(errors)} native operations failed preflight; none executed',
                operation=first['method'] if isinstance(first['method'],str) else '', origin='request', details={
                    'operation_index':first['operation_index'], 'execution_started':False,
                    'help':first['help'], **first['details'], 'errors':errors})
        operations = admitted
        if calculate_index is not None and calculate_index > 0:
            return self._edit_calculate_read(src, target, operations, read_modes,
                                             calculate_index, timeout_seconds, raw, snapshots)
        if operations[0]['method']=='calculate':
            if operations[0]['arguments']:
                result = self._calculate(src, target, timeout_seconds, operations[0]['arguments'])
            else:
                result = self._calculate(src, target, timeout_seconds)
            if result.get('status') == 'ok' and snapshots:
                result['readback'] = self._readback_outputs(snapshots)
            if result.get('status')=='ok' and len(operations)>1:
                if digest(target)!=self._calculations.get(str(target)):
                    result['read_after_calculation']={'status':'unavailable','reason':'calculated_version_changed'}
                    return result
                regions=[{'sheet':op['arguments']['sheet'],'address':op['arguments']['address'],
                    '_formulas':bool(op['arguments'].get('formulas'))} for op in operations[1:]]
                report=self._value_snapshot(target,regions,calculated=True,deliver=False)
                result['operations']=[{'method':'calculate','operation_index':0,
                    'result':{'status':'ok','reused':result.get('reused',False)}}]
                if report.get('status')=='available':
                    result['value_source']='calculated_copy'
                    result['workbook_sha256']=report['workbook_sha256']
                    for i,(region,keep_raw) in enumerate(zip(report['regions'],read_modes[1:]),1):
                        result['operations'].append({'method':'read','result':region['values'],
                            'workbook_sha256':report['workbook_sha256'],
                            'value_source':report['value_source'],
                            **self._native_read_identity(target,operations[i],i,
                                sheet=region['sheet'],address=region['address']),
                            **({'read_encoding':'raw'} if keep_raw else {})})
                else:
                    result['read_after_calculation']=report
                self._deduplicate_readback(result,operations)
                return self._snapshot_delivery(result)
            return result
        if all(op['method'] in NATIVE_SAVED_READ_METHODS for op in operations):
            # Version identity, not a remembered filename, is the reuse boundary.
            # Explicit live always retains the existing Excel backend. Explicit
            # saved is an OOXML/cache view and never claims recalculated values.
            current = digest(src)
            calculated = self._calculations.get(str(src)) == current
            if read_state=='saved' or (read_state is None and calculated):
                return self._saved_native_reads(src, operations, read_modes,
                                                 calculated=calculated, snapshots=snapshots)
        # Sheet names are package metadata, not live calculation state. Avoid
        # Excel only for this exact catalog-only request, never for value reads.
        if read_state!='live' and all(op['method']=='sheets' for op in operations):
            before=digest(src)
            wb=load_workbook(src,read_only=True,data_only=False)
            # Existing COM sheets() enumerates Worksheets, not chart sheets.
            try:names=[ws.title for ws in wb.worksheets]
            finally:wb.close()
            if digest(src)!=before:return error('source_changed','Native catalog source changed during read')
            result = {'execution':{'ok':True,'returncode':0},'committed':False,'submitted':False,
                    'read_only':True,'source':str(src.relative_to(self.root)),
                    'backend':'ooxml_catalog','operations':[{'method':'sheets','result':list(names)} for op in operations]}
            if snapshots:result['readback']=self._readback_outputs(snapshots)
            return result
        return self._execute_native_operations(src, target, operations, read_modes,
                                               timeout_seconds, raw, snapshots, read_only)

    def _saved_native_reads(self, src, operations, read_modes, *, calculated=False, snapshots=()):
        before=digest(src)
        regions=[{'sheet':op['arguments']['sheet'],'address':op['arguments']['address'],
                  '_formulas':bool(op['arguments'].get('formulas'))} for op in operations if op['method']=='read']
        total=sum((b[2]-b[0]+1)*(b[3]-b[1]+1)
                  for b in (self._readback_bounds(r['address']) for r in regions))
        if total>_READBACK_MAX_CELLS:
            raise WorkspaceRequestError('saved reads exceed 262144 cells; select regions or read in Python')
        # Snapshot determines provenance from the hash at its own read boundary,
        # not from our earlier eligibility check (an external editor may race).
        report=self._value_snapshot(src,regions,deliver=False)
        if report.get('status')!='available':return report
        if calculated and report['value_source']!='calculated_copy':
            return {'status':'unavailable','reason':'calculated_version_changed','model_actionable':False}
        names=[]
        if any(op['method']=='sheets' for op in operations):
            wb=load_workbook(src,read_only=True,data_only=False)
            try:names=[ws.title for ws in wb.worksheets]
            finally:wb.close()
        if digest(src)!=before:
            return {'status':'unavailable','reason':'source_changed','model_actionable':False}
        results=[]
        values=iter(report['regions'])
        for i,(op,keep_raw) in enumerate(zip(operations,read_modes)):
            if op['method']=='sheets':
                results.append({'method':'sheets','result':list(names),'operation_index':i})
                continue
            region=next(values)
            item={'method':'read',**self._native_read_identity(src,op,i,
                  sheet=region['sheet'],address=region['address'])}
            if region.get('status')=='unavailable':item.update(region)
            else:item['result']=region['values']
            if keep_raw:item['read_encoding']='raw'
            results.append(item)
        payload={'execution':{'ok':True,'returncode':0},'committed':False,'submitted':False,
                 'read_only':True,'backend':'ooxml_saved_values','value_source':report['value_source'],
                 'workbook_sha256':report['workbook_sha256'],
                 'operations':results}
        if snapshots:payload['readback']=self._readback_outputs(snapshots)
        return self._snapshot_delivery(payload)

    def _edit_calculate_read(self, src, target, operations, read_modes, index, timeout, raw, snapshots):
        """Compose existing executors, publishing only after all stages succeed.

        This is one tool call, NOT one Excel lifecycle: native editing and the
        isolated recalculator still use their respective established backends.
        """
        before=digest(src)
        started=time.monotonic(); budget=self.timeout(timeout)
        if budget<30:
            return error('calculation_budget_too_short','At least 30 seconds required; no editing started',
                         origin='infrastructure',actionable=False)
        directory=self.private/'native-sequence'/uuid.uuid4().hex
        directory.mkdir(parents=True)
        staged=directory/target.name
        try:
            prefix=operations[:index]
            result=self._execute_native_operations(src,staged,prefix,read_modes[:index],
                budget,raw,[],all(op['method'] in NATIVE_READ_ONLY_METHODS for op in prefix),public_target=target)
            if not result.get('execution',{}).get('ok') or 'error' in result:return result
            # A read-only prefix has not produced a draft.
            if not staged.exists():shutil.copyfile(src,staged)
            remaining=budget-(time.monotonic()-started)
            if remaining<30:
                return {'committed':False,**error('calculation_budget_too_short',
                    'Editing exhausted calculation budget; no workspace file published',origin='infrastructure',actionable=False)}
            calculation=self._calculate(staged,staged,remaining,
                                         operations[index]['arguments'],public_target=target)
            if calculation.get('status')!='ok':return {**calculation,'committed':False}
            tail=operations[index+1:]
            read_results=[]
            if tail:
                regions=[{'sheet':op['arguments']['sheet'],'address':op['arguments']['address'],
                          '_formulas':bool(op['arguments'].get('formulas'))} for op in tail]
                report=self._value_snapshot(staged,regions,calculated=True,deliver=False)
                if report.get('status')!='available' or any(r.get('status')=='unavailable' for r in report['regions']):
                    return {'committed':False,**error('staged_read_unavailable',
                        'Requested readback unavailable; no workspace file published',origin='artifact'),
                        'read_after_calculation':report}
                for i,(region,keep_raw) in enumerate(zip(report['regions'],read_modes[index+1:]),index+1):
                    read_results.append({'method':'read','result':region['values'],
                        'workbook_sha256':report['workbook_sha256'],
                        'value_source':report['value_source'],
                        **self._native_read_identity(target,operations[i],i,
                            sheet=region['sheet'],address=region['address']),
                        **({'read_encoding':'raw'} if keep_raw else {})})
            combined=[dict(item,operation_index=i) for i,item in enumerate(result.get('operations',[]))]
            combined+=[{'method':'calculate','operation_index':index,'result':{'status':'ok'}}]+read_results
            if len(json.dumps(combined,ensure_ascii=False,allow_nan=False).encode('utf8'))>_READBACK_MAX_BYTES:
                return {'committed':False,**error('readback_size_limit',
                    'Requested transaction results exceed snapshot limit; select regions or read in Python. No workspace file published.',
                    origin='artifact')}
            if digest(src)!=before:return error('source_changed','Source changed; staged transaction not published')
            self._replace(staged,target)
            self._calculations[str(target)]=digest(target)
            self._calculation_reports[str(target)]=copying.deepcopy(calculation['calculation'])
            result.pop('read_only',None)
            result.pop('source',None)
            result.update(committed=True,path=output_path(self.root,target),status='ok',
                workbook_sha256=self._calculations[str(target)],
                calculation=calculation['calculation'],value_source='calculated_copy',
                execution_stages=['native_edit','isolated_calculation','saved_readback'],
                operations=combined)
            if 'checks' in calculation:result['checks']=calculation['checks']
            if snapshots:result['readback']=self._readback_outputs(snapshots)
            self._deduplicate_readback(result,operations)
            return self._snapshot_delivery(result)
        finally:
            self._calculations.pop(str(staged),None)
            self._calculation_reports.pop(str(staged),None)
            # Keep private stage evidence for diagnosis. Never expose it as a
            # writable model path or as a submitted candidate.

    def _execute_native_operations(self, src, target, operations, read_modes,
                                   timeout_seconds, raw, snapshots, read_only, public_target=None):
        display_target=public_target or target
        try:
            operations = json.loads(json.dumps(operations, allow_nan=False))
        except (ValueError, TypeError) as exc:
            raise WorkspaceRequestError('Native operations must contain finite JSON arguments') from exc
        from .program_adapter import write_adapter_files
        from ..sandbox.python_runner import run_solution_script
        call_root = self.private / 'native' / uuid.uuid4().hex[:12]
        inp, out = call_root / 'input', call_root / 'output'
        inp.mkdir(parents=True); out.mkdir()
        before = digest(src)
        shutil.copyfile(src, inp / src.name)
        draft_name = target.name if target is not None else src.name
        code = ('import json\nimport tableflow_workbook\nfrom tableflow_task import outputs\n'
            f'operations={operations!r}\nresults=[]\n'
            f'with tableflow_workbook.open_workbook({src.name!r},{draft_name!r},commit={not read_only!r}) as w:\n'
            '    for op in operations:\n'
            '        value=getattr(w,op["method"])(**op["arguments"])\n'
            '        detail=w.last_operation_result\n'
            '        results.append({"method":op["method"],"result":value,**({"operation_result":detail} if detail!=value else {})})\n'
            'outputs.joinpath("operations.json").write_text(json.dumps(results,default=str),encoding="utf-8")\n')
        wrapper, _ = write_adapter_files(call_root / 'program', code)
        seconds = self.timeout(timeout_seconds)
        completed = run_solution_script(script_path=wrapper, input_dir=inp, output_dir=out,
            timeout_sec=seconds, total_timeout_sec=seconds, sandbox_enabled=True,
            workbook_recalculation_mode='off',
            **({'task_excel_host':self._task_excel_host} if self._task_excel_host is not None else {}))
        payload = {'execution': {'ok': completed.ok, 'returncode': completed.returncode,
            'stdout': completed.stdout, 'stderr': completed.stderr, 'event': completed.execution_event},
            'committed': False, 'submitted': False}
        if not completed.ok:
            from .execution_events import normalize_execution_event
            event=normalize_execution_event(completed.execution_event)
            origin=event['origin']
            if origin in {'external_infrastructure','provider'}:origin='infrastructure'
            if origin == 'none':origin='unknown'
            cause=event.get('cause_evidence') or {}
            primary={key:cause[key] for key in ('method','error_type','message','native_exception','protocol_error') if key in cause}
            reason=primary.get('message')
            if not reason and isinstance(primary.get('native_exception'),dict):
                reason=primary['native_exception'].get('description') or primary['native_exception'].get('message')
            message='Native execution failed; no workspace file published. See execution stderr/event.'
            if reason:
                message=f"Native {primary.get('method') or 'execution'} failed: {str(reason)[:400]}. No workspace file published."
            failure=error(event['code'] if event['code'] not in {'unknown',''} else 'native_execution_failed',
                message,
                origin=origin,actionable=event['model_actionable'],phase=event['stage'],
                recovery_action=event['recovery_action'],safe_to_retry=event['safe_to_retry'],
                **({'primary_failure':primary} if primary else {}))
            if origin=='unknown':failure['status']='blocked'
            return {**payload,**failure}
        if completed.ok:
            self._native_verification = 'operation_succeeded'
            if digest(src) != before:
                return error('source_changed', 'Native source changed during operation; draft not published')
            # This file is emitted by the bridge, not a model request. A missing
            # or malformed receipt must not teach the model to change valid args.
            receipt=out / 'operations.json'
            try:
                results=json.loads(receipt.read_text(encoding='utf-8'))
            except (FileNotFoundError,json.JSONDecodeError,UnicodeError) as exc:
                return {**payload,**error('native_receipt_invalid',f'{type(exc).__name__}: {exc}',
                    origin='harness',actionable=False,phase='native_receipt',safe_to_retry=None)}
            except OSError as exc:
                return {**payload,**error('native_receipt_unreadable',f'{type(exc).__name__}: {exc}',
                    origin='infrastructure',actionable=False,phase='native_receipt',safe_to_retry=None)}
            if not isinstance(results,list) or not all(isinstance(item,dict) for item in results):
                return {**payload,**error('native_receipt_invalid','Bridge operations.json must be an array of result objects',
                    origin='harness',actionable=False,phase='native_receipt',safe_to_retry=None)}
            if len(results)!=len(operations) or any(item.get('method')!=op['method']
                    for item,op in zip(results,operations)):
                return {**payload,**error('native_receipt_invalid',
                    'Bridge result count/order does not match admitted operations; no workspace file published',
                    origin='harness',actionable=False,phase='native_receipt',safe_to_retry=None)}
            for i,(item,op,keep_raw) in enumerate(zip(results,operations,read_modes)):
                item['operation_index']=i
                if op['method']=='read':
                    item.update(self._native_read_identity(src if read_only else display_target,op,i))
                    if keep_raw:item['read_encoding']='raw'
            if raw:payload['read_encoding']='raw'
            if read_only:
                # The service may save its private draft while closing. Never
                # publish that round trip over source or the requested output.
                payload.update(read_only=True, source=output_path(self.root,src), operations=results)
            else:
                failure=self._native_package_failure(out / target.name,display_target,operations[-1]['method'])
                if failure:return {**payload,**failure}
                if digest(src)!=before:
                    return {**payload,**error('source_changed','Native source changed before publication; draft not published')}
                self._replace(out / target.name, target)
                payload.update(committed=public_target is None, path=output_path(self.root,display_target), operations=results)
            if snapshots:payload['readback']=self._readback_outputs(snapshots)
        self._deduplicate_readback(payload,operations)
        return payload

    def _deduplicate_readback(self, payload, operations):
        """Exact inline value aliases only; keep all metadata and formula views.

        No inferred equality, counts or business summaries. Source, rectangle,
        view and actual matrix must all agree. Large snapshot text is untouched.
        """
        results=payload.get('operations',[])
        for snapshot in payload.get('readback',[]):
            version=self._receipt_version(snapshot)
            if not version:continue
            for region in snapshot.get('regions',[]):
                if 'values' not in region:continue
                for i,(op,item) in enumerate(zip(operations,results)):
                    if op['method']!='read' or op['arguments'].get('formulas'):continue
                    if (self._receipt_version(item)!=version
                            or item.get('value_source')!=snapshot.get('value_source')
                            or item.get('source')!=snapshot.get('path')
                            or item.get('sheet')!=region.get('sheet')
                            or item.get('address')!=region.get('address')
                            or json.dumps(item.get('result'),ensure_ascii=False,allow_nan=False)
                               !=json.dumps(region['values'],ensure_ascii=False,allow_nan=False)):continue
                    region.pop('values')
                    region['values_from']=f'/operations/{i}/result'
                    region['values_encoding']='same_as_referenced_read (raw matrix or lossless sparse encoding)'
                    break

    def _calculate(self, src, target, timeout, checks=None, public_target=None):
        from .excel_recalculation import recalculate_workbook_copies
        before = digest(src)
        if src == target and self._calculations.get(str(src)) == before:
            previous = copying.deepcopy(self._calculation_reports.get(str(src)))
            if previous is not None:
                # Retain prior value/iteration/cycle evidence, but do not count
                # historical waiting/execution again as work in this reused call.
                if 'queue_wait_seconds' in previous:previous['queue_wait_seconds']=0.0
                if 'stage_timings' in previous:previous['stage_timings']=[]
                for item in previous.get('items',[]):
                    if isinstance(item,dict) and isinstance(item.get('calculation'),dict):
                        item['calculation'].pop('calculation_seconds',None)
            return {'status': 'ok', 'reused': True, 'path': output_path(self.root, public_target or target),
                    'workbook_sha256':before,
                    **({'calculation':previous} if previous is not None else {}),
                    **self._calculation_readback(target, checks)}
        folder = self.private / 'calculate' / uuid.uuid4().hex
        folder.mkdir(parents=True)
        copy = folder / target.name
        shutil.copyfile(src, copy)
        seconds = self.timeout(timeout)
        if seconds < 30:
            return error('calculation_budget_too_short', 'Existing Excel worker requires at least 30 seconds; no calculation started',
                         origin='infrastructure', actionable=False)
        result = recalculate_workbook_copies([copy], timeout_sec=seconds,
            queue_timeout_sec=seconds,
            **({'task_excel_host':self._task_excel_host.ensure(seconds)} if self._task_excel_host is not None else {}))
        if result.get('status') == 'available' and result.get('processed') == 1 and digest(src) == before:
            self._native_verification = 'operation_succeeded'
            failure=self._native_package_failure(copy,public_target or target,'calculate')
            if failure:return failure
            if digest(src)!=before:
                return error('source_changed','Calculation source changed before publication; draft not published')
            # Read the calculated private copy before publishing, especially when
            # baseline is the same writable file as the target. No source mutation.
            diagnostics = self._calculation_readback(copy, checks)
            if digest(src)!=before:
                return error('source_changed','Calculation source changed during readback; draft not published')
            self._replace(copy, target)
            self._calculations[str(target)] = digest(target)
            self._calculation_reports[str(target)] = copying.deepcopy(result)
            return {'status': 'ok', 'path': output_path(self.root, public_target or target),
                    'workbook_sha256':self._calculations[str(target)], 'calculation': result, **diagnostics}
        return error('calculation_failed', 'Excel calculation did not produce an accepted result',
                     origin='infrastructure', actionable=False, calculation=result)

    def _focus_snapshot(self, calculated, requests):
        from .focus_observation import normalize_focus, page_regions
        regions = normalize_focus(requests, self._readback_bounds)
        selected, following, _ = page_regions(regions, 0, self._readback_bounds)
        if following is None:
            report = self._value_snapshot(calculated, selected, calculated=True, deliver=False)
            report['complete'] = True
            return self._snapshot_delivery(report)
        # A later edit to output/ must never change an already returned page.
        version = digest(calculated)
        data_handle = 'focusdata_' + version
        frozen = self._logs.get(data_handle)
        if frozen is None:
            frozen = self.private / ('focus-data-' + version + '.xlsx')
            shutil.copyfile(calculated, frozen)
            if digest(frozen) != version or digest(calculated) != version:
                raise WorkspaceRequestError('Calculated focus source changed during snapshot')
            self._logs[data_handle] = frozen
        identity = 'focus_' + uuid.uuid4().hex
        plan = self.private / ('focus-plan-' + uuid.uuid4().hex + '.json')
        plan.write_text(json.dumps({'version':1,'regions':regions,'data_handle':data_handle,
                                    'workbook_sha256':version}, ensure_ascii=False), encoding='utf8')
        self._logs[identity] = plan
        return self._snapshot_delivery(self._focus_page(identity, 0))

    def _focus_page(self, identity, offset):
        """Continue a bounded observation of immutable calculated bytes, never Excel."""
        from .focus_observation import page_regions
        plan = json.loads(self._logs[identity].read_text(encoding='utf8'))
        if plan.get('version') != 1:
            raise WorkspaceRequestError('Unsupported focus snapshot version')
        data = self._logs.get(plan['data_handle'])
        if data is None or digest(data) != plan['workbook_sha256']:
            return {'status':'unavailable','reason':'focus_snapshot_changed','model_actionable':False}
        try:
            regions, following, count = page_regions(plan['regions'], offset, self._readback_bounds)
        except ValueError as exc:
            raise WorkspaceRequestError(str(exc)) from exc
        report = self._value_snapshot(data, regions, calculated=True, deliver=False)
        if report.get('status') != 'available':return report
        report.update(complete=following is None, cell_offset=offset,
                      returned_cell_occurrences=count)
        if following is not None:report['next_cursor'] = identity + ':' + str(following)
        return report

    def _calculation_readback(self, calculated, checks):
        """Opt-in facts from a successfully calculated version, not a verdict.

        Diagnostics are independent of publication. Failure is explicitly unknown,
        never evidence of model error or a reason to discard successful calculation.
        Remaining inspection data stays available through immutable page/text cursors.
        """
        if not checks or not (checks.get('focus_cells') or checks.get('baseline')):
            return {}
        from .workbook_evidence_store import WorkbookEvidenceStore
        store, details, summary = WorkbookEvidenceStore(), {}, {'advisory': True}
        if checks.get('focus_cells'):
            try:
                report = self._focus_snapshot(calculated, checks['focus_cells'])
                details['focus'] = report
                summary['focus'] = report
            except Exception as exc:
                details['focus_failure'] = {'exception_type':type(exc).__name__, 'message':str(exc)}
                summary['focus'] = {'status': 'unavailable', 'origin': 'harness',
                    'model_actionable': False, 'exception_type': type(exc).__name__}
        if checks.get('baseline'):
            try:
                report = store.compare_formula_topology(self.path(checks['baseline']), calculated)
                details['topology'] = report
                summary['topology'] = {k: v for k, v in report.items() if k in {
                    'applicable','reason','source_cycle_count','candidate_cycle_count','new_cycle_count',
                    'source_unresolved_reference_count','candidate_unresolved_reference_count',
                    'source_iterative_calculation_enabled','candidate_iterative_calculation_enabled'}}
                components = report.get('new_cycle_components', [])
                summary['topology']['new_cycle_components'] = [c[:8] for c in components[:3]]
                summary['topology']['components_truncated'] = bool(
                    report.get('new_cycle_components_truncated') or report.get('new_cycle_component_cells_truncated')
                    or len(components) > 3 or any(len(c) > 8 for c in components))
                # The comparison has already built/cached these canonical
                # indexes. Reuse them only for an explicitly requested baseline,
                # never add an automatic full-workbook graph to ordinary reads.
                if report.get('applicable') and components:
                    from .workbook_evidence_store import _normalize_cell_request
                    original_index = store._formula_index(self.path(checks['baseline']))
                    candidate_index = store._formula_index(calculated)
                    evidence = []
                    for component in components:
                        keys = {_normalize_cell_request(c) for c in component}
                        keys = {(s.casefold(),c) for s,c in keys if s is not None}
                        for display in component:
                            sheet, address = _normalize_cell_request(display)
                            key = (sheet.casefold(),address)
                            current = candidate_index.formulas.get(key)
                            previous = original_index.formulas.get(key)
                            if current is not None:
                                evidence.append({'cell':display,'formula':current.formula,
                                    'baseline_formula':previous.formula if previous else None,
                                    'changed':previous is None or previous.formula!=current.formula,
                                    'cycle_precedents':[
                                        candidate_index.formulas[k].sheet+'!'+k[1]
                                        for k in current.references if k in keys and k in candidate_index.formulas]})
                    details['cycle_formula_evidence'] = evidence
                    summary['topology']['cycle_formula_evidence'] = [
                        dict(e,formula=e['formula'][:256],
                            baseline_formula=e['baseline_formula'][:256] if e['baseline_formula'] else e['baseline_formula'],
                            cycle_precedents=e['cycle_precedents'][:8]) for e in evidence[:8]]
                    summary['topology']['formula_evidence_truncated'] = len(evidence)>8 or any(
                        len(e['formula'])>256 or len(e['baseline_formula'] or '')>256 or len(e['cycle_precedents'])>8
                        for e in evidence[:8])
                summary['topology']['limits'] = 'Static supported A1 references only; dynamic/unsupported references and intentional iterative models need interpretation. No automatic blocker.'
            except Exception as exc:
                details['topology_failure'] = {'exception_type':type(exc).__name__, 'message':str(exc)}
                summary['topology'] = {'status': 'unavailable', 'origin': 'harness',
                    'model_actionable': False, 'exception_type': type(exc).__name__}
        path = self.private / ('calculation-check-' + uuid.uuid4().hex + '.json')
        try:
            path.write_text(json.dumps(details, ensure_ascii=False, default=str), encoding='utf8')
        except OSError as exc:
            summary['diagnostic_storage'] = {'status': 'unavailable', 'origin': 'infrastructure',
                                             'exception_type': type(exc).__name__}
        else:
            handle = 'log_' + uuid.uuid4().hex
            self._logs[handle] = path
            # Focus-only, complete values are already fully public. Retain a
            # cursor for topology evidence, failures or incomplete snapshots.
            focus=summary.get('focus',{})
            if (checks.get('baseline') or focus.get('status')!='available'
                or focus.get('complete') is False or any(
                    r.get('status')=='unavailable' or r.get('error_cells')
                    for r in focus.get('regions',[]) if isinstance(r,dict))):
                summary['diagnostic_cursor'] = handle + ':0'
        return {'checks': summary}

    def _native_package_failure(self, draft, target, method):
        """Classify only the known publication boundary, not arbitrary exceptions.

        A missing promised artifact is observable; an OS access error is not
        evidence of invalid model parameters. Keep previous workspace files.
        """
        try:
            validate_workbook_package(draft)
        except (FileNotFoundError,zipfile.BadZipFile,ElementTree.ParseError,ValueError) as exc:
            return {'committed':False,**error('invalid_artifact',f'{type(exc).__name__}: {exc}',origin='artifact',
                path=output_path(self.root,target),phase='artifact_validation',
                artifact_missing=isinstance(exc,FileNotFoundError),help={'topic':'native','name':method})}
        except OSError as exc:
            return {'committed':False,**error('artifact_unreadable',f'{type(exc).__name__}: {exc}',origin='infrastructure',
                actionable=False,path=output_path(self.root,target),phase='artifact_validation',
                safe_to_retry=None)}
        return None

    @staticmethod
    def _replace(source, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name('.' + target.name + '.' + uuid.uuid4().hex + '.tmp')
        shutil.copyfile(source, temporary)
        temporary.replace(target)

    def run_shell(self, command, timeout_seconds=None):
        return self.shell.run(command, self.timeout(timeout_seconds))

    def submit_artifacts(self, paths=None, source='tool', request_id=None, *, review=False, candidate_id=None, readback=None):
        with self._submission_lock:
            if type(review) is not bool:raise WorkspaceRequestError('review must be a boolean')
            if candidate_id is not None and (not isinstance(candidate_id,str) or not candidate_id):
                raise WorkspaceRequestError('candidate_id must be a returned candidate identifier')
            if candidate_id is not None and paths is not None:
                raise WorkspaceRequestError('Choose candidate_id or paths, not both')
            if readback is not None and not review:
                raise WorkspaceRequestError('readback requires review=true; receive results before final submission')
            snapshots = self._validate_readback(readback) if readback is not None else []
            snapshots = [dict(r,path=output_path(self.root,self.path(r['path'],exists=False))) for r in snapshots]
            if candidate_id is not None:
                candidate = self._candidates.get(candidate_id)
                if candidate is None:return error('unknown_candidate','Use an identifier returned by submit(review=true)')
                if self.submission:return error('already_submitted','A final submission is already sealed')
                if any(digest(p) != candidate['sha256'][Path(p).name] for p in candidate['paths']):
                    return error('candidate_changed','Private candidate no longer matches its sealed hashes',origin='harness',actionable=False)
                self.assert_inputs()
                if review:return self._candidate_review(candidate_id,candidate,snapshots)
                return self._accept_submission(dict(candidate,source=source,request_id=request_id,
                    explicit=source!='stop_recovery',recovered_submission=source=='stop_recovery',candidate_id=candidate_id))
            return self._submit_artifacts(paths, source, request_id, review=review, snapshots=snapshots)

    def _submit_artifacts(self, paths=None, source='tool', request_id=None, *, review=False, snapshots=None):
        contract = self.task.output_artifact_contract
        if paths is None:
            if len(contract.required_names) != 1:
                return error('paths_required', 'Select the output files to submit')
            paths = ['output/' + contract.required_names[0]]
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
            raise WorkspaceRequestError('paths must be a nonempty array of workspace paths')
        if self.submission:
            if review:return error('already_submitted','Final submission has ended this task')
            requested = [output_path(self.root, self.path(p, area=('work','output'), exists=False)) for p in paths]
            if sorted(requested) != sorted(self.submission['workspace_paths']):
                return error('already_submitted', 'A different artifact set cannot replace the accepted submission')
            return {'status': 'accepted', 'submission': {'names': [Path(p).name for p in requested],
                    'correctness_verified': False}, 'idempotent': True}
        names, artifacts = [], []
        for value in paths:
            try:
                path = self.path(value, area=('work','output'))
            except WorkspaceRequestError as exc:
                return error('output_missing_or_unauthorized', exc, path=value, parameter='paths', allowed_areas=['work/','output/'])
            if path.name.casefold() in {n.casefold() for n in names}:
                return error('duplicate_output_name', 'Submitted filenames must be unique')
            names.append(path.name); artifacts.append(path)
        if len(paths) < contract.minimum_count or set(contract.required_names) - set(names):
            missing=sorted(set(contract.required_names)-set(names))
            return error('output_contract_not_met', f'Missing required filenames: {missing}; minimum count: {contract.minimum_count}; supplied: {names}',
                missing_names=missing, minimum_count=contract.minimum_count, supplied_names=names)
        if snapshots and any(r['path'] not in [output_path(self.root,p) for p in artifacts] for r in snapshots):
            raise WorkspaceRequestError('Candidate readback paths must belong to the reviewed artifact set')
        folder = self.private / 'submissions' / uuid.uuid4().hex
        folder.mkdir(parents=True)
        # Validate the sealed copy, not an earlier version of a mutable file.
        copies, hashes = [], {}
        for path in artifacts:
            if not path.stat().st_size:
                return error('empty_output', 'Output file is empty', path=output_path(self.root, path))
            copy = folder / path.name
            before = digest(path)
            shutil.copyfile(path, copy)
            if before != digest(copy) or before != digest(path):
                return error('output_changed', 'Output changed during submission; please retry after writes finish')
            try:
                kind = contract.kind.value
                if kind == 'workbook' and copy.suffix.lower() not in OOXML_SUFFIXES:
                    raise WorkspaceRequestError('Output must be an OOXML workbook')
                if kind == 'csv' and copy.suffix.lower() not in {'.csv', '.tsv'}:
                    raise WorkspaceRequestError('Output must be CSV or TSV')
                if copy.suffix.lower() in OOXML_SUFFIXES:
                    validate_workbook_package(copy)
                    wb = load_workbook(copy, read_only=True, data_only=False)
                    wb.close()
                elif copy.suffix.lower() in {'.csv', '.tsv'}:
                    with copy.open(encoding='utf-8-sig', newline='') as stream:
                        for _ in csv.reader(stream, delimiter='\t' if copy.suffix.lower() == '.tsv' else ','):
                            pass
            except (zipfile.BadZipFile, ElementTree.ParseError, ValueError, TypeError,
                    KeyError, UnicodeError, csv.Error) as exc:
                return error('invalid_artifact', f'{type(exc).__name__}: {exc}',
                             origin='artifact', path=output_path(self.root, path))
            copies.append(copy); hashes[copy.name] = digest(copy)
        if self.preserve_targets:
            from .candidate_probe import _declared_preserve_violations
            for input_path in self.inputs.values():
                targets = [t for t in self.preserve_targets if t['workbook'] == input_path.name]
                if not targets:
                    continue
                name = self.output_bindings.get(input_path.name)
                if name is None and len(copies) == 1:
                    name = copies[0].name
                choices = [p for p in copies if p.name == name]
                if len(choices) != 1:
                    return error('preservation_output_ambiguous', 'Caller output_bindings must identify the protected output')
                wb = load_workbook(choices[0], read_only=True, data_only=False)
                try:
                    missing = [t['sheet'] for t in targets if t['sheet'] not in wb.sheetnames]
                finally:
                    wb.close()
                if missing:
                    return error('preserved_sheet_missing', 'Protected sheets are missing: ' + repr(missing), origin='artifact')
                violations = _declared_preserve_violations(input_path, choices[0], targets)
                if violations:
                    for item in violations:
                        item['code'] = 'caller_preserve_range_changed'
                        item['proof'] = 'Exact caller preservation constraint changed'
                    return error('caller_preservation_violation', 'Caller-protected facts changed',
                                 origin='artifact', violations=violations)
        self.assert_inputs()
        proposal = {'paths': [str(p) for p in copies], 'sha256': hashes,
            'workspace_paths': [output_path(self.root, p) for p in artifacts],
            'explicit': source != 'stop_recovery', 'source': source, 'request_id': request_id,
            'recovered_submission': source == 'stop_recovery',
            'rerun': False, 'correctness_verified': False}
        if review:
            identity = 'candidate_' + uuid.uuid4().hex
            self._candidates[identity] = proposal
            (folder/'candidate.json').write_text(json.dumps(dict(proposal,candidate_id=identity)),encoding='utf8')
            return self._candidate_review(identity,proposal,snapshots or [])
        return self._accept_submission(proposal)

    def _candidate_review(self, identity, proposal, requests):
        mapping = dict(zip(proposal['workspace_paths'], map(Path,proposal['paths'])))
        if any(r['path'] not in mapping for r in requests):
            raise WorkspaceRequestError('Candidate readback paths must belong to the reviewed artifact set')
        result = {'status':'reviewed','candidate_id':identity,'names':[Path(p).name for p in proposal['paths']],
            'submitted':False,'correctness_verified':False,
            'next':'Continue editing or submit the intended workspace files with submit(paths=[...]).'}
        if requests:result['readback']=self._readback_outputs(requests,snapshots=mapping)
        return result

    def _accept_submission(self, proposal):
        destination = self.private / 'submission.json'
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(json.dumps(proposal), encoding='utf-8')
        temporary.replace(destination)
        self.submission = proposal
        return {'status': 'accepted', 'submission': {'names': [Path(p).name for p in proposal['paths']], 'correctness_verified': False}}

    def close(self):
        try:
            self.shell.close()
        finally:
            try:
                self._stop_reader()
            finally:
                if self._task_excel_host is not None:
                    self._task_excel_host.close()

    def save_recovery_state(self):
        """Called after workers stop; no per-tool workbook hashing or model tax."""
        with self._lock, self._submission_lock:
            self.assert_inputs()
            def describe(path):
                path=Path(path)
                for node in (path,*path.parents):
                    if node.is_symlink() or getattr(node,'is_junction',lambda:False)():
                        raise WorkspacePolicyError('Checkpoint links are not supported')
                relative=path.resolve().relative_to(self.run_dir).as_posix()
                return {'path':relative,'sha256':digest(path)}
            files={}
            for folder in ('work','output'):
                for path in (self.root/folder).rglob('*'):
                    if path.is_symlink() or getattr(path,'is_junction',lambda:False)():
                        raise WorkspacePolicyError('Checkpoint links are not supported')
                    if path.is_file():files[path.relative_to(self.root).as_posix()]=describe(path)
            logs={key:describe(path) for key,path in self._logs.items()}
            reader_snapshots={path.name:describe(path)
                for path in (self.private/'observations/observations').glob('obs_*.json')
                if re.fullmatch(r'obs_[1-9][0-9]*(?:\.delivery)?\.json',path.name)}
            calculations={}
            for name, expected in self._calculations.items():
                path=self.path(name,exists=False)
                if path.is_file() and digest(path)==expected:
                    calculations[output_path(self.root,path)]={'sha256':expected,
                        'report':self._calculation_reports.get(name)}
            candidates=copying.deepcopy(self._candidates)
            for proposal in candidates.values():
                proposal['files']=[describe(p) for p in proposal.pop('paths')]
            payload={'version':1,'input_hashes':self.input_hashes,
                'task':self.task.task_objective,'files':files,'logs':logs,
                'calculations':calculations,'candidates':candidates,'events':self.events,
                'reader_snapshots':reader_snapshots,
                'public_versions':dict(self._public_versions),
                'workspaces':[str(self.root),*getattr(self,'_restored_workspaces',[])]}
            target=self.private/'WORKSPACE_CHECKPOINT.json'
            temporary=target.with_suffix('.tmp')
            temporary.write_text(json.dumps(payload,ensure_ascii=False),encoding='utf8')
            temporary.replace(target)
            return payload

    def restore_recovery_state(self, source):
        """Restore into a fresh owner; reject changed data before copying anything.

        No processes/COM handles or claimed submission are restored. Private
        evidence is copied, not linked to a mutable old execution directory.
        """
        source=Path(source).resolve()
        if source==self.run_dir:raise WorkspaceRequestError('Continuation must use a new run directory')
        state=json.loads((source/'private/WORKSPACE_CHECKPOINT.json').read_text(encoding='utf8'))
        if state.get('version')!=1 or state.get('input_hashes')!=self.input_hashes or state.get('task')!=self.task.task_objective:
            raise WorkspaceRequestError('Checkpoint task/input identity mismatch')
        if any(next((self.root/folder).iterdir(),None) is not None for folder in ('work','output')):
            raise WorkspaceRequestError('Continuation requires an empty writable workspace')
        versions = state.get('public_versions', {})
        if (not isinstance(versions, dict)
                or any(not isinstance(k,str) or not re.fullmatch(r'[0-9a-f]{64}',k)
                    or not isinstance(v,str) or not re.fullmatch(r'workbook_v[1-9][0-9]*',v)
                    for k,v in versions.items())
                or set(versions.values()) != {'workbook_v'+str(i) for i in range(1,len(versions)+1)}):
            raise WorkspaceRequestError('Invalid public version identity mapping')
        checked={}
        def validate(item):
            relative=Path(item['path'])
            if relative.is_absolute() or '..' in relative.parts:
                raise WorkspaceRequestError('Invalid checkpoint path')
            path=source/relative
            for node in (path,*path.parents):
                if node.is_symlink() or getattr(node,'is_junction',lambda:False)():
                    raise WorkspaceRequestError('Checkpoint links are not supported')
            if not path.resolve().is_relative_to(source) or digest(path)!=item['sha256']:
                raise WorkspaceRequestError('Checkpoint content changed: '+str(relative))
            checked[item['path']]=path
        for item in list(state['files'].values())+list(state['logs'].values())+list(state['reader_snapshots'].values()):validate(item)
        if any(not re.fullmatch(r'obs_[1-9][0-9]*(?:\.delivery)?\.json',name) for name in state['reader_snapshots']):
            raise WorkspaceRequestError('Invalid reader snapshot name')
        for proposal in state['candidates'].values():
            for item in proposal['files']:validate(item)
        # Validate targets before any writes too, including malformed manifests.
        destinations={name:self.path(name,exists=False,area=('work','output')) for name in state['files']}
        for name,entry in state['calculations'].items():
            if name not in state['files'] or entry['sha256']!=state['files'][name]['sha256']:
                raise WorkspaceRequestError('Checkpoint calculation identity mismatch')
        for name,item in state['files'].items():
            target=destinations[name];target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(checked[item['path']],target)
        folder=self.private/'restored';folder.mkdir(exist_ok=True)
        copied={}
        def private_copy(item):
            key=item['path']
            if key not in copied:
                # Retain snapshot basename for its encoding detection.
                target=folder/hashlib.sha256(key.encode()).hexdigest()[:16]/Path(key).name
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(checked[key],target);copied[key]=target
            return copied[key]
        self._logs={key:private_copy(item) for key,item in state['logs'].items()}
        self._public_versions=dict(versions)
        for name,item in state['reader_snapshots'].items():
            target=self.private/'observations/observations'/name
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(checked[item['path']],target)
        for name,entry in state['calculations'].items():
            target=destinations[name]
            self._calculations[str(target)]=entry['sha256']
            self._calculation_reports[str(target)]=entry['report']
        for identity,proposal in state['candidates'].items():
            proposal=dict(proposal);proposal['paths']=[str(private_copy(item)) for item in proposal.pop('files')]
            self._candidates[identity]=proposal
        self.events=copying.deepcopy(state['events'])
        self._restored_workspaces=state['workspaces']
        self.assert_inputs()
        return {'files':len(destinations),'logs':len(self._logs),'calculations':len(self._calculations)}


def output_path(root, path):
    return Path(path).relative_to(root).as_posix()
