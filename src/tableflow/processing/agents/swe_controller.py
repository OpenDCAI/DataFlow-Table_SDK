"""TableFlow deployment adapter for the actual SWE-Agent DefaultAgent loop."""
from __future__ import annotations

import asyncio
import base64
import contextvars
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
import types
import uuid
from dataclasses import asdict, replace

os.environ.setdefault('LITELLM_LOCAL_MODEL_COST_MAP', 'True')
# SWE's import validates these configurable resource directories. Our named
# tools are generated per task, not installed from an upstream global tools/.
_RESOURCES = Path(__file__).resolve().parents[1] / 'runtime' / 'swe_resources'
for _key, _folder in (('CONFIG', 'config'), ('TOOLS', 'tools'), ('TRAJECTORY', 'trajectories')):
    os.environ.setdefault('SWE_AGENT_' + _key + '_DIR', str(_RESOURCES / _folder))

from ..runtime.swe_workspace import WorkspaceOwner, error
from ..runtime.results import StandaloneRunResult

SYSTEM = '''Solve table tasks in a persistent workspace. Input is read-only; write to work/ or output/. Modify only what the task requires; preserve other values, blanks, formulas, formats and objects. Keep diagnostic labels/check rows out of deliverables. Do not read host files, repositories, historical results, answers or evaluators.

Recommended workflow (optional): Inspect → Plan → Implement → Execute → Verify → Submit; skip or reorder as needed. Files persist; Python/shell variables do not.

run_python: read, compute or edit; print relevant results/coordinates/labels. Optional readback reads saved output values after success, without rerunning or calculating.
openpyxl read_only=True: use iter_rows for a rectangle; repeated ws.cell() reparses XML and is very slow.
shell: commands in the advertised dialect (host permissions; not a sandbox).
table_native: prefer for requested Excel objects; batch edits. Edits publish on success; reads never publish. A native read does not force recalculation. For fresh values calculate a writable copy explicitly, then read it, or use focus_cells in that call. If calculation reports a circular reference, trace dependencies and correct only unintended cycles; preserve intentional iteration.
table_observe: continue saved output cursors, not new queries.
table_help: advanced native options/examples or environment details.
submit: validate/seal existing files without rerunning; repair rejections here. Multiple tool calls run in order. Receive results before deciding to finalize.

Print necessary evidence, not whole tables by default. Full-range reads remain allowed; save or continue large output. data_only=True reads saved formula caches, possibly stale or missing; never save that workbook. Even ordinary openpyxl load/save clears formula caches without calculating: if current formula values are needed, calculate the saved writable copy with table_native. Readback marks missing caches unavailable and typed-empty caches ambiguous (empty or uncached), not a known blank. A summary table is not a PivotTable; static fill is not conditional formatting; deleting rows is not AutoFilter. Python remains available for unsupported operations. Check requested periods/blocks against labels/formulas; investigate unexpected blanks/errors without replacing legitimate blanks or iterative models. Execution and submission success are not semantic correctness.'''

# Generate upstream tool definitions from one table. Nested query/native schemas
# remain in the existing registry/help rather than duplicated here.
TOOL_SPEC = {
    'run_python': ('Execute code or saved script, not both. Compute counts/sums/selections in code; print results or relevant coordinates/labels/formulas. Files persist; large complete output can be saved or continued by cursor.',
        [('code','string',False,'Inline Python source; use code or script, not both.'),
         ('script','string',False,'Existing work/*.py.'),
         ('timeout_seconds','integer',False,'Configured limit.'),
         ('readback','array',False,'Optional {path,sheet,address} saved output values; no recalculation.')]),
    'shell': ('Run a noninteractive command in the stated dialect, from the workspace. Shell submit uses the same validation as submit.',
        [('command','string',True,'Noninteractive command in the advertised shell dialect.'),
         ('timeout_seconds','integer',False,'Configured limit.')]),
    'table_native': ('Excel objects/engine; existing source, output required for edits/calculation. Operations are {method,arguments}. read(sheet,address,formulas?); write(sheet,address,matrix,formulas?) uses address, not range; formulas is boolean. chart(sheet,name,kind,series=[{sheet,x,y,name?}]) uses equal A1 x/y vectors without headers; kind=column/bar/line/scatter/pie/area. format(sheet,address,fill?,conditional_formula?,...) supports conditional formatting; filter(sheet,address,field,criteria?) uses one-based field. pivot(sheet,name,source_sheet,source_range,destination,rows?,columns?,values=[{field,aggregate}]) uses source headers; add_sheet(name,position) first if destination sheet is absent. sheets, update_chart, chart_info, format_info, objects, copy_range, edit_axis remain available; advanced options: table_help(topic="native",name=method). Batch edits→calculate→read; at most one calculate, only reads after it. Optional calculate focus_cells=["Data!B2"]. Read does not force recalculation. Unchanged calculated read/sheets reuse saved values; read_state="saved" supports read/sheets without Excel (caches may be stale), "live" explicitly uses Excel including object state. raw=true keeps matrices; otherwise sparse encoding preserves shape/null/coordinates. Examples use existing sheet Data. Full call: {"source":"input/book.xlsx","output":"work/draft.xlsx","operations":[{"method":"chart","arguments":{"sheet":"Data","name":"Sales","kind":"scatter","series":[{"sheet":"Data","x":"A2:A10","y":"B2:B10"}]}}]}. Full call: {"source":"work/draft.xlsx","output":"output/result.xlsx","operations":[{"method":"calculate"}]}.',
        [('source','string',True,'Existing input/, work/ or output/ workbook.'),
         ('operations','array',True,'Ordered {method, arguments} objects. sheets/calculate may omit arguments.'),
         ('output','string',False,'Edits/calculation require work/ or output/ destination; may equal a writable source. Omit for read-only operations.'),
         ('raw','boolean',False,'Keep original read matrices rather than lossless sparse encoding.'),
         ('read_state','string',False,'Read-only calls: saved supports read/sheets without Excel (caches may be stale); live uses Excel. Omit: reuse unchanged calculated read/sheets, otherwise Excel.'),
         ('readback','array',False,'Optional {path,sheet,address} saved values after success; no extra calculation.'),
         ('timeout_seconds','integer',False,'Configured limit.')]),
    'table_observe': ('Continue saved output using its returned cursor; does not start workbook queries.',
        [('cursor','string',True,'Exact next_cursor/output handle returned by a previous result.')]),
    'table_help': ('Get advanced native method options or environment details. Omit name for the native method directory.',
        [('topic','string',True,'native or environment.'), ('name','string',False,'Native method name.')]),
    'submit': ('Finalize existing files directly. Validation failure returns an error for correction; no rerun, recalculation or semantic verdict.',
        [('paths','array',False,'work/ or output/ files; default output/<required filename>.'),
         ('review','boolean',False,'True reviews; omitted/false finalizes on acceptance.'),
         ('candidate_id','string',False,'Returned candidate: finalize that snapshot, not later edits.'),
         ('readback','array',False,'review=true only: {path,sheet,address} sealed values.')]),
}
TOOL_SPEC['table_native'] = (
    'Prefer for requested Excel objects; Python can read, compute and edit ordinary cells. '
    + TOOL_SPEC['table_native'][0]
    + ' Read results carry source/sheet/address/view and original operation_index; origin is one-based Excel row/column. axes.rows/columns name actual Excel coordinates in matrix order; sparse entries use zero-based offsets into these axes, and axes.nonempty_cells gives their A1 cells in entry order. A read in a batch describes that step, not later edits.',
    TOOL_SPEC['table_native'][1],
)
MARKER = '__TABLEFLOW_SWE_TOOL__'

# The public field declarations and the parser share this primitive contract.
# bool is not an integer here, even though Python considers it an int subclass.
_ARGUMENT_TYPES = {
    'string': lambda value: isinstance(value, str),
    'integer': lambda value: type(value) is int,
    'array': lambda value: isinstance(value, list),
    'object': lambda value: isinstance(value, dict),
    'boolean': lambda value: type(value) is bool,
}


