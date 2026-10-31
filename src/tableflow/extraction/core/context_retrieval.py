"""Deterministic, bounded retrieval of task-relevant public descriptions.

Retrieval supplies evidence, not a declaration of mandatory outputs. Callers keep
the original documents accessible and decide how to use the selected context.
"""

from collections import Counter, deque
import json
import math
import re
import unicodedata


_STOP = set('a an and are as at be by can describe do does for from how i in including '
            'is it of on or process that the their then this to used using was what '
            'when where which who with would you'.split())


def _terms(text):
    text = unicodedata.normalize('NFKC', str(text))
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text)
    words = re.findall(r'[^\W_]+', text.lower(), re.UNICODE)
    return [word[:-1] if len(word) > 3 and word.endswith('s') and not word.endswith('ss') else word
            for word in words if word not in _STOP]


def _rank(question, rows, texts):
    query = set(_terms(question))
    tokens = [Counter(_terms(text)) for text in texts]
    frequencies = Counter(token for document in tokens for token in document)
    average_length = sum(sum(document.values()) for document in tokens) / max(1, len(tokens))
    ranked = []
    for row, document in zip(rows, tokens):
        overlap = sorted(query.intersection(document))
        if not overlap:
            continue
        score = 0
        for term in overlap:
            inverse = math.log(1 + (len(tokens) - frequencies[term] + .5) / (frequencies[term] + .5))
            count = document[term]
            score += inverse * count * 2.2 / (count + 1.2 * (
                .25 + .75 * sum(document.values()) / max(1, average_length)))
        ranked.append((row, overlap, round(score, 6)))
    return sorted(ranked, key=lambda item: (-item[2], item[0].get('path', ''), item[0]['name']))


def rank_context_documents(question, documents, *, maximum_characters=6000, maximum_documents=6):
    """Rank name/description records without model calls, source rows, or labels.

    The budget covers the serialized selected list, including provenance. Empty
    evidence is preferable to guessing a contract when there is no lexical match.
    """
    if maximum_characters < 2 or maximum_documents < 0:
        raise ValueError('Character budget must fit [] and document budget must be nonnegative.')
    eligible = [row for row in documents if not row.get('declared_disabled')]
    ranked = []
    for row, overlap, score in _rank(question, eligible,
            [row['name'] + ' ' + row.get('description', '') for row in eligible]):
        selected = {key: row[key] for key in ('name', 'path', 'description', 'source_sha256',
            'has_implementation_in_starting_project') if key in row}
        if 'declared_columns' in row:
            columns = row['declared_columns']
            if (not isinstance(columns, (list, tuple))
                    or any(not isinstance(column, str) for column in columns)):
                raise ValueError('Declared columns must be explicit public string names.')
            columns = list(dict.fromkeys(columns))
            selected.update(declared_columns=columns, declared_column_count=len(columns),
                            declared_columns_omitted=False)
        ranked.append({**selected, 'matched_terms': overlap, 'retrieval_score': round(score, 6)})
    ranked.sort(key=lambda row: (-row['retrieval_score'], row.get('path', ''), row['name']))
    selected = []
    for row in ranked:
        if len(selected) >= maximum_documents:
            break
        if len(json.dumps(selected + [row], ensure_ascii=False)) > maximum_characters and 'declared_columns' in row:
            # Keep a relevant model's identity when its complete interface does
            # not fit; never present a truncated list as a complete contract.
            row = {**row, 'declared_columns': [], 'declared_columns_omitted': bool(row['declared_column_count'])}
        if len(json.dumps(selected + [row], ensure_ascii=False)) <= maximum_characters:
            selected.append(row)
    return {'documents': selected, 'encoded_characters': len(json.dumps(selected, ensure_ascii=False)),
        'maximum_characters': maximum_characters, 'candidate_document_count': len(eligible),
        'matching_document_count': len(ranked),
        'scope': 'Relevant public descriptions, NOT a mandatory output contract or a correctness oracle.'}


