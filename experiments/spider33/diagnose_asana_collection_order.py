"""Posthoc collection-order diagnostic; no answer rewriting or score changes."""

from collections import Counter
import hashlib
import json
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[2]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    run = ROOT / 'runs/spider33_20261025/asana_transport600_one_r1'
    output = run / 'collection_order_diagnostic.json'
    if output.exists():
        raise ValueError('Do not overwrite this posthoc audit.')
    public = ROOT / 'external/spider2-upstream/spider2-dbt'
    trial = run / 'trials/contract_first'
    initial = public / 'examples/asana001/asana.duckdb'
    candidate = trial / 'submission/asana001/asana.duckdb'
    locked = json.loads((trial / 'trial_config.json').read_text(encoding='utf-8'))['public_input_hashes']
    if locked[initial.name] != digest(initial):
        raise ValueError('Original public input changed.')
    metadata = next(json.loads(line) for line in (public / 'evaluation_suite/gold/spider2_eval.jsonl').read_text(
        encoding='utf-8').splitlines() if json.loads(line)['instance_id'] == 'asana001')
    evaluation = metadata['evaluation']
    if isinstance(evaluation, list):
        if len(evaluation) != 1:
            raise ValueError('Do not select a favorable reference alternative.')
        evaluation = evaluation[0]
    reference = public / 'evaluation_suite/gold/asana001' / evaluation['parameters']['gold']
    hashes = {path: digest(path) for path in (initial, candidate, reference)}
    with duckdb.connect(str(initial), read_only=True, config={'threads': 1}) as source, \
         duckdb.connect(str(candidate), read_only=True, config={'threads': 1}) as actual, \
         duckdb.connect(str(reference), read_only=True, config={'threads': 1}) as expected:
        names = {row[0] for row in source.execute('select name from project_data').fetchall() if row[0] is not None}
        left = dict(actual.execute('select team_id,active_projects from asana__team').fetchall())
        right = dict(expected.execute('select team_id,active_projects from asana__team').fetchall())
    def tokens(value):
        return [] if value is None else [item.strip() for item in value.split(',')]
    pairs = [(left.get(key), value) for key, value in right.items()]
    bag_matches = [Counter(tokens(a)) == Counter(tokens(b)) for a, b in pairs]
    report = {'kind': 'posthoc_collection_serialization_not_official_accuracy',
        'rows': len(pairs), 'same_team_identity_set': set(left) == set(right),
        'raw_equal_rows': sum(a == b for a, b in pairs),
        'comma_token_bags_equal_rows': sum(bag_matches),
        'different_order_same_tokens_rows': sum(a != b and match for (a, b), match in zip(pairs, bag_matches)),
        'source_labels_contain_comma': any(',' in name for name in names),
        'source_labels_contain_surrounding_whitespace': any(name != name.strip() for name in names),
        'tokens_outside_public_project_names': len({token for pair in pairs for value in pair for token in tokens(value)} - names),
        'original_inputs_unchanged': all(digest(path) == value for path, value in hashes.items()),
        'reference_values_exported': False, 'model_inputs_modified': False,
        'official_score_changed': False, 'model_requests': 0, 'api_cost_usd': 0}
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report))


if __name__ == '__main__':
    main()