def model_surface(precise_queries=False):
    """Derive prompt and tools together, without mutating shared declarations."""
    if type(precise_queries) is not bool:
        raise ValueError('swe_precise_queries must be a boolean')
    tools = copy.deepcopy(TOOL_SPEC)
    system = SYSTEM
    if precise_queries:
        system = system.replace('table_observe: continue saved output cursors, not new queries.',
            'table_observe: query exact workspace cells, ranges, formulas, search, dependencies or objects; use requests with explicit paths, or continue a returned cursor. Query contracts: table_help(topic="query", name=kind).')
        system = system.replace('table_help: advanced native options/examples or environment details.',
            'table_help: native options/examples, query contracts or environment details.')
        description, fields = tools['run_python']
        tools['run_python'] = (description, fields + [('observe', 'array', False,
            'Optional precise queries on explicit saved output paths after execution; never reruns code.')])
        tools['table_observe'] = ('Query explicit workspace paths or continue a returned cursor; use exactly one selector.',
            [('requests', 'array', False, 'Exact queries with kind and workspace path; contract: table_help(topic="query").'),
             ('cursor', 'string', False, 'Exact returned continuation cursor.')])
        tools['table_help'] = ('Get native method contracts, query contracts or environment details.',
            [('topic', 'string', True, 'native, query or environment.'),
             ('name', 'string', False, 'Native method or query kind.')])
    return system, tools


def make_config(owner, config):
    import yaml
    from sweagent.agent.agents import DefaultAgentConfig
    from sweagent.agent.models import GenericAPIModelConfig
    system, tool_spec = model_surface(config.swe_precise_queries)
    topics = ['native', 'environment'] + (['query'] if config.swe_precise_queries else [])
    unsupported = {kind for _, fields in tool_spec.values()
                   for _, kind, _, _ in fields} - _ARGUMENT_TYPES.keys()
    if unsupported:
        # A bad declaration is a deployment defect, not something the model
        # should discover after a paid request or be asked to repair.
        raise RuntimeError('Unsupported tool argument types: ' + ', '.join(sorted(unsupported)))
    bundle = owner.private / 'tool-bundle'
    bundle.mkdir()
    tools = {}
    for name, (description, fields) in tool_spec.items():
        if name == 'shell' and not owner.shell.kind:
            continue
        if name == 'table_native' and not owner.native_available:
            continue
        args = [{'name': n, 'type': t, 'required': required, 'description': doc,
                 **({'items': {'type': 'string' if n == 'paths' else 'object'}} if t == 'array' else {})}
                for n, t, required, doc in fields]
        if name == 'table_help':
            args[0]['enum'] = topics
        # Upstream renders command docs with str.format; literal JSON examples
        # are data, not formatting placeholders. Restore public text below.
        tools[name] = {'docstring': description.replace('{', '{{').replace('}', '}}'), 'arguments': args}
    (bundle / 'config.yaml').write_text(yaml.safe_dump({'tools': tools}, sort_keys=False), encoding='utf-8')
    protocol = config.swe_provider_protocol
    if protocol not in {'openai_chat', 'openai_responses', 'anthropic_messages'}:
        raise ValueError('Unsupported explicit SWE provider protocol')
    prefix = 'anthropic/' if protocol == 'anthropic_messages' else 'openai/'
    completion = {'timeout': 180, 'num_retries': 0, 'max_tokens': config.chat_max_output_tokens}
    if protocol in {'openai_chat', 'openai_responses'}:
        # This controller has no free-text action/finish parser. Advertising
        # tools as optional invites responses that its own parser must reject.
        # Anthropic thinking may forbid forced tool_choice; keep its supported
        # auto mode rather than silently disabling reasoning.
        completion['tool_choice'] = 'required'
    if config.chat_reasoning_effort or protocol == 'openai_responses':
        completion['reasoning_effort'] = config.chat_reasoning_effort or 'medium'
        # Do not add upstream's unused top_p=1 to reasoning-model requests.
        completion['drop_params'] = True
    model = GenericAPIModelConfig(name=prefix + config.model_name,
        api_base=config.base_url or 'http://127.0.0.1:1',
        api_key=config.api_key or 'offline-unused',
        per_instance_call_limit=config.swe_max_calls, per_instance_cost_limit=0,
        total_cost_limit=0, max_input_tokens=200000, max_output_tokens=config.chat_max_output_tokens,
        temperature=config.chat_temperature, top_p=None,
        retry={'retries': 1, 'min_wait': 60, 'max_wait': 120},
        completion_kwargs=completion)
    result = DefaultAgentConfig.model_validate({'model': model,
        'templates': {'system_template': system,
            'instance_template': 'Task:\n{{problem_statement}}\n\nEnvironment and inputs:\n{{workspace_information}}',
            'next_step_template': '{{observation}}', 'next_step_no_output_template': 'No output.',
            'max_observation_length': 10000},
        'tools': {'bundles': [{'path': str(bundle)}], 'enable_bash_tool': False,
                  'execution_timeout': config.execution_timeout_sec,
                  # Only the explicit task deadline limits total elapsed time.
                  'total_execution_timeout': config.task_total_timeout_sec or 2**31-1,
                  'env_variables': {}, 'reset_commands': []}, 'max_requeries': 3})
    # Upstream already caches these definitions and deep-copies them into the
    # ToolHandler. Align their public constraints with our existing runtime
    # signature and exclusive-selector checks; leave query contracts in the
    # authoritative registry, not a second hand-written nested schema.
    for tool in result.tools.tools:
        name = tool['function']['name']
        tool['function']['description'] = tool_spec[name][0]
        schema = tool['function']['parameters']
        for parameter in schema['properties'].values():
            if not parameter.get('description'):
                parameter.pop('description', None)
        schema['additionalProperties'] = False
        if 'timeout_seconds' in schema['properties']:
            schema['properties']['timeout_seconds'].update(minimum=1, maximum=int(owner.execution_timeout),
                description=f'1..{int(owner.execution_timeout)} seconds; bounded by any task deadline.')
        if name == 'run_python':
            choices = ('code', 'script')
            schema['oneOf'] = [{'required': [key]} for key in choices]
            from ..runtime.swe_workspace import READBACK_SCHEMA
            schema['properties']['readback'].update(copy.deepcopy(READBACK_SCHEMA))
        if config.swe_precise_queries and name in {'run_python', 'table_observe'}:
            from ..tools.tool_surface import QUERY_REQUEST_SCHEMA
            field = 'observe' if name == 'run_python' else 'requests'
            query = copy.deepcopy(QUERY_REQUEST_SCHEMA['anyOf'][0])
            for selector in ('candidate_id', 'artifact_name'):
                query['properties'].pop(selector, None)
            query['required'] = list(dict.fromkeys([*query.get('required', []), 'path']))
            schema['properties'][field]['items'] = query
            schema['properties'][field]['minItems'] = 1
            schema['properties'][field]['maxItems'] = 8
        if name == 'table_observe' and config.swe_precise_queries:
            schema['oneOf'] = [{'required': ['requests']}, {'required': ['cursor']}]
        if name == 'table_native':
            from ..runtime.swe_workspace import READBACK_SCHEMA
            schema['properties']['readback'].update(copy.deepcopy(READBACK_SCHEMA))
        if name == 'submit':
            # Runtime/parser compatibility remains, but review is not the default
            # protocol. Do not make models pay for sealed-candidate bookkeeping.
            for key in ('review', 'candidate_id', 'readback'):
                schema['properties'].pop(key, None)
        if name in {'run_python', 'table_native'}:
            schema['properties']['readback']['items']['properties'].pop('baseline', None)
        if name == 'table_help':
            schema['properties']['topic']['enum'] = topics
        if name == 'table_native':
            from ..runtime.workbook_contract import WORKBOOK_PARAMETER_CONTRACTS, workbook_operation_schema
            from ..runtime.swe_workspace import NATIVE_READ_ONLY_METHODS, NATIVE_SAVED_READ_METHODS, CALCULATION_CHECK_SCHEMA
            schema['properties']['operations']['minItems'] = 1
            schema['properties']['read_state']['enum'] = ['saved','live']
            # One unambiguous calculate->read sequence, or an existing ordinary
            # operation sequence. All trailing reads refer to calculated output.
            # Order/transaction checks are authoritative in native admission:
            # edits, at most one calculate, then reads. No second contradictory
            # array grammar here (it formerly prohibited legitimate edit+calc).
            schema['properties']['operations']['items'] = workbook_operation_schema(
                [n for n in WORKBOOK_PARAMETER_CONTRACTS if n not in owner.hidden_native_methods],
                include_calculate=True,
                bind_methods={'read','write','format','pivot','chart','add_sheet','sheets','calculate'},
                calculate_arguments=CALCULATION_CHECK_SCHEMA['properties'])
            # These exact syntactic aliases are normalized before the unchanged
            # canonical executor validates types, ranges and formula mode.
            item = schema['properties']['operations']['items']
            arguments = item['properties']['arguments']
            arguments['properties'].pop('baseline', None)
            arguments['properties']['raw'] = {'type':'boolean','description':'For read only: keep this operation matrix.'}
            for branch in item['oneOf']:
                method = branch['properties']['method'].get('const')
                if method in {'read','write'}:
                    contract = branch['properties']['arguments']
                    contract['propertyNames']['enum'].append('raw' if method=='read' else 'values')
                    if method == 'write':
                        contract['required'].remove('matrix')
                        contract['oneOf'] = [{'required':['matrix'],'not':{'required':['values']}},
                                             {'required':['values'],'not':{'required':['matrix']}}]
                        contract.setdefault('properties',{})['values'] = {'type':copy.deepcopy(arguments['properties']['matrix']['type'])}
            # method is required above. Only an all-read-only sequence can use
            # the no-output branch; adding a method never makes it read-only.
            schema['anyOf']=[{'required':['output']},{'properties':{'operations':{'items':{'properties':{'method':{'enum':sorted(NATIVE_READ_ONLY_METHODS)}}}}}}]
            schema['allOf']=[{'if':{'required':['read_state']},'then':{'properties':{
                'operations':{'items':{'properties':{'method':{'enum':sorted(NATIVE_READ_ONLY_METHODS)}}}}}}},
                {'if':{'required':['read_state'],'properties':{'read_state':{'const':'saved'}}},
                 'then':{'properties':{'operations':{'items':{'properties':{'method':{'enum':sorted(NATIVE_SAVED_READ_METHODS)}}}}}}}]
            schema['properties']['operations'].update(contains={'properties':{'method':{'const':'calculate'}},'required':['method']},
                                                       minContains=0,maxContains=1)
    return result