def rank_input_definitions(question, definitions, *, seed_names=(), maximum_characters=4500,
                           maximum_documents=6, maximum_definition_characters=2400):
    """Retrieve declared upstream logic, without executing SQL or choosing inputs.

    Definitions are caller-owned records (name, SQL, description, dependencies).
    Exact, unambiguous seed names and their explicit dependencies precede lexical
    candidates. A dependency edge is never guessed from a similar table name.
    """
    if maximum_characters < 2 or maximum_documents < 0 or maximum_definition_characters < 2:
        raise ValueError('Invalid serialized or definition context budget.')
    eligible = [row for row in definitions if not row.get('declared_disabled')]
    index = {}
    for row in eligible:
        if not isinstance(row.get('name'), str) or not isinstance(row.get('sql'), str):
            raise ValueError('Definitions require a string name and SQL.')
        if not isinstance(row.get('dependencies', []), (list, tuple)) or any(
                not isinstance(name, str) for name in row.get('dependencies', [])):
            raise ValueError('Dependencies must be explicit string names.')
        index.setdefault(row['name'], []).append(row)
    lexical = _rank(question, eligible, [row['name'] + ' ' + str(row.get('description', ''))
        + ' ' + ' '.join(row.get('dependencies', [])) for row in eligible])
    remaining_candidates = deque((row, terms, score, 'lexical_match') for row, terms, score in lexical)
    seeds = [(index[name][0], [], None, 'explicit_seed') for name in dict.fromkeys(seed_names)
             if len(index.get(name, [])) == 1]
    pending = deque(seeds)
    selected, visited = [], set()
    omitted = 0
    while (pending or remaining_candidates) and len(selected) < maximum_documents:
        row, terms, score, reason = (pending if pending else remaining_candidates).popleft()
        identity = (row['name'], row.get('path', ''))
        if identity in visited:
            continue
        visited.add(identity)
        sql = row['sql']
        truncated = len(sql) > maximum_definition_characters
        if truncated:
            marker = '\n/* ... preview truncated; read original ... */\n'
            if len(marker) >= maximum_definition_characters:
                sql = sql[:maximum_definition_characters]
            else:
                available = maximum_definition_characters - len(marker)
                front, back = (available + 1) // 2, available // 2
                sql = sql[:front] + marker + (sql[-back:] if back else '')
        item = {key: row[key] for key in ('name', 'path', 'source_sha256', 'description_provenance') if key in row}
        item.update(description=str(row.get('description', ''))[:800], sql=sql,
                    dependencies=list(row.get('dependencies', [])), sql_truncated=truncated,
                    ambiguous_name=len(index[row['name']]) != 1,
                    selection_reason=reason, matched_terms=terms, retrieval_score=score)
        if len(json.dumps(selected + [item], ensure_ascii=False)) > maximum_characters:
            # Preserve identity/edges when the SQL itself will not fit; the
            # original file stays available. Never present a partial query as full.
            item.update(sql='', sql_truncated=bool(row['sql']), definition_omitted_for_budget=True)
        if len(json.dumps(selected + [item], ensure_ascii=False)) > maximum_characters:
            omitted += 1
            continue
        selected.append(item)
        if len(index[row['name']]) == 1:
            dependencies = []
            for name in sorted(set(row.get('dependencies', []))):
                if len(index.get(name, [])) == 1:
                    dependencies.append((index[name][0], [], None, 'declared_dependency_of:' + row['name']))
            pending.extend(dependencies)
    return {'documents': selected, 'encoded_characters': len(json.dumps(selected, ensure_ascii=False)),
        'maximum_characters': maximum_characters, 'candidate_document_count': len(eligible),
        'matching_document_count': len(lexical), 'omitted_for_budget': omitted,
        'scope': 'Public upstream definitions explain populations, filters and joins; they are references, '
                 'NOT authoritative input choices, required outputs, executable previews or guaranteed-correct answers.'}


