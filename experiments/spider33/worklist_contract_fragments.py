"""Opt-in compatible metadata repair, isolated from active frozen experiments."""

from unittest.mock import patch

from extraction.spider2_dbt import module_adapter
from public_contract_fragments import public_fragments, resolve_fragments
from worklist_calculation_context import CalculationContextWorklistGenerator


class CompatibleContractWorklistGenerator(CalculationContextWorklistGenerator):
    compatible_contract_fragments_enabled = False

    def _write(self, workspace, action):
        if not self.compatible_contract_fragments_enabled:
            return super()._write(workspace, action)

        def resolve(root, path):
            fragments, errors = public_fragments(root)
            result = resolve_fragments(fragments.get(path.stem, []))
            self.runtime_metadata.setdefault('compatible_contract_fragments', []).append({
                'model_path': path.relative_to(root).as_posix(),
                **{key: value for key, value in result.items() if key != 'contract'},
                'metadata_diagnostics': errors,
                'additional_model_allowance': 0})
            return result['contract']

        # Each isolated worker has one sequential project session. Restore the
        # original resolver after this action, including when Entry raises.
        with patch.object(module_adapter, 'model_contract', side_effect=resolve):
            return super()._write(workspace, action)