def make_agent(owner, config):
    from sweagent.agent.agents import DefaultAgent
    from sweagent.tools.parsing import FunctionCallingParser, FunctionCallingFormatError
    from sweagent.tools.tools import ToolHandler
    from sweagent.environment.swe_env import SWEEnv

    class Parser(FunctionCallingParser):
        error_message: str = ('Your tool calls could not be parsed: {{exception_message}}. '
            'Use one or more available function calls with valid JSON arguments. '
            'Calls execute in the listed order. Submit existing outputs when ready.')

        def _parse_tool_call(self, call, commands):
            if (not isinstance(call, dict) or not isinstance(call.get('function'), dict)
                    or not {'name', 'arguments'} <= call['function'].keys()):
                raise FunctionCallingFormatError('Tool call requires name and arguments', 'invalid_json')
            args = call['function']['arguments']
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (ValueError, TypeError) as exc:
                    raise FunctionCallingFormatError('Tool arguments must be valid JSON', 'invalid_json') from exc
            if not isinstance(args, dict):
                raise FunctionCallingFormatError('Tool arguments must be an object', 'invalid_json')
            command = next((c for c in commands if c.name == call['function']['name']), None)
            if command is not None:
                # Commands drive upstream parsing; schemas drive provider generation.
                # Check the same simple types/enums instead of letting .bind() be
                # the first place a nominally accepted call fails.
                for field in command.arguments:
                    check_type = _ARGUMENT_TYPES.get(field.type)
                    if check_type is None:
                        raise FunctionCallingFormatError(
                            f'Unsupported declared type for {command.name}.{field.name}: {field.type}',
                            'unsupported_argument_type')
                    if field.name in args and (not check_type(args[field.name])
                            or field.enum and args[field.name] not in field.enum):
                        raise FunctionCallingFormatError(
                            f'{command.name}.{field.name} requires {field.type}'
                            + (f' from {field.enum}' if field.enum else ''), 'invalid_argument')
                choices = {'run_python': ('code', 'script')}
                if command.name in choices and sum(k in args for k in choices[command.name]) != 1:
                    raise FunctionCallingFormatError('Provide exactly one of ' + ', '.join(choices[command.name]),
                                                     'invalid_argument')
            # Upstream's dict branch leaves `values` uninitialized. Reuse its
            # command/required/extra validation through the JSON string branch.
            normalized = dict(call, function=dict(call['function'], arguments=json.dumps(args)))
            super()._parse_tool_call(normalized, commands)
            return MARKER + base64.b64encode(json.dumps(
                {'tool': call['function']['name'], 'arguments': args}).encode()).decode()

        def __call__(self, model_response, commands, strict=False):
            # Validation must never rewrite the provider's proposed tool calls.
            # Keep failed arguments available to requery without inventing tools
            # that have run or changing array/object nesting in history.
            try:
                return self._parse_response(model_response, commands, strict)
            except FunctionCallingFormatError as exc:
                exc.extra_info = {**getattr(exc, 'extra_info', {}),
                    'rejected_tool_calls': json.dumps(
                        model_response.get('tool_calls') if isinstance(model_response, dict) else model_response,
                        ensure_ascii=False)}
                raise
            except (KeyError, TypeError, ValueError) as exc:
                # This boundary parses proposals only; no tool has executed.
                # Preserve internal attribution instead of asking the model to
                # invent new arguments for a valid call after a parser defect.
                with (owner.private / 'parser_failures.jsonl').open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps({'origin': 'harness', 'phase': 'tool_parsing',
                        'exception_type': type(exc).__name__, 'execution_started': False}) + '\n')
                raise FunctionCallingFormatError(
                    'Internal tool parser failure; no tool executed. Retry the same intended call; '
                    'this is not evidence that your arguments were wrong.',
                    'parser_failure', origin='harness', model_actionable=False,
                    execution_started=False) from exc

        def _parse_response(self, model_response, commands, strict=False):
            if not isinstance(model_response, dict):
                raise FunctionCallingFormatError('Model response must be an object', 'invalid_json')
            calls = model_response.get('tool_calls')
            if not isinstance(calls, list) or not calls:
                raise FunctionCallingFormatError('No function calls were provided', 'missing')
            ids = [call.get('id') for call in calls if isinstance(call, dict)]
            if len(ids) != len(calls) or any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
                raise FunctionCallingFormatError('Tool call IDs must be nonempty and unique', 'invalid_json')
            parsed = []
            for call in calls:
                if (not isinstance(call, dict) or not isinstance(call.get('function'), dict)
                        or not {'name', 'arguments'} <= call['function'].keys()):
                    raise FunctionCallingFormatError('Tool call requires name and arguments', 'invalid_json')
                if not isinstance(call['function']['name'], str):
                    raise FunctionCallingFormatError('Tool name must be a string', 'invalid_command')
                action = self._parse_tool_call(call, commands)
                parsed.append(dict(json.loads(base64.b64decode(action[len(MARKER):])), id=call['id']))
            if len(parsed) == 1:
                return model_response.get('message', ''), action
            envelope = base64.b64encode(json.dumps({'calls': parsed}).encode()).decode()
            return model_response.get('message', ''), MARKER + envelope

    class Tools(ToolHandler):
        def install(self, env):
            # Named tools are host-dispatched; no hidden Bash reset/install work.
            self.mock_state = {}
        def get_state(self, env):
            return {}

    class Env(SWEEnv):
        def __init__(self):
            super().__init__(deployment=types.SimpleNamespace(root=owner.root),
                             repo=None, post_startup_commands=[], name='tableflow-swe')
            self.last_tool = None
        def set_env_variables(self, values):
            pass  # instruction stays in model context, never credential-bearing child env
        def communicate(self, input, timeout=25, **kwargs):
            if not input.startswith(MARKER):
                raise RuntimeError('Only validated structured tool actions enter this deployment')
            call = json.loads(base64.b64decode(input[len(MARKER):]))
            if 'calls' in call:
                # No concurrent writes/Excel races: ordered dispatch preserves
                # working files, error receipts and the existing submit owner.
                results = []
                for item in call['calls']:
                    self.last_tool = item['tool']
                    results.append({'id': item['id'], 'result': owner.model_view(owner.dispatch(item['tool'], item['arguments']))})
                return json.dumps({'tool_results': results}, ensure_ascii=False, default=str, separators=(',', ':'))
            self.last_tool = call['tool']
            return json.dumps(owner.model_view(owner.dispatch(call['tool'], call['arguments'])),
                              ensure_ascii=False, default=str, separators=(',', ':'))
        def close(self):
            pass  # owner is closed once by controller finally

    class Agent(DefaultAgent):
        def get_model_requery_history(self, error_template, *, output, **kwargs):
            rejected = kwargs.get('rejected_tool_calls')
            if rejected and rejected != 'null':
                output += '\nRejected tool calls (not executed): ' + rejected
            # Reuse upstream template rendering and message construction, but
            # commit the rejected proposal and feedback so later decisions do
            # not forget failures that consumed calls and budget.
            temporary = super().get_model_requery_history(error_template, output=output, **kwargs)
            for item in temporary[-2:]:
                self._append_history(item)
            return self.messages

        def forward_with_handling(self, history):
            # Upstream counts the initial attempt in max_requeries. Our config
            # promises additional requeries; every one still passes ProviderMeter
            # and the same task/campaign budget. Never edit vendored sources.
            configured = self.max_requeries
            self.max_requeries = configured + 1
            try:
                return super().forward_with_handling(history)
            finally:
                self.max_requeries = configured

        def handle_submission(self, step, *, observation='', force_submission=False):
            # No stdout marker or force flag can fabricate a durable submission.
            if owner.submission is not None:
                step = step.model_copy(deep=True)
                step.done, step.exit_status = True, 'submitted'
                step.submission = json.dumps(owner.submission)
            return step
        def attempt_autosubmission_after_error(self, step):
            step = step.model_copy(deep=True)
            step.done = True
            step.observation = 'Execution interrupted; workspace retained. No automatic submission.'
            return step
        def add_step_to_history(self, step):
            # Only the provider history representation needs JSON strings when
            # a client returned dict arguments. Preserve already-string payloads
            # byte-for-byte; do not mutate the model response or trajectory.
            step = step.model_copy(deep=True)
            for call in step.tool_calls or []:
                if isinstance(call['function']['arguments'], dict):
                    call['function']['arguments'] = json.dumps(call['function']['arguments'], ensure_ascii=False)
            # Exact SDK pages are already bounded and have explicit continuation.
            # Ordinary stdout is bounded by the executor; never clip an exact page again.
            original = self.templates.max_observation_length
            if step.action.startswith(MARKER):
                call = json.loads(base64.b64decode(step.action[len(MARKER):]))
                if 'calls' in call:
                    results = json.loads(step.observation)['tool_results']
                    if [r['id'] for r in results] != step.tool_call_ids:
                        raise RuntimeError('Tool result IDs differ from the assistant batch')
                    self._append_history({'role': 'assistant', 'content': step.output,
                        'thought': step.thought, 'action': step.action, 'agent': self.name,
                        'tool_calls': step.tool_calls, 'message_type': 'action',
                        **{k: getattr(step, k) for k in ('thinking_blocks', 'reasoning_content',
                            'reasoning_text', 'reasoning_items', 'reasoning_details')}})
                    for result in results:
                        text = json.dumps(result['result'], ensure_ascii=False, default=str, separators=(',', ':'))
                        self._add_templated_messages_to_history([self.templates.next_step_template],
                            observation=text, elided_chars=0, max_observation_length=len(text),
                            tool_call_ids=[result['id']], **step.state)
                    return
                # All named tools already own their output bounds. Clipping a
                # Shell receipt here would cut JSON and hide its continuation.
                self.templates.max_observation_length = max(original, len(step.observation))
            try:
                super().add_step_to_history(step)
            finally:
                self.templates.max_observation_length = original

    agent = Agent.from_config(config)
    agent.tools = Tools(agent.tools.config)
    agent.tools.config.parse_function = Parser()
    # ToolConfig cached the old single-call parser's template in model_post_init.
    # Updating only parse_function leaves repairs telling the model "exactly ONE".
    agent.tools.config.format_error_template = agent.tools.config.parse_function.format_error_template
    return agent, Env()


