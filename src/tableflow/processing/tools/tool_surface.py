"""One model-facing query vocabulary over the existing validated readers.

No workbook I/O or execution lives here. The registry also drives help, so
documentation and dispatch cannot acquire separate lists of capabilities.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..runtime.observation_contract import normalize_observe_requests, OBSERVATION_FIELD_ALIASES
from ..runtime.query_protocol import (
    QueryNormalizationError,
    normalize_query_request,
)


TARGET_KEYS = {'path', 'candidate_id', 'artifact_name'}


def _field_schema(*, object_fields: bool = False) -> dict[str, Any]:
    if object_fields:
        return {
            'type': 'array', 'maxItems': 50,
            'items': {'type': 'string', 'minLength': 1},
            'description': 'Exact native object property names; unsupported properties are reported as unavailable.',
        }
    return {
        'type': 'array', 'minItems': 1, 'maxItems': 8,
        'items': {
            'type': 'string',
            'enum': ['value', 'formula', 'calculation', 'format', 'style',
                     'context', 'dependencies', 'reference_facts', *OBSERVATION_FIELD_ALIASES],
        },
        'description': 'Default cells/ranges/sheet: value and formula with necessary status. Add format/style/calculation explicitly. number_format aliases the format group.',
    }


def _target_properties(*, include_path: bool = True) -> dict[str, Any]:
    if not include_path:
        return {}
    properties: dict[str, Any] = {}
    properties['path'] = {'type': 'string'}
    properties.update({
        'candidate_id': {'type': 'string'},
        'artifact_name': {'type': 'string'},
    })
    return properties


def _query_definition(
    *,
    reader: str,
    allowed: set[str],
    required: tuple[str, ...] = (),
    description: str,
    example: dict[str, Any],
    properties: dict[str, Any] | None = None,
    target: bool = True,
) -> dict[str, Any]:
    """Build one immutable public query contract.

    ``query_arguments`` uses ``allowed`` for runtime validation while help and
    callers that need a schema use the same ``properties``/``required`` data.
    The reader name is deliberately stored here rather than repeated in the
    unified dispatcher.
    """

    public_properties = _target_properties(include_path=target)
    if properties:
        public_properties.update(properties)
    return {
        'reader': reader,
        'allowed': frozenset(allowed),
        'required': tuple(required),
        'description': description,
        'example': deepcopy(example),
        'schema': {
            'type': 'object',
            'properties': public_properties,
            'required': list(required),
            'additionalProperties': False,
        },
    }


# This is the single public vocabulary for ``inspect_table``.  Individual
# reader functions retain their legacy schemas for compatibility with direct
# callers, but unified dispatch, query validation and processing_help all
# derive from this registry.  The registry contains no target-selection or
# business heuristics: it only describes argument shapes and backend mapping.
QUERY_REGISTRY: dict[str, dict[str, Any]] = {
    'files': _query_definition(
        reader='list_input_files', allowed=set(), target=False,
        description='List copied public input files.',
        example={'kind': 'files'},
    ),
    'workbook': _query_definition(
        reader='inspect_workbook', allowed=TARGET_KEYS,
        description='Inspect workbook sheet names, dimensions, used ranges and formula counts.',
        example={'kind': 'workbook'},
    ),
    'sheet': _query_definition(
        reader='inspect_sheet',
        allowed=TARGET_KEYS | {'sheet', 'rows', 'cols', 'start_row', 'start_col',
                                'include_cell_facts', 'fields'},
        required=('sheet',),
        description='Inspect one explicit sheet page; fields select value/formula/calculation/format/style. Use cells for context/dependencies/reference_facts.',
        example={'kind': 'sheet', 'sheet': 'Model', 'fields': ['value', 'formula']},
        properties={
            'sheet': {'type': 'string'},
            'rows': {'type': 'integer', 'minimum': 1},
            'cols': {'type': 'integer', 'minimum': 1},
            'start_row': {'type': 'integer', 'minimum': 1},
            'start_col': {'type': 'integer', 'minimum': 1},
            'include_cell_facts': {'type': 'boolean'},
            'fields': _field_schema(),
        },
    ),
    'search': _query_definition(
        reader='find_workbook_cells',
        allowed=TARGET_KEYS | {'queries', 'sheets', 'match_mode', 'max_hits_per_query',
                                'offset', 'include_formulas', 'include_context', 'context_radius'},
        required=('queries',),
        description='Find every bounded match for supplied labels or values; search never chooses a target.',
        example={'kind': 'search', 'queries': ['Revenue', 'Total Revenue']},
        properties={
            'queries': {'type': 'array', 'minItems': 1, 'maxItems': 16, 'items': {'type': 'string'}},
            'sheets': {'type': 'array', 'maxItems': 16, 'items': {'type': 'string'}},
            'match_mode': {'type': 'string', 'enum': ['exact', 'contains']},
            'max_hits_per_query': {'type': 'integer', 'minimum': 1, 'maximum': 30},
            'offset': {'type': 'integer', 'minimum': 0},
            'include_formulas': {'type': 'boolean'},
            'include_context': {'type': 'boolean'},
            'context_radius': {'type': 'integer', 'minimum': 0, 'maximum': 2},
        },
    ),
    'cells': _query_definition(
        reader='inspect_workbook_cells',
        allowed=TARGET_KEYS | {'sheet', 'cells', 'context_radius', 'include_dependencies',
                                'include_reference_facts', 'fields'},
        required=('cells',),
        description=(
            'Read up to twenty exact cells using the requested fields.'
        ),
        example={'kind': 'cells', 'sheet': 'Model', 'cells': ['A1', 'B2'],
                 'fields': ['value', 'formula']},
        properties={
            'sheet': {'type': 'string'},
             'cells': {
                 'type': 'array', 'minItems': 1, 'maxItems': 20,
                 'items': {
                     'anyOf': [
                         {'type': 'string'},
                         {
                             'type': 'object',
                             'properties': {
                                 'sheet': {'type': 'string'},
                                 'cell': {'type': 'string'},
                             },
                             'required': ['sheet', 'cell'],
                             'additionalProperties': False,
                         },
                     ],
                 },
             },
            'context_radius': {'type': 'integer', 'minimum': 0, 'maximum': 2},
            'include_dependencies': {'type': 'boolean'},
            'include_reference_facts': {'type': 'boolean'},
            'fields': _field_schema(),
        },
    ),
    'ranges': _query_definition(
        reader='inspect_ranges', allowed=TARGET_KEYS | {'sheet', 'ranges', 'fields', 'include_cell_facts'}, required=('ranges',),
        description='Read up to eight exact ranges; fields select value/formula/calculation/format/style. Use cells for context/dependencies/reference_facts.',
        example={'kind': 'ranges', 'sheet': 'Model', 'ranges': ['A1:D8'],
                 'fields': ['value', 'formula']},
        properties={
            'sheet': {'type': 'string'},
             'ranges': {
                 'type': 'array', 'minItems': 1, 'maxItems': 8,
                 'items': {
                     'anyOf': [
                         {'type': 'string'},
                         {
                             'type': 'object',
                             'properties': {
                                 'sheet': {'type': 'string'},
                                 'range': {'type': 'string'},
                                 'include_cell_facts': {'type': 'boolean'},
                                 'fields': _field_schema(),
                             },
                             'required': ['sheet', 'range'],
                             'additionalProperties': False,
                         },
                     ],
                 },
             },
            'fields': _field_schema(),
            'include_cell_facts': {
                'type': 'boolean',
                'description': 'Optional default for every range; a per-range value overrides it.',
            },
        },
    ),
    'objects': _query_definition(
        reader='inspect_workbook_objects',
        allowed=TARGET_KEYS | {'object_kind', 'object_id', 'object_name', 'sheet', 'fields',
                                'offset', 'limit', 'property_offset', 'property_limit'},
        description='Inspect an exact workbook object after a directory query; omitted object_kind returns the directory only.',
        example={'kind': 'objects', 'object_kind': 'chart', 'sheet': 'Model'},
        properties={
            'object_kind': {'type': 'string', 'default': 'directory', 'enum': [
                'directory', 'workbook', 'sheet', 'layout', 'filter', 'chart', 'pivot',
                'conditional_formatting', 'table', 'validation', 'name',
            ]},
            'object_id': {'type': 'string'},
            'object_name': {'type': 'string'},
            'sheet': {'type': 'string'},
            'fields': _field_schema(object_fields=True),
            'offset': {'type': 'integer', 'minimum': 0},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50},
            'property_offset': {'type': 'integer', 'minimum': 0},
            'property_limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
        },
    ),
    'dependencies': _query_definition(
        reader='trace_workbook_dependencies', allowed=TARGET_KEYS | {'cells', 'direction', 'max_depth', 'max_nodes'},
        required=('cells',), description='Trace bounded static precedents and dependents.',
        example={'kind': 'dependencies', 'cells': [{'sheet': 'Model', 'cell': 'B2'}]},
        properties={
            'cells': {
                'type': 'array', 'minItems': 1, 'maxItems': 16,
                'items': {
                    'type': 'object',
                    'properties': {
                        'sheet': {'type': 'string'},
                        'cell': {'type': 'string'},
                    },
                    'required': ['sheet', 'cell'],
                    'additionalProperties': False,
                },
            },
            'direction': {'type': 'string', 'enum': ['precedents', 'dependents', 'both']},
            'max_depth': {'type': 'integer', 'minimum': 0, 'maximum': 12},
            'max_nodes': {'type': 'integer', 'minimum': 1, 'maximum': 120},
        },
    ),
    'formulas': _query_definition(
        reader='formula_cells', allowed=TARGET_KEYS | {'sheet', 'limit', 'start_row', 'start_col'},
        required=('sheet',), description='List a bounded page of formula-bearing cells.',
        example={'kind': 'formulas', 'sheet': 'Model'},
        properties={
            'sheet': {'type': 'string'},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
            'start_row': {'type': 'integer', 'minimum': 1},
            'start_col': {'type': 'integer', 'minimum': 1},
        },
    ),
    'table': _query_definition(
        reader='describe_tabular_input', allowed=TARGET_KEYS | {'sheet'}, required=('path',),
        description='Describe a public tabular input.',
        example={'kind': 'table', 'path': 'data.csv'},
        properties={'sheet': {'type': 'string'}},
    ),
    'rows': _query_definition(
        reader='preview_rows', allowed=TARGET_KEYS | {'sheet', 'rows', 'cols', 'start_row', 'start_column'},
        required=('path',), description='Preview a bounded page from a public tabular input.',
        example={'kind': 'rows', 'path': 'data.csv', 'rows': 8},
        properties={
            'sheet': {'type': 'string'}, 'rows': {'type': 'integer', 'minimum': 1},
            'cols': {'type': 'integer', 'minimum': 1}, 'start_row': {'type': 'integer', 'minimum': 1},
            'start_column': {'type': 'integer', 'minimum': 1},
        },
    ),
    'stats': _query_definition(
        reader='column_stats', allowed=TARGET_KEYS | {'column', 'sheet'}, required=('path', 'column'),
        description='Return lightweight statistics for a public tabular column.',
        example={'kind': 'stats', 'path': 'data.csv', 'column': 'amount'},
        properties={'column': {'type': 'string'}, 'sheet': {'type': 'string'}},
    ),
    'counts': _query_definition(
        reader='value_counts', allowed=TARGET_KEYS | {'column', 'sheet', 'top_k'}, required=('path', 'column'),
        description='Return top-k values for a public tabular column.',
        example={'kind': 'counts', 'path': 'data.csv', 'column': 'status'},
        properties={'column': {'type': 'string'}, 'sheet': {'type': 'string'},
                    'top_k': {'type': 'integer', 'minimum': 1, 'maximum': 50}},
    ),
    'join_keys': _query_definition(
        reader='infer_join_keys', allowed=TARGET_KEYS | {'left_path', 'right_path'},
        required=('left_path', 'right_path'), description='Compare public tabular inputs for likely exact join keys.',
        example={'kind': 'join_keys', 'left_path': 'left.csv', 'right_path': 'right.csv'},
        properties={'left_path': {'type': 'string'}, 'right_path': {'type': 'string'}},
    ),
}

# Keep the historical exported mapping for callers that imported it directly;
# it is now derived from the registry rather than maintained separately.
READERS = {kind: definition['reader'] for kind, definition in QUERY_REGISTRY.items()}

# Workspace queries address workbook files, not the input-only pandas helpers.
# Keep schema, help and admission on the same set of supported selectors.
WORKSPACE_QUERY_KINDS = tuple(kind for kind in QUERY_REGISTRY
                            if kind not in {'files', 'table', 'rows', 'stats', 'counts', 'join_keys'})


def workspace_query_contract(kind: str) -> dict[str, Any]:
    if kind not in WORKSPACE_QUERY_KINDS:
        raise ValueError('Unsupported workbook query kind; use run_python for tabular analysis')
    contract = query_contract(kind)
    schema = contract['schema']
    for selector in ('candidate_id', 'artifact_name'):
        schema['properties'].pop(selector, None)
    schema['properties']['path'] = {'type': 'string', 'minLength': 1,
        'description': 'Explicit input/, work/ or output/ workbook path.'}
    schema['required'] = list(dict.fromkeys([*schema['required'], 'path']))
    example = {**contract['example'], 'path': 'output/result.xlsx'}
    return {'kind': kind, 'description': contract['description'],
            'schema': schema, 'example': {'requests': [example]},
            'tool': 'table_observe'}


def workspace_query_schema() -> dict[str, Any]:
    query = deepcopy(QUERY_REQUEST_SCHEMA['anyOf'][0])
    query['properties']['kind']['enum'] = list(WORKSPACE_QUERY_KINDS)
    for selector in ('candidate_id', 'artifact_name'):
        query['properties'].pop(selector, None)
    query['properties']['path'] = {'type': 'string', 'minLength': 1}
    query['required'] = ['kind', 'path']
    return query

# Add the discriminator after construction so every kind's schema remains
# generated from the same definition while ``query_arguments`` continues to
# accept the historical ``{'kind': ..., ...}`` shape.
for _kind, _definition in QUERY_REGISTRY.items():
    _properties = dict(_definition['schema'].get('properties') or {})
    _definition['schema']['properties'] = {
        'kind': {'type': 'string', 'const': _kind},
        **_properties,
    }
    _definition['schema']['required'] = [
        'kind', *_definition['required']
    ]


def _schema_without_target(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a request schema for an already-bound candidate/input target."""

    result = deepcopy(schema)
    properties = dict(result.get('properties') or {})
    # ``artifact_name`` still disambiguates which workbook a candidate script
    # produced; path and candidate_id are supplied by the enclosing tool.
    for key in ('path', 'candidate_id'):
        properties.pop(key, None)
    result['properties'] = properties
    required = [
        key for key in result.get('required') or []
        if key not in {'path', 'candidate_id'}
    ]
    result['required'] = required
    return result


