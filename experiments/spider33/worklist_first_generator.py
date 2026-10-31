"""Experimental public-worklist bootstrap, then normal shared-budget verification.

No task identifiers, reference outputs, extra model allowance or default routing
changes. Missing-model order is a heuristic; failures hand control back rather
than being hidden or retried by the bootstrap.
"""

import json

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from public_model_worklist import worklist


class WorklistFirstGenerator(ModuleDbtGenerator):
    def run(self, task, *, workspace):
        if self.module_generation_mode != 'contract_first':
            raise ValueError('Worklist-first requires the explicit contract-first experimental route.')
        planned = worklist(workspace)
        self._bootstrap = []
        self._bootstrap_position = 0
        self._last_bootstrap = None
        self._handoff_added = False
        self.runtime_metadata['public_worklist'] = {**planned, 'static_actions': 0, 'handoff': None}
        if planned['status'] == 'candidate_worklist' and self.profile == 'enhanced':
            for model in planned['models']:
                self._bootstrap.append({'action': 'write_file', 'arguments': {
                    'path': model['suggested_path'],
                    'model_intent': (model['description'].strip() or
                                     'Materialize the public ' + model['name'] + ' model interface.')}})
            self._bootstrap.append({'action': 'run_dbt', 'arguments': {'command': 'run', 'options': [
                '--select', *[model['name'] + '+' for model in planned['models']]]}})
        budget = self.request_budget_state
        if self._bootstrap and (not isinstance(budget, dict) or budget.get('limit') != 20):
            self._bootstrap = []
            self.runtime_metadata['public_worklist']['handoff'] = 'shared20_guard_unavailable'
        self.runtime_metadata['public_worklist']['execution_enabled'] = bool(self._bootstrap)
        original_turns = self.max_turns
        # Deterministic tool actions are not model calls. Do not silently tax
        # the remaining HTTP allowance with the runner's separate loop guard.
        self.max_turns += len(self._bootstrap)
        self.runtime_metadata['public_worklist']['non_model_loop_allowance'] = len(self._bootstrap)
        try:
            return super().run(task, workspace=workspace)
        finally:
            self.max_turns = original_turns

    def _request_action(self, messages, allowed_actions, **kwargs):
        receipt = self.runtime_metadata['public_worklist']
        failed = False
        if self._last_bootstrap:
            feedback = next((message['content'] for message in reversed(messages)
                             if message.get('content', '').startswith('Tool result:\n')), None)
            try:
                event = json.loads(feedback.split('\n', 1)[1]) if feedback else {}
            except (ValueError, IndexError):
                event = {}
            response = event.get('response') or {}
            # A missing receipt is not permission to assume the write/build ran.
            failed = (event.get('action') != self._last_bootstrap['action']
                      or response.get('success') is not True
                      or (event.get('action') == 'run_dbt' and response.get('validation_success') is not True))
            if failed:
                self._bootstrap_position = len(self._bootstrap)
                receipt['handoff'] = 'bootstrap_tool_failed_or_unverified'
            self._last_bootstrap = None
        if self._bootstrap_position < len(self._bootstrap):
            action = self._bootstrap[self._bootstrap_position]
            if action['action'] in allowed_actions:
                self._bootstrap_position += 1
                receipt['static_actions'] += 1
                self._last_bootstrap = action
                return action, {'input_tokens': 0, 'output_tokens': 0, 'cached_input_tokens': 0}
            self._bootstrap_position = len(self._bootstrap)
            receipt['handoff'] = 'unsupported_action_surface'
        if self._bootstrap and not self._handoff_added:
            receipt['handoff'] = receipt['handoff'] or 'verify_materialized_models'
            messages.append({'role': 'user', 'content': 'Public-worklist bootstrap receipt:\n' + json.dumps({
                'model_names': [row['name'] for row in receipt['models']],
                'handoff': receipt['handoff'], 'dependency_order_verified': False,
                'instruction': 'The tool history records the actual generated SQL and build results. '
                    'Do not assume business correctness or repeat writes blindly. Verify the task outputs '
                    'and repair failures using the SAME remaining shared HTTP budget; finish only after validation.'})})
            self._handoff_added = True
        return super()._request_action(messages, allowed_actions, **kwargs)