class CreditLedger:
    """Unknown usage retains its full reservation; it is never zero-cost spend."""
    def __init__(self, path, cap, *, limit_enabled=True):
        if not math.isfinite(cap) or cap <= 0:
            raise ValueError('Campaign cap must be finite and positive')
        if type(limit_enabled) is not bool:
            raise ValueError('Credit limit switch must be boolean')
        self.path, self.cap, self.limit_enabled = Path(path), cap, limit_enabled
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, reservation REAL, cost REAL, status TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS policy (key TEXT PRIMARY KEY, value TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS resolutions (id TEXT PRIMARY KEY, '
                'previous_reservation REAL, previous_cost REAL, verified_cost REAL, '
                'evidence TEXT NOT NULL, operator TEXT NOT NULL, resolved_at REAL NOT NULL)')
            db.execute("INSERT OR IGNORE INTO policy VALUES ('credit_cap', ?)", (str(cap),))
            if float(db.execute("SELECT value FROM policy WHERE key='credit_cap'").fetchone()[0]) != cap:
                raise ValueError('Existing campaign credit cap differs; use the original policy')
            # Legacy ledgers are capped. Never silently disable an existing campaign.
            legacy = db.execute("SELECT COUNT(*) FROM calls").fetchone()[0] > 0
            db.execute("INSERT OR IGNORE INTO policy VALUES ('credit_limit_enabled', ?)",
                       ('true' if legacy else str(limit_enabled).lower(),))
            if db.execute("SELECT value FROM policy WHERE key='credit_limit_enabled'").fetchone()[0] != str(limit_enabled).lower():
                raise ValueError('Existing campaign credit-limit mode differs; use its original policy')
    def connect(self):
        return sqlite3.connect(self.path, timeout=30)
    def admit(self, reservation):
        if not math.isfinite(reservation) or reservation < 0:
            raise ValueError('Invalid request reservation')
        identity = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT COUNT(*) FROM calls WHERE status='unknown' AND reservation<=0").fetchone()[0]:
                raise RuntimeError('Campaign has unresolved provider usage without a reservation')
            total = db.execute("SELECT COALESCE(SUM(CASE WHEN status IN ('pending','unknown') THEN MAX(reservation,cost) ELSE cost END),0) FROM calls").fetchone()[0]
            if self.limit_enabled and total + reservation > self.cap:
                raise RuntimeError('Campaign credit admission limit reached')
            db.execute('INSERT INTO calls VALUES (?,?,?,?)', (identity, reservation, 0, 'pending'))
        return identity
    def finish(self, identity, cost, status='completed'):
        if not math.isfinite(cost) or cost < 0 or status not in {'completed','unknown','preflight'}:
            raise ValueError('Invalid provider accounting')
        with self.connect() as db:
            changed = db.execute("UPDATE calls SET cost=?,status=? WHERE id=? AND status='pending'", (cost, status, identity))
            if changed.rowcount != 1:
                raise ValueError('Provider admission must be finalized exactly once')
    def admit_wait(self, reservation, *, timeout=600, poll_seconds=.1):
        """Wait for pending calls only, never clear unknown costs or hold a DB lock.

        A cap can limit simultaneous in-flight requests without stopping agents.
        Actual/unknown costs plus one new request exceeding the cap remains a stop.
        """
        if not math.isfinite(timeout) or timeout < 0 or not math.isfinite(poll_seconds) or poll_seconds <= 0:
            raise ValueError('Invalid admission queue timing')
        started=time.monotonic()
        while True:
            try:
                return self.admit(reservation)
            except RuntimeError as exc:
                if str(exc)!='Campaign credit admission limit reached':raise
                with self.connect() as db:
                    fixed,pending=db.execute("SELECT COALESCE(SUM(CASE WHEN status='unknown' THEN MAX(reservation,cost) WHEN status='pending' THEN 0 ELSE cost END),0), SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) FROM calls").fetchone()
                if fixed+reservation>self.cap:raise
                # A request completed between the failed admission and this
                # snapshot: retry once, then re-evaluate the actual remaining cap.
                if time.monotonic()-started>=timeout:
                    raise BudgetQueueTimeout('Budget admission queue timed out; no provider request sent') from exc
                time.sleep(min(poll_seconds,max(0,timeout-(time.monotonic()-started))))
    def summary(self):
        with self.connect() as db:
            known, uncertain = db.execute("SELECT COALESCE(SUM(CASE WHEN status IN ('completed','resolved') THEN cost ELSE 0 END),0), COALESCE(SUM(CASE WHEN status IN ('pending','unknown') THEN MAX(reservation,cost) ELSE 0 END),0) FROM calls").fetchone()
        return {'known_credits': known, 'reserved_unknown_or_pending_credits': uncertain,
                'admission_exposure_credits': known + uncertain,
                'cap': self.cap if self.limit_enabled else None}

    def resolve(self, identity, verified_cost, *, evidence, operator):
        """Operator-only reconciliation after billing verification; no model tool.

        Never infer free usage from a timeout. Evidence must identify the verified
        charge or proof no request was sent. Original reservation/cost is retained.
        This does not enlarge the campaign budget or amend provider-call logs.
        """
        if isinstance(verified_cost, bool) or not isinstance(verified_cost, (int, float)) or not math.isfinite(verified_cost) or verified_cost < 0:
            raise ValueError('Verified cost must be finite and nonnegative')
        if not isinstance(evidence, str) or not evidence.strip() or not isinstance(operator, str) or not operator.strip():
            raise ValueError('Reconciliation requires evidence and operator identity')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT reservation,cost,status FROM calls WHERE id=?', (identity,)).fetchone()
            if row is None:
                raise ValueError('Unknown request identity')
            old = db.execute('SELECT verified_cost,evidence,operator FROM resolutions WHERE id=?', (identity,)).fetchone()
            if row[2] == 'resolved' and old == (verified_cost, evidence, operator):
                return {'identity': identity, 'verified_cost': verified_cost, 'idempotent': True}
            if row[2] != 'unknown':
                raise ValueError('Only unknown usage can be reconciled; conflicting resolutions are rejected')
            db.execute('INSERT INTO resolutions VALUES (?,?,?,?,?,?,?)',
                (identity, row[0], row[1], verified_cost, evidence, operator, time.time()))
            db.execute("UPDATE calls SET cost=?,status='resolved' WHERE id=? AND status='unknown'", (verified_cost, identity))
        return {'identity': identity, 'verified_cost': verified_cost, 'idempotent': False}


class BudgetQueueTimeout(RuntimeError):
    """Local pending-admission wait, not paid usage or actual budget exhaustion."""


class ProviderStop(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def provider_failure(exc):
    """Do not infer zero billing from an HTTP status or an exception message."""
    import httpx
    import openai
    from .swe_responses import ResponseStreamFailure, ResponseIncompleteFailure
    if isinstance(exc, ResponseIncompleteFailure):
        return {'accounting': 'unknown', 'retryable': False, 'http_status': None,
                'stop_code': exc.stop_code, 'response_status': exc.response_status,
                'incomplete_reason': exc.reason}
    if isinstance(exc, ResponseStreamFailure):
        return {'accounting': 'unknown', 'retryable': exc.retryable,
                'http_status': None, 'provider_error_code': exc.code}
    chain, seen = [], set()
    node = exc
    while node is not None and id(node) not in seen:
        chain.append(node); seen.add(id(node))
        node = node.__cause__ or node.__context__
    # LiteLLM assigns synthetic 500/408 to transport exceptions. Those are not
    # HTTP responses and must not erase underlying connect-phase evidence.
    statuses = [getattr(getattr(x, 'response', None), 'status_code', None)
                or (None if isinstance(x, openai.APIConnectionError) else getattr(x, 'status_code', None))
                for x in chain]
    status = next((s for s in statuses if isinstance(s, int)), None)
    connected_failure = any(isinstance(x, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) for x in chain)
    sent_failure = any(isinstance(x, (httpx.ReadError, httpx.ReadTimeout, httpx.WriteError,
                                      httpx.WriteTimeout, httpx.RemoteProtocolError)) for x in chain)
    not_sent = status is None and connected_failure and not sent_failure
    transient = (not_sent or status in {408, 429, 500, 502, 503, 504, 524}
                 or any(isinstance(x, (openai.APIConnectionError, httpx.ReadError, httpx.ReadTimeout, httpx.WriteError,
                                      httpx.WriteTimeout, httpx.RemoteProtocolError)) for x in chain))
    return {'accounting': 'proven_not_sent' if not_sent else 'unknown',
            'retryable': transient, 'http_status': status}


class ProviderMeter:
    """One retry owner. Retries reuse the exact conversation and consume call slots."""
    def __init__(self, config, ledger, calls, private, deadline=None, *, sleep=time.sleep, clock=time.monotonic):
        self.config, self.ledger, self.calls, self.private = config, ledger, calls, Path(private)
        self.deadline, self.sleep, self.clock = deadline, sleep, clock
        self.stop_reason = None
        self.budget_queue_seconds = 0.0
        self.responses = None
        if config.swe_provider_protocol == 'openai_responses':
            from .swe_responses import ResponsesCompletion
            self.responses = ResponsesCompletion(config, private)

    def stop(self, code, message):
        self.stop_reason = code
        raise ProviderStop(code, message)

    def __call__(self, original, *args, **kwargs):
        config, rates = self.config, self.config.swe_credit_rates
        raw = json.dumps({'messages': kwargs.get('messages'), 'tools': kwargs.get('tools')},
                         ensure_ascii=False, default=str).encode()
        reservation_bytes = len(raw)
        if self.responses is not None:
            # Native input additionally retains opaque reasoning/output items.
            # Reserve against that actual serialized input too; do not pretend
            # a smaller Chat-shaped audit envelope bounds the Responses wire.
            native = json.dumps({'input': self.responses.input_items(kwargs.get('messages') or []),
                                 'tools': kwargs.get('tools')},ensure_ascii=False,default=str).encode()
            reservation_bytes = max(reservation_bytes,len(native))
        output_limit = kwargs.get('max_tokens', config.chat_max_output_tokens)
        if type(output_limit) is not int or output_limit < 1:
            raise ValueError('max_tokens must be a positive integer')
        reserve = (reservation_bytes * max(rates[0], rates[3]) + output_limit * rates[1]) / 1e6
        request_group = uuid.uuid4().hex
        for attempt in range(1, config.swe_network_attempts + 1):
            if len(self.calls) >= config.swe_max_calls:
                self.stop('call_limit', 'Model call admission limit reached')
            if self.deadline and self.clock() >= self.deadline:
                self.stop('deadline', 'Task deadline reached')
            # Write request evidence before reserving, so local IO errors cannot leak admissions.
            (self.private / ('model-request-' + str(len(self.calls) + 1) + '.json')).write_bytes(raw)
            queue_started=self.clock()
            try:
                wait_timeout=min(600,max(0,self.deadline-self.clock())) if self.deadline else 600
                identity = self.ledger.admit_wait(reserve,timeout=wait_timeout)
            except BudgetQueueTimeout as exc:
                self.stop('runtime_failure',str(exc))
            except RuntimeError as exc:
                self.stop('credit_limit', str(exc))
            finally:
                self.budget_queue_seconds+=max(0,self.clock()-queue_started)
            queue_seconds=max(0,self.clock()-queue_started)
            if self.deadline and self.clock()>=self.deadline:
                self.ledger.finish(identity,0,'preflight')
                self.stop('deadline','Task deadline reached during budget queue; request not sent')
            call = {'index': len(self.calls) + 1, 'request_bytes': len(raw), 'paid': True,
                    'budget_queue_seconds':queue_seconds,
                    'admission_id': identity, 'request_group': request_group, 'network_attempt': attempt,
                    'reservation_credits': reserve,
                    'reservation_input_bytes': reservation_bytes,
                    'tool_names': [t['function']['name'] for t in kwargs.get('tools', [])]}
            self.calls.append(call)
            now, response_received, finalized = self.clock(), False, False
            retry = False
            try:
                request_kwargs = dict(kwargs)
                for field in ('messages', 'tools'):
                    if field in kwargs:
                        request_kwargs[field] = copy.deepcopy(kwargs[field])
                if self.deadline:
                    request_kwargs['timeout'] = min(float(kwargs.get('timeout') or 180), max(.01, self.deadline - self.clock()))
                response = (self.responses or original)(*args, **request_kwargs)
                response_received = True
                # Capture the provider boundary BEFORE parser/history mutation.
                # This is local evidence only; never add it to model context.
                choices = getattr(response, 'choices', None)
                if choices is not None:
                    try:
                        def dump(value):
                            return value.model_dump() if hasattr(value, 'model_dump') else value
                        evidence = json.dumps({'choices': [dump(c) for c in choices]},
                                              ensure_ascii=False, default=str)
                        if config.api_key:
                            evidence = evidence.replace(config.api_key, '[REDACTED]')
                        (self.private / ('model-response-' + str(call['index']) + '.json')).write_text(
                            evidence, encoding='utf8')
                    except Exception as exc:
                        # Diagnostics must not invalidate a billed response or
                        # cause the same generation to be retried. Serialization
                        # is diagnostic too; usage validation below is not.
                        call['response_evidence_error'] = type(exc).__name__
                usage = response.usage.model_dump() if response.usage else None
                if not usage or 'prompt_tokens' not in usage or 'completion_tokens' not in usage:
                    raise ValueError('Provider usage missing')
                details = usage.get('prompt_tokens_details') or {}
                read, write = details.get('cached_tokens') or 0, details.get('cache_creation_tokens') or 0
                fresh = usage['prompt_tokens'] - read - write
                quantities = (fresh, usage['completion_tokens'], read, write)
                if any(not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in quantities):
                    raise ValueError('Provider usage fields are inconsistent')
                cost = sum(v * r for v, r in zip(quantities, rates)) / 1e6
                self.ledger.finish(identity, cost)
                finalized = True
                call.update(usage=usage, credits=cost, accounting='completed')
                self.stop_reason = None
                return response
            except Exception as exc:
                evidence = provider_failure(exc) if not response_received else {'accounting': 'unknown', 'retryable': False, 'http_status': None}
                call.update(evidence)
                call['error'] = f'{type(exc).__name__}: {exc}'.replace(config.api_key, '[REDACTED]') if config.api_key else f'{type(exc).__name__}: {exc}'
                failed_usage = getattr(exc, 'provider_usage', None)
                if not finalized and isinstance(failed_usage, dict):
                    details = failed_usage.get('input_tokens_details') or {}
                    read = details.get('cached_tokens') or 0
                    write = details.get('cache_creation_tokens') or 0
                    quantities = (failed_usage.get('input_tokens', -1) - read - write,
                                  failed_usage.get('output_tokens', -1), read, write)
                    if all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in quantities):
                        cost = sum(v * r for v, r in zip(quantities, rates)) / 1e6
                        self.ledger.finish(identity, cost)
                        finalized = True
                        call.update(failed_response_usage=failed_usage, credits=cost,
                                    accounting='completed', response_status=getattr(exc, 'response_status', 'failed'))
                if not finalized:
                    status = 'completed' if evidence['accounting'] == 'proven_not_sent' else 'unknown'
                    self.ledger.finish(identity, 0, status)
                    call['unknown_credit_reservation'] = reserve if status == 'unknown' else 0
                retry = evidence['retryable'] and attempt < config.swe_network_attempts
                if not retry:
                    import litellm
                    self.stop_reason = evidence.get('stop_code') or (
                        'context_limit' if isinstance(exc, litellm.ContextWindowExceededError)
                        else 'network_exhausted' if evidence['retryable'] else 'provider_failure')
                    raise ProviderStop(self.stop_reason, call['error']) from exc
            finally:
                call['seconds'] = self.clock() - now
                if self.responses is not None:
                    call.update(self.responses.last_timing)
                with (self.private / 'provider_calls.jsonl').open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(call) + '\n')
            if retry:
                wait = min(config.swe_retry_max_seconds, config.swe_retry_min_seconds * 2 ** (attempt - 1))
                if len(self.calls) >= config.swe_max_calls:
                    self.stop('call_limit', 'Model call admission limit reached before network retry')
                if self.deadline and self.clock() + wait >= self.deadline:
                    self.stop('deadline', 'Insufficient task time for network retry')
                wait_started = self.clock()
                try:
                    self.sleep(wait)
                finally:
                    call['retry_wait_seconds'] = self.clock() - wait_started
                    with (self.private / 'network_retries.jsonl').open('a', encoding='utf-8') as stream:
                        stream.write(json.dumps({'request_group': request_group, 'after_attempt': attempt,
                                                 'scheduled_wait_seconds': wait,
                                                 'actual_wait_seconds': call['retry_wait_seconds'],
                                                 'accounting': call['accounting']}) + '\n')