def _compact_query_schema(kinds: list[str], *, include_target: bool) -> dict[str, Any]:
    """Build the one model-facing query shape without duplicating 14 schemas.

    The registry above remains the authoritative per-kind contract used by
    ``query_contract`` and runtime validation.  ``tools/list`` must not embed
    that contract once for every alternative (and once again for observations)
    because it needlessly expands every model context.  This compact transport
    shape lists the union of public fields once and leaves kind-specific
    required/enum/range checks to ``query_arguments`` and the shared
    normalizer.  The exact low-frequency contract is available through
    ``processing_help``.
    """

    def array_of_strings(*, maximum: int | None = None) -> dict[str, Any]:
        schema: dict[str, Any] = {
            'type': 'array',
            'items': {'type': 'string'},
        }
        if maximum is not None:
            schema['maxItems'] = maximum
        return schema

    properties: dict[str, Any] = {
        'kind': {'type': 'string', 'enum': list(kinds)},
        'artifact_name': {'type': 'string'},
        'path': {'type': 'string'},
        'candidate_id': {'type': 'string'},
        'sheet': {'type': 'string'},
        'cells': {
            'type': 'array',
            'minItems': 1,
            'maxItems': 20,
            'items': {
                'anyOf': [
                    {'type': 'string'},
                    {
                        'type': 'object',
                        'properties': {
                            'sheet': {'type': 'string'},
                            'cell': {'type': 'string'},
                        },
                        # Keep the generic public shape unambiguous.  The
                        # exact ``cells`` contract still accepts a top-level
                        # sheet with string addresses; object entries use an
                        # explicit sheet because the same shape is also used
                        # by ``dependencies``, whose reader has no shorthand.
                        'required': ['sheet', 'cell'],
                        'additionalProperties': False,
                    },
                ],
            },
        },
        'ranges': {
            'type': 'array',
            'minItems': 1,
            'maxItems': 8,
            'items': {
                'anyOf': [
                    {'type': 'string'},
                    {
                        'type': 'object',
                        'properties': {
                            'sheet': {'type': 'string'},
                            'range': {'type': 'string'},
                            'fields': array_of_strings(maximum=8),
                            'include_cell_facts': {'type': 'boolean'},
                        },
                        'required': ['range'],
                        'additionalProperties': False,
                    },
                ],
            },
        },
        'fields': array_of_strings(maximum=50),
        'include_cell_facts': {'type': 'boolean'},
        'context_radius': {'type': 'integer', 'minimum': 0, 'maximum': 2},
        'include_dependencies': {'type': 'boolean'},
        'include_reference_facts': {'type': 'boolean'},
        'queries': array_of_strings(maximum=16),
        'sheets': array_of_strings(maximum=16),
        'match_mode': {'type': 'string'},
        'max_hits_per_query': {'type': 'integer', 'minimum': 1, 'maximum': 30},
        'offset': {'type': 'integer', 'minimum': 0},
        'include_formulas': {'type': 'boolean'},
        'include_context': {'type': 'boolean'},
        'rows': {'type': 'integer', 'minimum': 1},
        'cols': {'type': 'integer', 'minimum': 1},
        'start_row': {'type': 'integer', 'minimum': 1},
        'start_col': {'type': 'integer', 'minimum': 1},
        'start_column': {'type': 'integer', 'minimum': 1},
        'object_kind': {'type': 'string'},
        'object_id': {'type': 'string'},
        'object_name': {'type': 'string'},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
        'property_offset': {'type': 'integer', 'minimum': 0},
        'property_limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
        'direction': {'type': 'string'},
        'max_depth': {'type': 'integer', 'minimum': 0, 'maximum': 12},
        'max_nodes': {'type': 'integer', 'minimum': 1, 'maximum': 120},
        'column': {'type': 'string'},
        'top_k': {'type': 'integer', 'minimum': 1, 'maximum': 50},
        'left_path': {'type': 'string'},
        'right_path': {'type': 'string'},
    }
    if not include_target:
        properties.pop('path', None)
        properties.pop('candidate_id', None)
    return {
        'type': 'object',
        'properties': properties,
        'required': ['kind'],
        'additionalProperties': False,
    }


