"""Experimental worklist variant preserving explicitly declared public dependencies."""

from pathlib import Path

from declared_dependency_hints import declared_dependency_hints
from worklist_first_generator import WorklistFirstGenerator


class DeclaredDependenciesWorklistGenerator(WorklistFirstGenerator):
    def run(self, task, *, workspace):
        self._declared_dependency_workspace = Path(workspace)
        self.runtime_metadata['declared_dependency_hints'] = []
        return super().run(task, workspace=workspace)

    def _request_action(self, messages, allowed_actions, **kwargs):
        before = self.runtime_metadata['public_worklist']['static_actions']
        decision, usage = super()._request_action(messages, allowed_actions, **kwargs)
        receipt = self.runtime_metadata['public_worklist']
        if decision.get('action') != 'write_file' or receipt['static_actions'] == before:
            return decision, usage
        arguments = decision.get('arguments') or {}
        target = str(arguments.get('path') or '').replace('\\', '/')
        models = [row for row in receipt['models'] if row['suggested_path'] == target]
        if len(models) != 1 or 'dependency_refs' in arguments:
            return decision, usage
        model = models[0]
        try:
            hints = declared_dependency_hints(self._declared_dependency_workspace,
                                              model['schema_path'], model['name'])
        except (ValueError, OSError) as error:
            self.runtime_metadata['declared_dependency_hints'].append({
                'model': model['name'], 'used_for_live_generation': False,
                'reason': type(error).__name__, 'model_calls': 0})
            return decision, usage
        references = hints['dependency_refs']
        self.runtime_metadata['declared_dependency_hints'].append({**hints,
            'used_for_live_generation': bool(references),
            'scope': 'Public evidence hints, not a mandatory source filter or SQL answer.'})
        if not references:
            return decision, usage
        return {**decision, 'arguments': {**arguments, 'dependency_refs': references}}, usage
