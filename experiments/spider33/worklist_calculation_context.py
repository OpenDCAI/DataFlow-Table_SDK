"""Opt-in bounded supplied-calculation retrieval; no task names or answer rewriting."""

import hashlib
import json
from pathlib import Path

from worklist_materialized_dependencies import MaterializedDependenciesWorklistGenerator


def snapshot_supplied_calculations(workspace):
    root = Path(workspace).resolve()
    ignored = {'target', 'logs', '.git', 'dbt_packages', '__pycache__', '_tableflow_source_bindings', '.tableflow-provided'}
    files = [file for file in root.rglob('*.sql') if 'models' in file.relative_to(root).parts
             and not ignored.intersection(file.relative_to(root).parts)]
    if len(files) > 128 or any(file.is_symlink() or not file.resolve().is_relative_to(root)
            or file.stat().st_size > 100000 for file in files):
        return [], 'bounded_public_snapshot_unavailable'
    if sum(file.stat().st_size for file in files) > 2 * 1024 ** 2:
        return [], 'public_snapshot_size_budget'
    return [{'name': file.stem, 'path': file.relative_to(root).as_posix(),
             'sql': file.read_text(encoding='utf-8'), 'source_sha256': hashlib.sha256(file.read_bytes()).hexdigest()}
            for file in sorted(files)], ''


class CalculationContextWorklistGenerator(MaterializedDependenciesWorklistGenerator):
    calculation_context_enabled = False
    ordering_context_enabled = False

    def run(self, task, *, workspace):
        self._supplied_calculations, reason = snapshot_supplied_calculations(workspace)
        self.runtime_metadata['calculation_context'] = {'enabled': self.calculation_context_enabled,
            'source_count': len(self._supplied_calculations), 'snapshot_reason': reason,
            'maximum_document_characters': 6000, 'maximum_documents_per_model': 1, 'retrievals': [],
            'additional_model_allowance': 0}
        self.runtime_metadata['calculation_context']['ordering_context_enabled'] = self.ordering_context_enabled
        return super().run(task, workspace=workspace)

    def _augment_model_context(self, workspace, path, columns, source_documentation):
        if not self.calculation_context_enabled:
            return source_documentation
        from tableflow.extraction.core.context_retrieval import rank_calculation_definitions, rank_ordering_examples
        context = json.loads(source_documentation)
        packet = None
        if self.ordering_context_enabled:
            contract = context.get('public_model_contract') or {}
            candidate = rank_ordering_examples(contract.get('description') or '', columns,
                self._supplied_calculations, (context.get('source_bindings') or {}).keys(),
                excluded_names=[path.stem])
            if candidate['documents']:
                packet = candidate
        if packet is None:
            packet = rank_calculation_definitions(self._objective, columns, self._supplied_calculations,
                                                   excluded_names=[path.stem])
        self.runtime_metadata['calculation_context']['retrievals'].append({
            'model_path': path.relative_to(workspace).as_posix(), **{key: value for key, value in packet.items() if key != 'documents'},
            'selected_sources': [{key: row[key] for key in ('name', 'path', 'source_sha256', 'matched_output_columns',
                                                         'selection_reason', 'observed_ranking_convention') if key in row}
                                 for row in packet['documents']]})
        if not packet['documents']:
            return source_documentation
        if 'related_calculation_definitions' in context:
            raise ValueError('Do not overwrite caller-provided calculation context.')
        context['related_calculation_definitions'] = packet
        return json.dumps(context, ensure_ascii=False)