def rank_relationship_definitions(required_columns, definitions, *, excluded_names=(),
                                   maximum_characters=3500, maximum_documents=2):
    """Retrieve caller definitions that jointly expose requested role-key fields.

    Output column observations are supplied by the caller's static parser, not
    inferred from cell overlap. Co-occurrence is a retrieval signal only, never
    a foreign-key assertion or permission to discard unmatched records.
    """
    if maximum_characters < 2 or maximum_documents < 0:
        raise ValueError('Invalid relationship-context budget.')
    if any(not isinstance(value, str) for value in required_columns):
        raise ValueError('Required column names must be strings.')
    targets = {name.casefold() for name in required_columns
               if name.casefold().endswith(('_id', '_key', '_identifier'))}
    excluded = {name.casefold() for name in excluded_names}
    names = Counter(row['name'].casefold() for row in definitions)
    ranked = []
    for row in definitions:
        name = row['name']
        if row.get('declared_disabled') or name.casefold() in excluded or names[name.casefold()] != 1:
            continue
        columns = row.get('output_columns')
        if (not isinstance(columns, (list, tuple)) or not columns
                or any(not isinstance(column, str) for column in columns)):
            continue
        matched = sorted(targets.intersection(column.casefold() for column in columns))
        if len(matched) < 2:
            continue
        ranked.append((row, matched))
    ranked.sort(key=lambda pair: (-len(pair[1]), pair[0].get('path', ''), pair[0]['name']))
    selected = []
    for row, matched in ranked:
        if len(selected) >= maximum_documents:
            break
        item = {key: row[key] for key in ('name', 'path', 'source_sha256', 'sql', 'output_columns') if key in row}
        item.update(matched_requested_keys=matched, selection_reason='declared_role_key_cooccurrence',
                    sql_truncated=False)
        if len(json.dumps(selected + [item], ensure_ascii=False)) > maximum_characters:
            # Do not silently cut relational logic and present it as complete.
            continue
        selected.append(item)
    return {'documents': selected, 'encoded_characters': len(json.dumps(selected, ensure_ascii=False)),
        'matching_document_count': len(ranked), 'maximum_characters': maximum_characters,
        'scope': 'Caller-owned definitions that co-project requested role keys. Not a verified foreign key, '
                 'unique bridge, replacement SQL, execution plan or business-correctness certificate. '
                 'Check actual relationship cardinality and unmatched rows before using a definition.'}


def rank_calculation_definitions(question, required_columns, definitions, *, excluded_names=(),
                                 maximum_characters=6000, maximum_documents=1):
    """Retrieve supplied calculations with substantial explicit output overlap.

    Output resemblance is evidence to inspect, not proof of interchangeable
    entities, populations, filters, joins, or aggregate semantics. No SQL runs.
    """
    import sqlglot
    from sqlglot import exp
    from .output_contract import declared_projection_columns

    if maximum_characters < 2 or maximum_documents < 0:
        raise ValueError('Invalid calculation-context budget.')
    if any(not isinstance(column, str) for column in required_columns):
        raise ValueError('Required output names must be strings.')
    if any(not isinstance(row.get('name'), str) or not isinstance(row.get('sql'), str) for row in definitions):
        raise ValueError('Calculation definitions require names and SQL strings.')
    targets = {column.casefold() for column in required_columns}
    excluded = {name.casefold() for name in excluded_names}
    identities = Counter(row['name'].casefold() for row in definitions)
    lexical = {id(row): score for row, _, score in _rank(question, definitions,
        [row['name'] + ' ' + str(row.get('description', '')) for row in definitions])}
    ranked = []
    for row in definitions:
        if row.get('declared_disabled') or row['name'].casefold() in excluded or identities[row['name'].casefold()] != 1:
            continue
        columns = declared_projection_columns(row['sql'])
        shared = sorted(targets.intersection(column.casefold() for column in columns))
        if len(shared) < 3 or len(shared) * 2 < len(targets):
            continue
        # Projection parsing has already rejected unknown templates. Replacing
        # accepted relation placeholders is only for static expression inspection.
        literal = re.sub(r'\{\{.*?\}\}', '"__supplied_relation__"', row['sql'], flags=re.S)
        try:
            tree = sqlglot.parse_one(literal, read='duckdb')
        except sqlglot.errors.SqlglotError:
            continue
        if not any(isinstance(node, (exp.AggFunc, exp.Window)) for node in tree.walk()):
            continue
        ranked.append((row, columns, shared, lexical.get(id(row), 0)))
    ranked.sort(key=lambda item: (-len(item[2]), -item[3], item[0].get('path', ''), item[0]['name']))
    selected, omitted = [], 0
    for row, columns, shared, score in ranked:
        if len(selected) >= maximum_documents:
            break
        item = {key: row[key] for key in ('name', 'path', 'source_sha256', 'sql') if key in row}
        item.update(output_columns=columns, matched_output_columns=shared, lexical_score=score,
                    selection_reason='supplied_calculation_output_overlap', sql_truncated=False)
        if len(json.dumps(selected + [item], ensure_ascii=False)) > maximum_characters:
            omitted += 1
            continue
        selected.append(item)
    return {'documents': selected, 'encoded_characters': len(json.dumps(selected, ensure_ascii=False)),
        'maximum_characters': maximum_characters, 'matching_document_count': len(ranked),
        'omitted_for_budget': omitted,
        'scope': 'Related caller-provided calculations, not a target answer or a verified metric definition. '
                 'Compare field meaning and coverage with the current request. Do not copy another entity, '
                 'population, grouping, filtering or ranking policy merely because output aliases overlap.'}


