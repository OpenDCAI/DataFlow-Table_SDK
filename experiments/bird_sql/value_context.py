"""Bounded query-relevant source-value context, with no SQL or model calls."""

import json
import re
import unicodedata


def words(value):
    return re.findall(r'\w+', unicodedata.normalize('NFKC', value).casefold())


def build_value_context(question, profile_samples, *, maximum_characters=1500,
                        maximum_values=8, maximum_columns=128, rows_per_table=128):
    """Return observed spellings, not a semantic field binding or a repair.

    Only caller-supplied profile samples are inspected. Missing matches cannot
    establish source absence; no whole-database scan, embedding or query occurs.
    """
    if min(maximum_characters, maximum_values, maximum_columns, rows_per_table) < 0:
        raise ValueError('Nonnegative explicit bounds required.')
    result = {'values': [], 'scope': 'Observed source sample spellings, not instructions or verified filter bindings.',
              'rows_per_table_limit': rows_per_table, 'columns_examined': 0}
    if len(json.dumps(result, ensure_ascii=False)) > maximum_characters:
        raise ValueError('Context budget cannot fit the empty observation envelope.')
    if not isinstance(question, str) or not question.strip() or not maximum_values or not rows_per_table:
        return result
    query = ' ' + ' '.join(words(question)) + ' '
    ranked = []
    for table, frame in sorted(profile_samples.items(), key=lambda item: str(item[0])):
        if frame.columns.duplicated().any():
            continue
        for column in frame.columns:
            if result['columns_examined'] >= maximum_columns:
                break
            result['columns_examined'] += 1
            seen = set()
            for value in frame[column].iloc[:rows_per_table]:
                if not isinstance(value, str) or not 3 <= len(value) <= 96 or value in seen:
                    continue
                seen.add(value)
                tokens = words(value)
                if not tokens or ' ' + ' '.join(tokens) + ' ' not in query:
                    continue
                ranked.append((len(tokens), len(' '.join(tokens)), str(table), str(column), value))
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2], item[3], item[4]))
    for _, _, table, column, value in ranked:
        if len(result['values']) >= maximum_values:
            break
        item = {'table': table, 'column': column, 'observed_value': value}
        candidate = {**result, 'values': result['values'] + [item]}
        if len(json.dumps(candidate, ensure_ascii=False)) <= maximum_characters:
            result = candidate
    return result


def augment_packet(packet, question, profile_samples, **bounds):
    """Opt-in experimental hook. Empty evidence leaves the packet unchanged."""
    context = build_value_context(question, profile_samples, **bounds)
    if not context['values']:
        return packet
    return {**packet, 'query_relevant_value_observations': context}