# Keep the outer batch callable when one item is malformed.  The runtime
# validator then returns a per-item ``invalid_request`` record, preserving
# successful siblings instead of MCP rejecting the whole batch before the
# handler can report partial results.
_QUERY_PROTOCOL_FALLBACK = {
    'type': 'object',
    'properties': {'kind': {'type': 'string'}},
    'additionalProperties': True,
}

# The exact registry schemas are deliberately not embedded in every model
# context.  This compact shape lists each public field once; the fallback only
# permits malformed items to reach the runtime for a precise item-level error.
_QUERY_ITEM_FALLBACK = {
    'anyOf': [
        deepcopy(_QUERY_PROTOCOL_FALLBACK),
        {'type': 'string'},
        {'type': 'number'},
        {'type': 'boolean'},
        {'type': 'null'},
    ],
}

QUERY_REQUEST_SCHEMA = {
    'anyOf': [
        _compact_query_schema(list(QUERY_REGISTRY), include_target=True),
        _QUERY_ITEM_FALLBACK,
    ],
}

# ``execute_candidate.observe`` is bound to the newly created candidate and
# therefore exposes only the three workbook observation kinds.  It uses the
# same compact shape and runtime normalizer as input/candidate inspect_table.
OBSERVATION_REQUEST_SCHEMA = {
    'anyOf': [
        _compact_query_schema(['cells', 'ranges', 'objects'], include_target=False),
        _QUERY_ITEM_FALLBACK,
    ],
}