_CURRENT_METER = contextvars.ContextVar('tableflow_swe_meter', default=None)
_METER_INSTALL_LOCK = threading.Lock()


def install_meter():
    import litellm
    with _METER_INSTALL_LOCK:
        if getattr(litellm.completion, '_tableflow_context_meter', False):
            return
        original = litellm.completion
        def wrapped(*args, **kwargs):
            meter = _CURRENT_METER.get()
            return meter(original, *args, **kwargs) if meter else original(*args, **kwargs)
        wrapped._tableflow_context_meter = True
        litellm.completion = wrapped


def preflight(config):
    if type(config.swe_precise_queries) is not bool:
        raise ValueError('swe_precise_queries must be a boolean')
    if type(config.swe_max_calls) is not int or not 0 < config.swe_max_calls <= 50:
        raise ValueError('swe_max_calls must be between 1 and 50')
    if type(config.swe_network_attempts) is not int or not 1 <= config.swe_network_attempts <= 6:
        raise ValueError('swe_network_attempts must be between 1 and 6')
    if (not all(math.isfinite(v) for v in (config.swe_retry_min_seconds, config.swe_retry_max_seconds))
            or not 60 <= config.swe_retry_min_seconds <= config.swe_retry_max_seconds <= 120):
        raise ValueError('Network retry waits must be within 60..120 seconds')
    if type(config.swe_recover_submission) is not bool:
        raise ValueError('swe_recover_submission must be a boolean')
    if config.swe_offline_actions is not None:
        if config.swe_allow_paid:
            raise ValueError('Offline actions and paid mode are mutually exclusive')
        return {'paid': False, 'max_calls': config.swe_max_calls}
    if not config.swe_allow_paid:
        raise ValueError('Paid SWE execution requires explicit swe_allow_paid')
    if not config.api_key or not config.base_url:
        raise ValueError('Provider credentials and base URL are required')
    if not config.swe_budget_ledger or not math.isfinite(config.swe_max_total_credits) or config.swe_max_total_credits <= 0:
        raise ValueError('Paid execution requires a campaign ledger and positive total credit limit')
    if len(config.swe_credit_rates) != 4 or not all(math.isfinite(v) and v >= 0 for v in config.swe_credit_rates):
        raise ValueError('Credit rates must specify input, output, cache read and cache write')
    if type(config.swe_credit_limit_enabled) is not bool:
        raise ValueError('swe_credit_limit_enabled must be a boolean')
    ledger = CreditLedger(config.swe_budget_ledger, config.swe_max_total_credits,
                          limit_enabled=config.swe_credit_limit_enabled)
    probe = ledger.admit(0)
    ledger.finish(probe, 0, 'preflight')
    return {'paid': True, 'max_calls': config.swe_max_calls, 'ledger': str(ledger.path)}


