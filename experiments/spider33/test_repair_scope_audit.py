"""The scope audit must detect known literal patterns without calling a model."""

import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('scope_audit', Path(__file__).with_name('audit_repair_scope.py'))
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def item(sql):
    return {'path': 'models/eligible.sql', 'sql': sql, 'sha256': 'offline'}


class ScopeAuditTest(unittest.TestCase):
    def test_derived_filtered_source_replaced_by_ancestor_is_detected(self):
        index = {'eligible': [item("SELECT * FROM {{ ref('accounts') }} WHERE active")]}
        result = audit.replacements("SELECT * FROM {{ ref('eligible') }}",
                                    "SELECT * FROM {{ ref('accounts') }}", index)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['public_derivation_path'], ['eligible', 'accounts'])
        self.assertEqual(result[0]['removed_definition_operators'], ['Where'])

    def test_repaired_joins_with_same_source_are_not_source_drift(self):
        index = {'eligible': [item("SELECT * FROM {{ ref('accounts') }} WHERE active")]}
        self.assertEqual(audit.replacements("SELECT * FROM {{ ref('accounts') }} a LEFT JOIN x USING(id)",
            "SELECT * FROM {{ ref('accounts') }} a INNER JOIN x USING(id)", index), [])

    def test_exact_passthrough_is_not_flagged_as_a_population_transformation(self):
        index = {'eligible': [item("SELECT * FROM {{ ref('accounts') }}")]}
        self.assertEqual(audit.replacements("SELECT * FROM {{ ref('eligible') }}",
            "SELECT * FROM {{ ref('accounts') }}", index), [])

    def test_ambiguous_public_definition_is_not_chosen(self):
        index = {'eligible': [item("SELECT * FROM {{ ref('accounts') }} WHERE active")] * 2}
        self.assertEqual(audit.replacements("SELECT * FROM {{ ref('eligible') }}",
            "SELECT * FROM {{ ref('accounts') }}", index), [])

    def test_cycle_terminates_and_unrelated_source_is_not_an_ancestor(self):
        index = {'a': [item("SELECT * FROM {{ ref('b') }} WHERE active")],
                 'b': [item("SELECT * FROM {{ ref('a') }}")]}
        self.assertIsNone(audit.definition_path(index, 'a', 'outside'))


if __name__ == '__main__':
    unittest.main()