# ``observe`` is optional evidence attached to an otherwise valid candidate.
# Its strict alternatives document the public grammar; the permissive
# alternatives let the handler retain a scalar/oversized malformed value as
# an observation error without re-running or discarding the candidate.
OPTIONAL_OBSERVE_SCHEMA = {
    'anyOf': [
        {
            'type': 'array',
            'minItems': 1,
            'maxItems': 8,
            'items': OBSERVATION_REQUEST_SCHEMA,
        },
        {'type': 'array'},
        {'type': 'object'},
        {'type': 'string'},
        {'type': 'number'},
        {'type': 'boolean'},
        {'type': 'null'},
    ],
}


INSPECTION_SCHEMA = {
    'type': 'object',
    'properties': {
        **_target_properties(include_path=True),
        'requests': {
            'description': 'One or more explicit query objects.',
            'anyOf': [
                {
                    'type': 'array',
                    'minItems': 1,
                    'maxItems': 8,
                    'items': QUERY_REQUEST_SCHEMA,
                },
                # The legacy single-object shorthand is still accepted by
                # the runtime.  Keep it intentionally compact here: the
                # detailed per-kind shape is already present in the array
                # item schema and is available through processing_help.
                _QUERY_ITEM_FALLBACK,
            ],
        },
    },
    'required': ['requests'],
    'additionalProperties': False,
}


