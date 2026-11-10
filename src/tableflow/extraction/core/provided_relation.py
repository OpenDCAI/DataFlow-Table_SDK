"""Plan explicit reuse of a caller-attested starting relation; never execute it."""

from collections.abc import Mapping
import re


def _name(value):
    return (isinstance(value, str) and bool(value.strip())
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _namespace(value):
    # A string is one identifier, not a dotted path to guess or split.
    parts = [value] if isinstance(value, str) else value
    if not isinstance(parts, (list, tuple)) or not parts or not all(_name(part) for part in parts):
        return None
    return tuple(part.casefold() for part in parts)


def prepare_provided_relation(requested_name, relations, required_columns=(), allow_reuse=False,
                              *, requested_namespace=None):
    """Return a SELECT-* candidate for one explicitly requested provided result.

    ``relations`` is a list/tuple of mappings with ``name``, ``namespace``
    (one string or explicit identifier components), ``input_alias``, ``columns``
    (strings), and ``provenance``. Required provenance fields are
    ``origin='provided_at_start'``, 64-hex ``source_sha256`` and
    ``snapshot_sha256``, and ``roundtrip_verified=True`` (a real bool).

    The trusted adapter owns start-time capture, hash/round-trip validation,
    contract stability and binding input_alias to that immutable snapshot.
    Hash syntax and the adapter's attestation are checked here, not independently
    verified. No I/O, execution, data mutation or business-correctness inference
    occurs. Execution and final output validation remain the caller's job.

    Name/alias/column comparisons are case-insensitive. A name shared across
    namespaces is ambiguous unless requested_namespace explicitly selects one.
    Repeated required column names are idempotent membership requirements.
    Extra metadata, cell previews, grader labels and correctness claims are
    neither used nor copied into the result.
    """
    result = {'status': 'unsupported', 'reason': 'reuse_not_enabled', 'sql': None,
              'model_calls': 0, 'data_queries': 0, 'data_modified': False,
              'business_correctness_certified': False}
    if allow_reuse is not True:
        return result

    def refuse(reason, **details):
        return {**result, 'reason': reason, **details}

    if not _name(requested_name):
        return refuse('invalid_requested_identity')
    namespace = None
    if requested_namespace is not None:
        namespace = _namespace(requested_namespace)
        if namespace is None:
            return refuse('invalid_requested_namespace')
    if not isinstance(required_columns, (list, tuple)) or not all(_name(name) for name in required_columns):
        return refuse('invalid_required_columns')
    if not isinstance(relations, (list, tuple)):
        return refuse('invalid_relation_catalog')

    matches, aliases = [], []
    for relation in relations:
        if (not isinstance(relation, Mapping) or not _name(relation.get('name'))
                or _namespace(relation.get('namespace')) is None or not _name(relation.get('input_alias'))):
            return refuse('invalid_relation_catalog')
        aliases.append(relation['input_alias'].casefold())
        if (relation['name'].casefold() == requested_name.casefold()
                and (namespace is None or _namespace(relation['namespace']) == namespace)):
            matches.append(relation)
    if not matches:
        return refuse('requested_relation_not_found')
    if len(matches) != 1:
        return refuse('ambiguous_requested_identity')
    relation = matches[0]
    if aliases.count(relation['input_alias'].casefold()) != 1:
        return refuse('ambiguous_input_alias')
    columns = relation.get('columns')
    if not isinstance(columns, (list, tuple)) or not columns or not all(_name(name) for name in columns):
        return refuse('invalid_observed_columns')
    observed = {name.casefold() for name in columns}
    if len(observed) != len(columns):
        return refuse('ambiguous_observed_columns')
    missing = sorted({name for name in required_columns if name.casefold() not in observed})
    if missing:
        return refuse('missing_required_columns', missing_columns=missing)
    provenance = relation.get('provenance')
    if not isinstance(provenance, Mapping) or provenance.get('origin') != 'provided_at_start':
        return refuse('missing_starting_snapshot_provenance')
    for field in ('source_sha256', 'snapshot_sha256'):
        value = provenance.get(field)
        if not isinstance(value, str) or re.fullmatch(r'[0-9a-fA-F]{64}', value) is None:
            return refuse('invalid_snapshot_hashes')
    if provenance.get('roundtrip_verified') is not True:
        return refuse('snapshot_not_validated')
    alias = relation['input_alias'].replace('"', '""')
    return {**result, 'status': 'candidate', 'reason': 'explicit_provided_snapshot_reuse',
            'sql': 'SELECT * FROM "' + alias + '"', 'requested_name': requested_name,
            'relation_name': relation['name'], 'namespace': list(_namespace(relation['namespace'])),
            'input_alias': relation['input_alias'], 'required_columns': list(dict.fromkeys(required_columns)),
            'columns': list(columns),
            'provenance': {field: provenance[field] for field in
                           ('origin', 'source_sha256', 'snapshot_sha256', 'roundtrip_verified')},
            'scope': 'Provided-relation reuse baseline, not new SQL reasoning or proof of business correctness. '
                     'Adapter-attested starting snapshot only; preserve all columns, rows, duplicates and NULLs. '
                     'Caller must bind this alias to the validated snapshot and validate execution outputs.'}
