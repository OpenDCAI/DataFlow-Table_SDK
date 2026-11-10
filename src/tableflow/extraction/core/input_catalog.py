"""Expose a few caller-declared logical alternatives without choosing an answer."""

import time

from .logical_inputs import prepare_logical_inputs
from .native_engine import _table_name_from_spec


def prepare_input_catalog(datasource_specs, definitions, primary_inputs, *, candidate_inputs=(),
                          cache_directory, maximum_candidates=2, candidate_timeout_seconds=5,
                          timeout_seconds=30, maximum_definitions=32):
    """Keep primary inputs and optionally add at most two verified alternatives.

    Supply authorized upstream definitions, not downstream answer candidates.
    A candidate is optional, not a population constraint. Unavailable candidates
    leave the verified primary set untouched. No model, SQL rewrite or row repair
    is performed. Cache ownership/lifetime is the caller's, as for logical inputs.
    The extra time allowance bounds SQL preparation, not a hard OS file-I/O limit.
    """
    if type(maximum_candidates) is not int or not 0 <= maximum_candidates <= 2:
        raise ValueError('A catalog may prepare zero, one or two optional inputs.')
    if type(candidate_timeout_seconds) not in {int, float} or not 0 < candidate_timeout_seconds <= 30:
        raise ValueError('Candidate SQL preparation allowance must be positive and at most30 seconds.')
    if isinstance(candidate_inputs, (str, bytes)):
        raise ValueError('Pass a collection of candidate names, not a single string.')
    candidates = list(candidate_inputs)
    if any(not isinstance(name, str) or not name for name in candidates):
        raise ValueError('Candidate names must be nonempty strings.')
    sources, definitions, primary = list(datasource_specs), list(definitions), list(primary_inputs)
    base = prepare_logical_inputs(sources, definitions, primary, cache_directory=cache_directory,
        timeout_seconds=timeout_seconds, maximum_definitions=maximum_definitions)
    catalog = {'primary_inputs': primary, 'selected_candidates': [], 'skipped_candidates': [],
        'maximum_candidates': maximum_candidates, 'candidate_preparation_attempts': 0, 'model_calls': 0,
        'scope': 'Optional public source alternatives; neither mandatory inputs nor a correctness oracle.'}
    if base['status'] != 'prepared':
        return {**base, 'input_catalog': {**catalog, 'state': 'base_unavailable'}}
    visible = list(base['preferred_datasources'])
    names = {_table_name_from_spec(spec).casefold() for spec in visible}
    merged = list(base.get('prepared_definitions') or [])
    known_definitions = {row['name'].casefold() for row in merged}
    seen = set()
    started = time.monotonic()
    evidence = list(base['evidence'])
    for name in candidates:
        key = name.casefold()
        if key in seen or key in names:
            continue
        seen.add(key)
        if catalog['candidate_preparation_attempts'] >= maximum_candidates:
            catalog['skipped_candidates'].append({'name': name, 'reason': 'candidate_count_limit'})
            continue
        remaining = candidate_timeout_seconds - (time.monotonic() - started)
        if remaining <= 0:
            catalog['skipped_candidates'].append({'name': name, 'reason': 'candidate_time_allowance'})
            continue
        catalog['candidate_preparation_attempts'] += 1
        extra = prepare_logical_inputs(sources, definitions, [name], cache_directory=cache_directory,
            timeout_seconds=remaining, maximum_definitions=maximum_definitions)
        if extra['status'] != 'prepared':
            catalog['skipped_candidates'].append({'name': name, 'reason': extra['reason']})
            continue
        extra_definitions = extra.get('prepared_definitions') or []
        if len(known_definitions | {row['name'].casefold() for row in extra_definitions}) > maximum_definitions:
            catalog['skipped_candidates'].append({'name': name, 'reason': 'combined_definition_limit'})
            continue
        visible.extend(extra['preferred_datasources'])
        names.add(key)
        evidence.extend(extra['evidence'])
        for definition in extra_definitions:
            if definition['name'].casefold() not in known_definitions:
                merged.append(definition)
                known_definitions.add(definition['name'].casefold())
        catalog['selected_candidates'].append(name)
    catalog.update(state='prepared', candidate_elapsed_seconds=time.monotonic() - started)
    return {**base, 'preferred_datasources': visible, 'prepared_definitions': merged,
            'evidence': evidence, 'input_catalog': catalog}