def _core_query_schema() -> dict[str, Any]:
    """Advertise common arguments, not the union of every specialized query.

    This is presentation only. QUERY_REGISTRY/query_arguments remain the exact
    validator and help source. Additional fields and malformed batch members
    still reach that validator, preserving partial-success/error semantics.
    No tool discovery or mandatory help call is introduced.
    """
    full = _compact_query_schema(list(QUERY_REGISTRY), include_target=True)
    common = {'kind', 'artifact_name', 'sheet', 'cells', 'ranges', 'fields',
              'object_kind', 'object_id', 'object_name', 'path', 'candidate_id'}
    properties = {key: value for key, value in full['properties'].items() if key in common}
    # Ordinary file/row/search/computation work already has Python. Do not
    # advertise a second tabular programming vocabulary in every request.
    # All registered kinds/arguments remain callable and documented on demand;
    # this is not a second validator or a silent runtime projection.
    properties['kind'] = {'type': 'string', 'description':
                         'Exact facts: cells, ranges, objects, dependencies. Other query contracts: processing_help.'}
    # Exact nesting/limits are still in query_contract. Keep common address
    # forms discoverable without repeating nested schema dictionaries twice.
    properties['cells'] = {'type': 'array', 'items': {},
                           'description': 'A1 strings with sheet, or {sheet,cell} objects.'}
    properties['ranges'] = {'type': 'array', 'items': {},
                            'description': 'A1:B3 strings require sheet; for multiple sheets use {sheet,range,fields?} objects.'}
    properties['fields']['description'] = (
        'Default cells/ranges/sheet: value, formula and necessary status. Optional calculation, format (alias number_format), style; '
        'cells also context, dependencies, reference_facts. Objects: property names. Not a search parameter.'
    )
    return {'anyOf': [
        {'type': 'object', 'properties': properties, 'required': ['kind'],
         'additionalProperties': True,
         'description': "Other per-kind parameters: processing_help(topic='query', name=kind)."},
        deepcopy(_QUERY_ITEM_FALLBACK),
    ]}


