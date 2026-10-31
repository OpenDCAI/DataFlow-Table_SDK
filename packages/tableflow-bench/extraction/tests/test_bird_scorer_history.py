from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from audit_scorer_history import normalization_changes, same_feedback, select_history


def legacy_normalizers():
    return {'remove_comments': lambda xs: xs, 'remove_round': lambda xs: xs,
            'remove_distinct': lambda xs: [' '.join(t for t in q.split(' ') if t.lower() != 'distinct') for q in xs]}


def test_identical_tokens_are_not_a_new_sql_semantic_change():
    assert not normalization_changes('SELECT DISTINCT x FROM t', legacy_normalizers())
    assert normalization_changes('SELECT DISTINCT ON (x) x FROM t', legacy_normalizers())
    assert normalization_changes('SELECT x FROM t WHERE x IS DISTINCT FROM y', legacy_normalizers())
    assert normalization_changes('SELECT\nDISTINCT x FROM t', legacy_normalizers())


def test_feedback_gate_checks_messages_and_phase_transitions_not_just_scores():
    result = {'passed': False, 'reward': 0.0, 'message': 'not correct'}
    assert same_feedback(result, dict(result))
    assert not same_feedback(result, {**result, 'message': 'execution failed'})
    assert not same_feedback(result, {**result, 'has_follow_up': True})


def test_history_selects_all_management_and_affected_queries_but_never_replaces_valid():
    def entry(task, sql, attempt=1):
        return {'arm': 'current', 'task_id': task, 'attempt': attempt, 'record': {
            'task_id': task, 'error_class': None, 'phase1_passed': False, 'phase2_passed': False,
            'total_reward': 0, 'actions': [{'phase': 1, 'action': 'submit_sql',
            'arguments': {'sql': sql}, 'response': {'passed': False}}]}}
    rows = {'a': {'category': 'Query', 'sol_sql': 'SELECT 1'},
            'b': {'category': 'Management', 'sol_sql': 'CREATE TABLE x(id int)'},
            'c': {'category': 'Query', 'sol_sql': 'SELECT 1'}}
    entries = [entry('a', 'SELECT 1'), entry('b', 'CREATE TABLE x(id int)'),
               entry('c', 'SELECT DISTINCT ON (x) x FROM t'), entry('a', 'SELECT DISTINCT ON (x) x FROM t', attempt=2)]
    checks, unaffected = select_history(entries, list(rows), rows, legacy_normalizers())
    assert [r['task_id'] for r in checks] == ['b', 'c']
    assert [r['task_id'] for r in unaffected] == ['a']
