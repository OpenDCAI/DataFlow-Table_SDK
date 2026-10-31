"""Opt-in physical patch reconciliation before public worklist/ancestor planning."""

from pathlib import Path
import time
from uuid import uuid4

from consolidate_public_metadata import UnsafeMetadata, apply, plan
from worklist_contract_fragments import CompatibleContractWorklistGenerator


class ConsolidatedMetadataWorklistGenerator(CompatibleContractWorklistGenerator):
    consolidate_public_metadata_enabled = False

    def run(self, task, *, workspace):
        if not self.consolidate_public_metadata_enabled:
            return super().run(task, workspace=workspace)
        if self.artifact_dir is None:
            raise ValueError('Physical metadata consolidation requires an external audit directory')
        started = time.monotonic()
        try:
            prepared = plan(workspace)
        except UnsafeMetadata as error:
            self.runtime_metadata['public_metadata_consolidation'] = {
                'status': 'unsupported', 'reason': str(error), 'model_calls': 0,
                'seconds': time.monotonic() - started}
            return super().run(task, workspace=workspace)
        if prepared['files']:
            output = Path(self.artifact_dir) / 'metadata-normalization' / uuid4().hex
            receipt = apply(workspace, prepared, output)
            receipt['audit_directory'] = str(output)
        else:
            receipt = {key: value for key, value in prepared.items() if key != 'files'}
            receipt['status'] = 'unchanged'
        self.runtime_metadata['public_metadata_consolidation'] = {
            **receipt, 'seconds': time.monotonic() - started,
            'additional_model_allowance': 0, 'before_worklist_and_upstream_execution': True}
        return super().run(task, workspace=workspace)