CORE_INSPECTION_SCHEMA = deepcopy(INSPECTION_SCHEMA)
CORE_INSPECTION_SCHEMA['properties']['requests']['anyOf'][0]['items'] = _core_query_schema()
CORE_OPTIONAL_OBSERVE_SCHEMA = deepcopy(OPTIONAL_OBSERVE_SCHEMA)
CORE_OPTIONAL_OBSERVE_SCHEMA['anyOf'][0]['items'] = {
    'type': 'object',
    'description': 'Same query objects as inspect_table; kinds: cells, ranges, objects.',
}


def query_contract(kind: str, *, candidate_python_hint: str | None = None) -> dict[str, Any]:
    """Return a detached public contract for one registered query kind."""

    if kind not in QUERY_REGISTRY:
        raise KeyError(kind)
    definition = QUERY_REGISTRY[kind]
    return {
        'kind': kind,
        'reader': definition['reader'],
        'allowed': sorted(definition['allowed']),
        'required': ['kind', *definition['required']],
        'description': (
            definition['description']
            + f' Input targets only; saved tabular data uses {candidate_python_hint}.'
            if kind in {'table', 'rows', 'stats', 'counts', 'join_keys'} and candidate_python_hint
            else definition['description']
        ),
        'example': deepcopy(definition['example']),
        'schema': deepcopy(definition['schema']),
    }