def recover_submission(owner, reason):
    """Caller-authorized file recovery, not a model completion or a correctness vote."""
    if reason not in {'call_limit', 'deadline', 'credit_limit', 'network_exhausted', 'context_limit', 'runtime_failure'}:
        return {'status': 'not_attempted', 'reason': 'ineligible_stop', 'stop_reason': reason}
    if reason == 'runtime_failure' and not owner.events:
        # Do not recover a task that failed before it performed any work.
        return {'status': 'not_attempted', 'reason': 'ineligible_stop', 'stop_reason': reason}
    dirty = False
    for event in owner.events:
        result = event['result']
        execution = result.get('execution') or {}
        evidence = execution.get('event') or {}
        if evidence.get('safe_to_retry') is False or result.get('error', {}).get('code') == 'workspace_policy_violation':
            return {'status': 'blocked', 'reason': 'unsafe_execution_or_policy', 'stop_reason': reason}
        if event['tool'] in {'run_python', 'shell', 'table_native'}:
            if execution:
                dirty = not execution.get('ok', False)
            elif result.get('status') == 'blocked' and event['tool'] == 'table_native':
                dirty = True
    if dirty:
        return {'status': 'blocked', 'reason': 'latest_mutation_failed', 'stop_reason': reason}
    required = owner.task.output_artifact_contract.required_names
    if not required:
        return {'status': 'blocked', 'reason': 'output_selection_ambiguous', 'stop_reason': reason}
    try:
        owner.assert_inputs()
        receipt = owner.submit_artifacts(paths=['output/' + name for name in required], source='stop_recovery')
    except Exception as exc:
        receipt = {'status': 'blocked', 'error': {'origin': 'harness', 'message': str(exc)}}
    report = {'status': receipt['status'], 'stop_reason': reason, 'receipt': receipt,
              'model_explicitly_submitted': False, 'correctness_verified': False,
              'rerun': False, 'provider_calls': 0}
    (owner.private / 'recovery_submission.json').write_text(json.dumps(report), encoding='utf-8')
    return report


