"""Opt-in prototype: public declared output constraints use the normal Entry API."""

import json
from pathlib import Path

from extraction.spider2_dbt.module_context import load_public_yaml
from public_model_worklist import worklist
from public_output_test_contract import derive_output_contract
from worklist_first_generator import WorklistFirstGenerator


class PublicOutputContractWorklistGenerator(WorklistFirstGenerator):
    """No task-specific SQL, new model budget, automatic cleanup or default change.

    This prototype is not installed in the paid cohort. Native-SQL/Python value
    semantics (notably NaN/collation) need separate validation before adoption.
    """

    def run(self, task, *, workspace):
        caller_contracts = self.module_output_contracts
        self.module_output_contracts = dict(caller_contracts)
        try:
            return self._run_with_public_contracts(task, workspace=workspace)
        finally:
            self.module_output_contracts = caller_contracts

    def _run_with_public_contracts(self, task, *, workspace):
        planned = worklist(workspace)
        receipts = []
        for model in planned.get('models', []):
            path = model['suggested_path']
            if path in self.module_output_contracts:
                receipts.append({'model': model['name'], 'state': 'explicit_caller_contract_preserved'})
                continue
            payload = load_public_yaml(Path(workspace) / model['schema_path'])
            declarations = [row for row in payload.get('models', []) if row.get('name') == model['name']]
            if len(declarations) != 1:
                continue
            proposed = derive_output_contract(declarations[0])
            contract = proposed['output_contract']
            if not contract['not_null'] and not contract['unique']:
                receipts.append({'model': model['name'], 'state': 'no_supported_strong_constraints',
                                 'unsupported_tests': proposed['unsupported']})
                continue
            # Snapshot public declarations before any agent edits. Requirements
            # do not come from candidate values or official scoring feedback.
            self.module_output_contracts[path] = contract
            receipts.append({'model': model['name'], 'state': 'proposed_public_contract_installed',
                'public_schema_path': model['schema_path'], 'public_schema_sha256': model['schema_sha256'],
                'output_contract': json.loads(json.dumps(contract)), 'evidence': proposed['evidence'],
                'semantics_caveats': proposed['semantics_caveats']})
        self.runtime_metadata['public_output_contract_prototype'] = {
            'enabled_only_by_explicit_experimental_class': True,
            'new_model_allowance': False, 'not_business_correctness_certification': True,
            'constraints': receipts}
        return super().run(task, workspace=workspace)
