"""Offline prototype: bounded lexical retrieval of public output descriptions.

This is not wired into the frozen evaluation. It never reads scoring metadata,
invokes a model, decides which outputs are mandatory, or generates SQL.
"""

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
import unicodedata

from diagnose_cohort import public_model_inventory


ROOT = Path(__file__).resolve().parents[2]
STOP = set('a an and are as at be by can describe do does for from how i in including '
           'is it of on or process that the their then this to used using was what '
           'when where which who with would you'.split())


def terms(text):
    text = unicodedata.normalize('NFKC', str(text))
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text)
    words = re.findall(r'[^\W_]+', text.lower(), re.UNICODE)
    return [word[:-1] if len(word) > 3 and word.endswith('s') and not word.endswith('ss') else word
            for word in words if word not in STOP]


def retrieve(question, documents, *, maximum_characters=6000, maximum_documents=6):
    if maximum_characters < 2 or maximum_documents < 0:
        raise ValueError('Character budget must fit [] and document budget must be nonnegative.')
    eligible = [row for row in documents if not row.get('declared_disabled')]
    query = set(terms(question))
    tokens = [Counter(terms(row['name'] + ' ' + row.get('description', ''))) for row in eligible]
    frequencies = Counter(token for document in tokens for token in document)
    average_length = sum(sum(document.values()) for document in tokens) / max(1, len(tokens))
    ranked = []
    for row, document in zip(eligible, tokens):
        overlap = sorted(query.intersection(document))
        if not overlap:
            continue
        score = 0
        for term in overlap:
            inverse = math.log(1 + (len(tokens) - frequencies[term] + .5) / (frequencies[term] + .5))
            count = document[term]
            score += inverse * count * 2.2 / (count + 1.2 * (
                .25 + .75 * sum(document.values()) / max(1, average_length)))
        ranked.append({'name': row['name'], 'path': row['path'],
            **({'source_sha256': row['source_sha256']} if row.get('source_sha256') else {}),
            'description': row.get('description', ''), 'matched_terms': overlap,
            'retrieval_score': round(score, 6),
            'has_implementation_in_starting_project': row['has_implementation_in_starting_project']})
    ranked.sort(key=lambda row: (-row['retrieval_score'], row['path'], row['name']))
    selected = []
    for row in ranked:
        if len(selected) >= maximum_documents:
            break
        if len(json.dumps(selected + [row], ensure_ascii=False)) <= maximum_characters:
            selected.append(row)
    return {'documents': selected, 'encoded_characters': len(json.dumps(selected, ensure_ascii=False)),
        'maximum_characters': maximum_characters, 'candidate_document_count': len(eligible),
        'matching_document_count': len(ranked),
        'scope': 'Relevant public descriptions, NOT a mandatory output contract or a correctness oracle.'}


def audit(cohort, benchmark):
    manifest = json.loads((cohort / 'experiment_manifest.json').read_text(encoding='utf-8'))
    questions = {row['instance_id']: row['instruction'] for row in map(json.loads,
        (benchmark / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines())}
    rows = []
    for task in manifest['task_ids']:
        inventory = public_model_inventory(benchmark / 'examples' / task)
        result = retrieve(questions[task], inventory['models'])
        rows.append({'task_id': task, 'question': questions[task],
            'unparsed_yaml_files': inventory['unparsed_yaml_files'], **result})
    return {'model_calls': 0, 'scoring_metadata_read': False,
        'policy': 'Fixed 6000-character/6-description budget; score uses public question and metadata only.',
        'not_connected_to_frozen_evaluation': True, 'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, default=ROOT / 'runs/spider33_20261022/frozen_cohort_r1')
    parser.add_argument('--benchmark', type=Path, default=ROOT / 'external/spider2-upstream/spider2-dbt')
    args = parser.parse_args()
    result = audit(args.cohort, args.benchmark)
    (args.cohort / 'public_contract_retrieval_audit.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({'model_calls': 0, 'public_tasks': len(result['rows']),
        'tasks_with_matching_descriptions': sum(bool(row['documents']) for row in result['rows']),
        'maximum_encoded_characters': max(row['encoded_characters'] for row in result['rows'])}))