def continuation_binding(task, config):
    """Bind operator policy without exposing credentials or changing model input."""
    return json.loads(json.dumps({
        'model': config.model_name, 'protocol': config.swe_provider_protocol,
        'reasoning': config.chat_reasoning_effort,
        'endpoint_sha256': hashlib.sha256(config.base_url.encode('utf8')).hexdigest(),
        'temperature': config.chat_temperature, 'max_output_tokens': config.chat_max_output_tokens,
        'execution_timeout': config.execution_timeout_sec, 'native_excel': config.swe_native_excel,
        'precise_queries': config.swe_precise_queries,
        'recover_submission': config.swe_recover_submission,
        'ledger': str(Path(config.swe_budget_ledger).resolve()) if config.swe_budget_ledger else None,
        'rates': list(config.swe_credit_rates), 'offline': config.swe_offline_actions is not None,
        'task_timeout': config.task_total_timeout_sec,
        'contract': asdict(task.output_artifact_contract),
        'workbook_contract': task.workbook_task_contract}))


def run_swe_task(task, config):
    admission = preflight(config)
    started = time.monotonic()
    deadline = started + config.task_total_timeout_sec if config.task_total_timeout_sec > 0 else None
    root = Path(config.output_root) / ('swe-' + uuid.uuid4().hex[:12])
    owner = WorkspaceOwner(task, root, execution_timeout=config.execution_timeout_sec, deadline=deadline,
                           native_enabled=config.swe_native_excel, precise_queries=config.swe_precise_queries)
    calls, failure, token, agent = [], None, None, None
    meter, stop_reason, recovery, cleanup_complete, ledger = None, None, None, False, None
    previous_calls, continuation = 0, None
    total_call_limit = config.swe_max_calls
    try:
        if config.swe_resume_from is not None:
            source=Path(config.swe_resume_from).resolve()
            continuation=json.loads((source/'private/CONTINUATION_STATE.json').read_text(encoding='utf8'))
            binding=continuation_binding(task,config)
            if continuation.get('version')!=2 or continuation['binding']!=binding:
                raise ValueError('Continuation configuration/contract differs; do not silently migrate a session')
            old_result=json.loads((source/'result.json').read_text(encoding='utf8'))
            if old_result['success'] or not old_result.get('task_outcome',{}).get('cleanup_complete'):
                raise ValueError('Only a stopped run with confirmed cleanup can be continued')
            from ..runtime.swe_workspace import digest
            if set(continuation['sha256'])!={'task.traj','WORKSPACE_CHECKPOINT.json','RESPONSES_CHECKPOINT.json'}:
                raise ValueError('Incomplete continuation evidence')
            for name,expected in continuation['sha256'].items():
                if digest(source/'private'/name)!=expected:raise ValueError('Continuation evidence changed: '+name)
            previous_calls=continuation['consumed_calls']
            total_call_limit=min(total_call_limit,continuation['call_limit'])
            if not 0<=previous_calls<total_call_limit:raise ValueError('Continuation has no remaining calls')
            config=replace(config,swe_max_calls=total_call_limit-previous_calls)
            if config.task_total_timeout_sec>0:
                remaining=config.task_total_timeout_sec-continuation['consumed_seconds']
                if remaining<=0:raise ValueError('Continuation has no remaining task time')
                deadline=started+remaining
                owner.deadline=deadline
            owner.restore_recovery_state(source)
        agent_config = make_config(owner, config)
        if continuation is not None:
            surface=json.loads((source/'private/MODEL_SURFACE.json').read_text(encoding='utf8'))
            if surface['system']!=model_surface(config.swe_precise_queries)[0] or surface['tools']!=agent_config.tools.tools:
                raise ValueError('Continuation model surface differs; explicit migration required')
        agent, env = make_agent(owner, agent_config)
        if continuation is not None:
            restored=json.loads((source/'private/task.traj').read_text(encoding='utf8'))['history']
            if len(restored)>=2 and restored[-1].get('content')=='Execution interrupted; workspace retained. No automatic submission.':
                restored=restored[:-2]
            original_setup=agent.setup
            def setup(*args,**kwargs):
                original_setup(*args,**kwargs)
                agent.history=[dict(copy.deepcopy(item),agent=agent.name) for item in restored]
                agent.model._history_to_messages(agent.messages)
            agent.setup=setup
        from sweagent.agent.problem_statement import TextProblemStatement
        info = {'profile': owner.profile, 'capabilities': owner.model_view(owner.capabilities()),
                'output_contract': {'kind': task.output_artifact_contract.kind.value,
                'required_names': task.output_artifact_contract.required_names,
                'minimum_count': task.output_artifact_contract.minimum_count}}
        if owner.preserve_targets:
            info['caller_preserve_targets'] = owner.preserve_targets
            info['caller_output_bindings'] = owner.output_bindings
        problem = TextProblemStatement(id='task', text=task.task_objective,
            extra_fields={'workspace_information': json.dumps(info, ensure_ascii=False)})
        (owner.private / 'MODEL_SURFACE.json').write_text(json.dumps({
            'system': model_surface(config.swe_precise_queries)[0], 'tools': agent.tools.config.tools, 'instance': info,
            'precise_queries': config.swe_precise_queries,
            'instruction': task.task_objective, 'protocol': config.swe_provider_protocol,
            'reasoning_effort': config.chat_reasoning_effort or ('medium' if config.swe_provider_protocol == 'openai_responses' else None)}, ensure_ascii=False, indent=2), encoding='utf-8')
        (owner.private / 'CAPABILITIES.json').write_text(json.dumps(owner.capabilities(), indent=2), encoding='utf-8')
        if config.swe_offline_actions is not None:
            actions = iter(config.swe_offline_actions)
            def query(history, **kwargs):
                if len(calls) >= config.swe_max_calls:
                    raise ProviderStop('call_limit', 'Model call limit reached')
                if deadline and time.monotonic() >= deadline:
                    raise ProviderStop('deadline', 'Task deadline reached')
                action = next(actions)
                call = {'index': len(calls) + 1, 'paid': False, 'seconds': 0,
                    'request_bytes': len(json.dumps({'messages': history, 'tools': agent.tools.config.tools},
                                        ensure_ascii=False, default=str).encode())}
                calls.append(call)
                (owner.private / ('model-request-' + str(len(calls)) + '.json')).write_text(
                    json.dumps({'messages': history, 'tools': agent.tools.config.tools},
                               ensure_ascii=False, default=str), encoding='utf-8')
                agent.model.stats.api_calls += 1
                if 'tool_calls' in action:
                    return {'message': '', 'tool_calls': action['tool_calls']}
                return {'message': '', 'tool_calls': [{'id': 'offline-' + str(previous_calls+len(calls)),
                    'type': 'function', 'function': {'name': action['tool'],
                    'arguments': json.dumps(action.get('arguments', {}))}}]}
            def tracked_query(*args, **kwargs):
                nonlocal stop_reason
                try:
                    return query(*args, **kwargs)
                except ProviderStop as exc:
                    stop_reason = exc.code
                    raise
            agent.model.query = tracked_query
        else:
            ledger = CreditLedger(config.swe_budget_ledger, config.swe_max_total_credits,
                                  limit_enabled=config.swe_credit_limit_enabled)
            meter = ProviderMeter(config, ledger, calls, owner.private, deadline)
            if continuation is not None and meter.responses is not None:
                saved=json.loads((source/'private/RESPONSES_CHECKPOINT.json').read_text(encoding='utf8'))
                meter.responses.outputs={tuple(row['ids']):row['output'] for row in saved}
                for item in restored:
                    if item.get('tool_calls'):
                        ids=tuple(c['id'] for c in item['tool_calls'])
                        if ids not in meter.responses.outputs:raise ValueError('Missing retained Responses output/reasoning')
            install_meter()
            token = _CURRENT_METER.set(meter)
        # One real upstream DefaultAgent loop: no RunSingle retries or old orchestrator.
        agent.run(env, problem, output_dir=owner.private)
        if meter:
            stop_reason = meter.stop_reason
        if not stop_reason:
            stop_reason = {'exit_context': 'context_limit', 'exit_total_execution_time': 'deadline',
                           'exit_cost': 'credit_limit', 'exit_forfeit': 'agent_forfeit',
                           'exit_command_timeout': 'execution_timeout', 'exit_api': 'provider_failure',
                           'exit_environment_error': 'environment_failure', 'exit_error': 'runtime_failure',
                           'exit_format': 'format_exhausted', 'exit_command': 'agent_exit'}.get(agent.info.get('exit_status'))
    except Exception as exc:
        stop_reason = getattr(exc, 'code', None) or (meter.stop_reason if meter else stop_reason)
        failure = {'type': type(exc).__name__, 'message': str(exc).replace(config.api_key, '[REDACTED]') if config.api_key else str(exc)}
    finally:
        if token is not None:
            _CURRENT_METER.reset(token)
        try:
            owner.close()
            if owner.shell._thread is not None and owner.shell._thread.is_alive():
                raise RuntimeError('Submission owner thread has not stopped; cleanup unconfirmed')
            cleanup_complete = True
        except Exception as exc:
            failure = {'type': type(exc).__name__, 'message': str(exc), 'stage': 'cleanup'}
    checkpoint_error=None
    confirmed_submission = (cleanup_complete and failure is None and
        owner.submission is not None and owner.submission.get('explicit') is True)
    checkpoint_status = 'not_needed_for_success' if confirmed_submission else 'unavailable'
    if not confirmed_submission and cleanup_complete and agent is not None and (owner.private/'task.traj').exists():
        try:
            from ..runtime.swe_workspace import digest
            owner.save_recovery_state()
            outputs=meter.responses.outputs if meter and meter.responses is not None else {}
            response_file=owner.private/'RESPONSES_CHECKPOINT.json'
            response_file.write_text(json.dumps([{'ids':list(k),'output':v} for k,v in outputs.items()],ensure_ascii=False),encoding='utf8')
            state={'version':2,'consumed_calls':previous_calls+len(calls),'call_limit':total_call_limit,
                'consumed_seconds':time.monotonic()-started+(continuation['consumed_seconds'] if continuation else 0),
                'source':str(source) if continuation is not None else None,
                'binding':continuation_binding(task,config),
                'sha256':{name:digest(owner.private/name) for name in
                    ('task.traj','WORKSPACE_CHECKPOINT.json','RESPONSES_CHECKPOINT.json')}}
            (owner.private/'CONTINUATION_STATE.json').write_text(json.dumps(state,ensure_ascii=False),encoding='utf8')
            checkpoint_status='saved'
        except Exception as exc:
            # Checkpoint storage is not task correctness. Do not invalidate a
            # delivered result, but refuse future automatic continuation.
            checkpoint_error=f'{type(exc).__name__}: {exc}'
            checkpoint_status='failed'
    if config.swe_recover_submission and not owner.submission and cleanup_complete:
        recovery = recover_submission(owner, stop_reason)
    if stop_reason and failure is None and (not owner.submission or recovery is not None):
        failure = {'type': 'AgentStopped', 'code': stop_reason,
                   'message': 'Agent stopped; any file recovery is recorded separately'}
    recovered = recovery is not None and recovery.get('status') == 'accepted'
    success = owner.submission is not None and cleanup_complete and (failure is None or recovered)
    selected = owner.submission['paths'] if success else []
    total, provider = time.monotonic() - started, sum(c['seconds'] for c in calls)
    retry_wait = sum(c.get('retry_wait_seconds', 0) for c in calls)
    budget_wait = meter.budget_queue_seconds if meter else 0.0
    (owner.private / 'calls.json').write_text(json.dumps(calls, indent=2), encoding='utf-8')
    result = StandaloneRunResult(task_id=task.task_id, run_dir=str(owner.run_dir),
        attempts=[], success=success, selected_attempt=None,
        sdk_usage={'provider_calls': len(calls), 'credits': sum(c.get('credits', 0) for c in calls),
                   'unknown_credit_reservations': sum(c.get('unknown_credit_reservation', 0) for c in calls),
                   'offline_scripted': config.swe_offline_actions is not None},
        transcript_path=str(owner.private / 'task.traj'), selected_artifacts=selected,
        selected_output_dir=str(Path(selected[0]).parent) if selected else '',
        latency_breakdown={'delivery_seconds': total, 'provider_seconds': provider,
                           'network_retry_wait_seconds': retry_wait,
                           'budget_queue_seconds': budget_wait,
                           'local_seconds': max(0, total-provider-retry_wait-budget_wait)},
        task_outcome={'submitted': owner.submission is not None, 'failure': failure,
                      'stop_reason': stop_reason, 'recovered_submission': recovered,
                      'recovery': recovery, 'cleanup_complete': cleanup_complete,
                      'campaign_accounting': ledger.summary() if ledger else None,
                      'controller': 'swe', 'admission': admission,
                      'previous_calls':previous_calls,'checkpoint_error':checkpoint_error,
                      'checkpoint_status':checkpoint_status,
                      'agent_info': agent.info if agent is not None else {}})
    (owner.run_dir / 'result.json').write_text(json.dumps(result.to_dict(), indent=2), encoding='utf-8')
    return result