def rank_ordering_examples(question, required_columns, definitions, input_names, *, excluded_names=(),
                           maximum_characters=1800, maximum_documents=1):
    """Retrieve same-input public ranking examples without selecting metric logic.

    A small ranking output may share just its rank and entity columns with an
    example. Require a physical dependency match and an exposed ranking window,
    not the broad metric-overlap rule used for aggregate definitions. Conflicting
    supplied tie conventions cause abstention rather than arbitrary selection.
    """
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope
    from .output_contract import declared_projection_columns

    if maximum_characters < 2 or maximum_documents < 0:
        raise ValueError('Invalid ordering-example budget.')
    result = {'documents': [], 'encoded_characters': 2, 'maximum_characters': maximum_characters,
        'matching_document_count': 0, 'omitted_for_budget': 0, 'ambiguous_conventions': False,
        'scope': 'Same-input caller-provided ordering examples, not target answers. Compare the current '
                 'metric and requested ties; do not copy another measure, population, filter or cutoff.'}
    if not re.search(r'\brank(?:s|ing|ed)?\b', str(question), re.I):
        return result
    targets = {str(name).casefold() for name in required_columns}
    inputs = {str(name).casefold() for name in input_names}
    if not inputs or len(targets) < 2:
        return result
    excluded = {str(name).casefold() for name in excluded_names}
    identities = Counter(str(row.get('name', '')).casefold() for row in definitions)
    lexical = {id(row): score for row, _, score in _rank(question, definitions,
        [str(row.get('name', '')) + ' ' + str(row.get('description', '')) for row in definitions])}
    ranked = []
    for row in definitions:
        name, sql = row.get('name'), row.get('sql')
        if (not isinstance(name, str) or not isinstance(sql, str) or row.get('declared_disabled')
                or name.casefold() in excluded or identities[name.casefold()] != 1):
            continue
        columns = declared_projection_columns(sql)
        shared = targets.intersection(column.casefold() for column in columns)
        if len(shared) < 2:
            continue
        literal = re.sub(r"\{\{\s*ref\(\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1\s*\)\s*\}\}",
                         lambda match: '"' + match.group(2) + '"', sql)
        if '{{' in literal or '{%' in literal:
            continue
        try:
            tree = sqlglot.parse_one(literal, read='duckdb')
            dependencies = {source.name.casefold() for scope in traverse_scope(tree)
                            for source in scope.sources.values() if isinstance(source, exp.Table)}
        except sqlglot.errors.SqlglotError:
            continue
        if dependencies != inputs:
            continue
        windows = list(tree.find_all(exp.Window))
        if len(windows) != 1:
            continue
        window = windows[0]
        if (not isinstance(window.this, (exp.Rank, exp.DenseRank, exp.RowNumber))
                or not window.args.get('order') or window.args.get('partition_by')
                or not isinstance(window.parent, exp.Alias)):
            continue
        rank_alias = window.parent.alias.casefold()
        if rank_alias not in shared or len(shared - {rank_alias}) < 1:
            continue
        ranked.append((row, columns, sorted(shared), type(window.this).__name__,
                       lexical.get(id(row), 0), sorted(dependencies)))
    result['matching_document_count'] = len(ranked)
    if len({row[3] for row in ranked}) > 1:
        result['ambiguous_conventions'] = True
        return result
    ranked.sort(key=lambda item: (-item[4], len(item[0]['sql']), item[0].get('path', ''), item[0]['name']))
    for row, columns, shared, convention, score, dependencies in ranked:
        if len(result['documents']) >= maximum_documents:
            break
        item = {key: row[key] for key in ('name', 'path', 'source_sha256', 'sql') if key in row}
        item.update(output_columns=columns, matched_output_columns=shared,
                    observed_ranking_convention=convention, input_names=dependencies,
                    selection_reason='same_input_ordering_example', lexical_score=score, sql_truncated=False)
        candidate = result['documents'] + [item]
        size = len(json.dumps(candidate, ensure_ascii=False))
        if size > maximum_characters:
            result['omitted_for_budget'] += 1
            continue
        result['documents'], result['encoded_characters'] = candidate, size
    return result