def query_arguments(
    raw: dict[str, Any], target: dict[str, Any], *, candidate_python_hint: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Return backend calls for an explicit request; no semantic routing."""
    if not isinstance(raw, dict):
        raise ValueError('Each request must be an object with kind')
    # Search historically used ``sheet`` in one path and ``sheets`` in
    # another.  Normalize that compatibility alias before the registry checks
    # fields, while deliberately leaving the singular range/cell ABI intact.
    kind = raw.get('kind')
    if kind == 'search':
        try:
            raw = normalize_query_request(raw).request
        except QueryNormalizationError as exc:
            raise ValueError(f'{exc.code}: {exc}') from exc
        kind = raw.get('kind')
    if kind not in QUERY_REGISTRY:
        raise ValueError('kind must be one of: ' + ', '.join(QUERY_REGISTRY))
    definition = QUERY_REGISTRY[kind]
    unknown = sorted(
        (key for key in raw if key != 'kind' and key not in definition['allowed']),
        key=str,
    )
    if unknown:
        allowed = ', '.join(sorted(definition['allowed'])) or '(none)'
        raise ValueError(
            f"unknown {kind} request field(s): {', '.join(map(str, unknown))}; "
            f"allowed fields: {allowed}"
        )
    args = {k: v for k, v in raw.items() if k != 'kind'}
    for key, value in target.items():
        if key in args and args[key] != value:
            raise ValueError(f'Request {key} conflicts with the batch target')
        args[key] = value
    if kind in {'table', 'rows', 'stats', 'counts', 'join_keys'} and args.get('candidate_id'):
        # These legacy pandas helpers resolve input paths only. Never silently
        # fall back to the input when a caller explicitly requests a candidate.
        raise ValueError('For candidate tabular data use ' + (
            candidate_python_hint or 'run_python(code=...) on the saved workbook path'))
    missing = [
        key for key in definition['required']
        if key not in args or args[key] in (None, '')
    ]
    if missing:
        raise ValueError(
            f"{kind} request missing required field(s): {', '.join(missing)}"
        )
    if args.get('path') and args.get('candidate_id'):
        if raw.get('path') and not target.get('path'):
            # A request-local input selector must not change meaning because
            # an outer scope selected a candidate.
            raise ValueError('Choose input path OR candidate_id, not both')
        # With an explicit candidate, a plain filename denotes that candidate's
        # artifact, never an input or a filesystem path. The existing candidate
        # resolver remains responsible for membership and authorization.
        path = args['path']
        if (not isinstance(path, str) or path in {'.', '..'}
                or any(char in path for char in ('/', '\\', ':'))):
            raise ValueError('With candidate_id use artifact_name or a plain artifact filename, not a path')
        if args.get('artifact_name') and args['artifact_name'] != path:
            raise ValueError('path conflicts with candidate artifact_name')
        args['artifact_name'] = args.pop('path')
    identity = {k: v for k, v in args.items() if k in TARGET_KEYS}
    if kind in {'cells', 'ranges', 'objects'}:
        paging = {k: args[k] for k in ('offset', 'limit', 'property_offset', 'property_limit') if k in args} if kind == 'objects' else {}
        normalized, error = normalize_observe_requests({
            'kind': kind, **{k: v for k, v in args.items() if k not in TARGET_KEYS and k not in paging}
        }, default_fields=('value', 'formula'))
        if error:
            raise ValueError(error)
        calls = []
        for item in normalized or []:
            if item.get('status') == 'invalid_request':
                raise ValueError(item['reason'])
            fields = item.get('fields')
            if kind == 'cells':
                for offset in range(0, len(item['cells']), 16):
                    call = {
                        **identity,
                        'cells': [
                            {'sheet': item['sheet'], 'cell': c}
                            for c in item['cells'][offset:offset+16]
                        ],
                        'context_radius': item.get('context_radius', 1),
                        'include_dependencies': bool(item.get('include_dependencies', False)),
                        'include_reference_facts': bool(item.get('include_reference_facts', False)),
                    }
                    if fields is not None:
                        call['fields'] = fields
                    calls.append(call)
            elif kind == 'ranges':
                calls.append({
                    **identity,
                    'ranges': [
                        {
                            'sheet': item['sheet'],
                            'range': r,
                            **({'fields': fields} if fields is not None else {}),
                            **({'include_cell_facts': item['include_cell_facts']}
                               if 'include_cell_facts' in item else {}),
                        }
                        for r in item['ranges']
                    ],
                })
            else:
                calls.append({**identity, **{k: v for k, v in item.items()
                              if k in {'sheet', 'object_id', 'object_name', 'fields'}},
                              'kind': item['object_kind'], **paging})
        return definition['reader'], calls
    if kind == 'files' and identity:
        raise ValueError('files lists public inputs only; use workbook to inspect a candidate')
    if kind == 'sheet' and args.get('fields') is None and args.get('include_cell_facts') is not False:
        args['fields'] = ['value', 'formula']
    return definition['reader'], [args]


def unify_continuations(value):
    """Translate explicit old reader continuations, not evidence or formulas."""
    if isinstance(value, list):
        return [unify_continuations(item) for item in value]
    if not isinstance(value, dict):
        return value
    opaque = {'value', 'values', 'calculated_value', 'formula', 'preview', 'matrix', 'text', 'formula_metadata'}
    result = {key: item if key in opaque else unify_continuations(item) for key, item in value.items()}
    reverse = {name: kind for kind, name in READERS.items()}
    name = result.get('tool')
    arguments = result.get('arguments')
    if name in reverse and isinstance(arguments, dict):
        kind = reverse[name]
        request = {k: v for k, v in arguments.items() if k not in TARGET_KEYS}
        if kind == 'objects':
            request['object_kind'] = request.pop('kind', 'directory')
        request['kind'] = kind
        target = {k: v for k, v in arguments.items() if k in TARGET_KEYS and v not in (None, '')}
        result.update(tool='inspect_table', arguments={**target, 'requests':[request]})
    return result


def workspace_continuations(value):
    """Project reader-generated links, leaving workbook values and formulas opaque."""
    if isinstance(value, list):
        return [workspace_continuations(item) for item in value]
    if not isinstance(value, dict):
        return value
    opaque = {'value', 'values', 'calculated_value', 'formula', 'preview', 'matrix', 'text', 'formula_metadata'}
    result = {key: item if key in opaque else workspace_continuations(item) for key, item in value.items()}
    if result.get('tool') == 'inspect_table' and isinstance(result.get('arguments'), dict):
        args = result['arguments']
        if not args.get('candidate_id') and isinstance(args.get('requests'), list):
            requests = [{**({'path':args['path']} if args.get('path') else {}), **request}
                        for request in args['requests']]
            result.update(tool='table_observe', arguments={'requests':requests})
    return result


INSPECTION_DESCRIPTION = """Read without code/Excel. path selects input; candidate_id selects saved output.
With candidate_id, a plain path filename aliases artifact_name in that candidate only.
Batch up to 8 requests; the execution tool's optional observe argument uses the same grammar. Example:
{"kind":"ranges","sheet":"Model","ranges":["A1:D8"],"fields":["value"]}.
Use fields=[value] for values; add formula/calculation/format/style as needed.
context/dependencies/reference_facts require cells, not sheet/ranges.
Tabular table/rows/stats/counts/join_keys accept inputs only; use Python for saved tabular results.
Search yields matches, not write targets. processing_help(topic='query',name=kind) gives exact parameters.
Unavailable calculation is not a number. Replies explain their view and exact continuation.
cell_fact_defaults applies only to that block's cell facts, with explicit cell overrides; observation_<key> preserves conflicting outer context."""
