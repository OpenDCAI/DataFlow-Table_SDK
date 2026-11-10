"""Processing's model/action/observation loop, adapted from SWE-agent 1.1.0.

The original MIT copyright and permission notice is in ../LICENSE.swe-agent.
Workbook execution, sealing, cleanup and continuation belong to WorkspaceOwner
and the controller; this loop records proposals and dispatches validated calls.
"""
from __future__ import annotations

import base64
import copy
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jinja2 import Template
from pydantic import BaseModel, ConfigDict
from tenacity import RetryError

from .model import APIModel, APIModelConfig
from ..runtime.agent_errors import (
    ContentPolicyViolationError, ContextWindowExceededError, CostLimitExceededError,
    FormatError, TotalCostLimitExceededError,
)
from ..runtime.agent_logging import get_logger
from ..runtime.agent_state import AgentRunResult, StepOutput
from ..tools.function_calls import ACTION_MARKER, FORMAT_ERROR_TEMPLATE, FunctionCallingParser, ToolConfig


class TemplateConfig(BaseModel):
    system_template: str
    instance_template: str
    next_step_template: str
    next_step_no_output_template: str
    max_observation_length: int
    model_config = ConfigDict(extra='forbid')


class ExecutionConfig(BaseModel):
    templates: TemplateConfig
    tools: ToolConfig
    model: APIModelConfig
    max_requeries: int = 3
    model_config = ConfigDict(extra='forbid')


class TaskStatement(BaseModel):
    id: str
    text: str
    extra_fields: dict[str, Any]


class _TotalExecutionTimeExceeded(Exception):
    """The accumulated tool-execution allowance is exhausted."""


class WorkspaceAgent:
    def __init__(self, owner, config: ExecutionConfig):
        config = config.model_copy(deep=True)
        self.owner = owner
        self.name = 'main'
        self.templates = config.templates
        self.tools = SimpleNamespace(config=config.tools)
        self.parser = FunctionCallingParser(owner.private)
        self.model = APIModel(config.model, config.tools)
        self.max_requeries = config.max_requeries
        self.logger = get_logger('tableflow.processing.agent', emoji='🤠')
        self.history = []
        self.trajectory = []
        self.info = {}
        self._problem_statement = None
        self.traj_path = None
        self._total_execution_time = 0.0

    @property
    def messages(self):
        # History remains append-only; provider conversion copies the selected records.
        return [entry for entry in self.history if entry['agent'] == self.name]

    def _append_history(self, item):
        self.history.append(item)

    def setup(self, problem_statement: TaskStatement, output_dir: Path):
        output_dir.mkdir(parents=True, exist_ok=True)
        self._problem_statement = problem_statement
        self.traj_path = output_dir / (problem_statement.id + '.traj')
        self.info = {}
        system = Template(self.templates.system_template).render(**self._get_format_dict())
        self._append_history({'role': 'system', 'content': system, 'agent': self.name,
                              'message_type': 'system_prompt'})
        self._add_templated_messages_to_history([self.templates.instance_template])

    def _get_format_dict(self, **kwargs):
        assert self._problem_statement is not None
        return dict(**kwargs, problem_statement=self._problem_statement.text,
                    **self._problem_statement.extra_fields)

    def _add_templated_messages_to_history(self, templates, tool_call_ids=None, **kwargs):
        format_dict = self._get_format_dict(**kwargs)
        message = '\n'.join(Template(template).render(**format_dict) for template in templates)
        self.logger.info('MODEL INPUT\n%s', message, extra={'highlighter': None})
        item = {'role': 'user', 'content': message, 'agent': self.name, 'message_type': 'observation'}
        if tool_call_ids:
            if len(tool_call_ids) != 1:
                raise ValueError('Each observation must identify exactly one tool call')
            item['role'] = 'tool'
            item['tool_call_ids'] = tool_call_ids
        self._append_history(item)

    def add_step_to_history(self, step):
        # Normalize dict arguments only for provider history, preserving trajectory values.
        step = step.model_copy(deep=True)
        for call in step.tool_calls or []:
            if isinstance(call['function']['arguments'], dict):
                call['function']['arguments'] = json.dumps(call['function']['arguments'], ensure_ascii=False)
        self._append_history({'role': 'assistant', 'content': step.output,
            'thought': step.thought, 'action': step.action, 'agent': self.name,
            'tool_calls': step.tool_calls, 'message_type': 'action',
            **{k: getattr(step, k) for k in ('thinking_blocks', 'reasoning_content',
                'reasoning_text', 'reasoning_items', 'reasoning_details')}})
        if step.action.startswith(ACTION_MARKER):
            call = json.loads(base64.b64decode(step.action[len(ACTION_MARKER):]))
            if 'calls' in call:
                results = json.loads(step.observation)['tool_results']
                if [r['id'] for r in results] != step.tool_call_ids:
                    raise RuntimeError('Tool result IDs differ from the assistant batch')
                for result in results:
                    text = json.dumps(result['result'], ensure_ascii=False, default=str, separators=(',', ':'))
                    self._add_templated_messages_to_history([self.templates.next_step_template],
                        observation=text, elided_chars=0, max_observation_length=len(text),
                        tool_call_ids=[result['id']], **step.state)
                return
        template = (self.templates.next_step_no_output_template if not step.observation.strip()
                    else self.templates.next_step_template)
        # Workspace tools already own their bounds and saved-output continuation.
        self._add_templated_messages_to_history([template], observation=step.observation,
            elided_chars=0, max_observation_length=max(self.templates.max_observation_length, len(step.observation)),
            tool_call_ids=step.tool_call_ids, **step.state)

    def get_model_requery_history(self, error_template, *, output, **kwargs):
        rejected = kwargs.get('rejected_tool_calls')
        if rejected and rejected != 'null':
            output += '\nRejected tool calls (not executed): ' + rejected
        text = Template(error_template).render(**{**kwargs, **self._get_format_dict()})
        self._append_history({'role': 'assistant', 'content': output, 'agent': self.name,
                              'message_type': 'assistant'})
        self._append_history({'role': 'user', 'content': text, 'agent': self.name, 'message_type': 'user'})
        return self.messages

    def handle_submission(self, step):
        if self.owner.submission is not None:
            step = step.model_copy(deep=True)
            step.done, step.exit_status = True, 'submitted'
            step.submission = json.dumps(self.owner.submission)
        return step

    def attempt_autosubmission_after_error(self, step):
        step = step.model_copy(deep=True)
        step.done = True
        step.observation = ('Execution interrupted; workspace retained. '
                            'Cleanup and configured artifact recovery follow after the loop.')
        return step

    def handle_action(self, step):
        if not step.action.startswith(ACTION_MARKER):
            raise RuntimeError('Only validated structured tool actions enter this workspace')
        call = json.loads(base64.b64decode(step.action[len(ACTION_MARKER):]))
        started = time.perf_counter()
        if 'calls' in call:
            # Sequential dispatch preserves the original transaction and submission owner.
            results = [{'id': item['id'], 'result': self.owner.model_view(
                self.owner.dispatch(item['tool'], item['arguments']))} for item in call['calls']]
            value = {'tool_results': results}
        else:
            value = self.owner.model_view(self.owner.dispatch(call['tool'], call['arguments']))
        step.observation = json.dumps(value, ensure_ascii=False, default=str, separators=(',', ':'))
        step.execution_time = time.perf_counter() - started
        self._total_execution_time += step.execution_time
        step.state = {}
        return self.handle_submission(step)

    def forward(self, history):
        if self._total_execution_time > self.tools.config.total_execution_timeout:
            raise _TotalExecutionTimeExceeded()
        step = StepOutput(query=copy.deepcopy(history))
        try:
            output = self.model.query(history)
            step.output = output['message']
            step.thought, step.action = self.parser(output, self.tools.config.commands)
            step.thinking_blocks = output.get('thinking_blocks', [])
            step.reasoning_content = output.get('reasoning_content')
            step.reasoning_text = output.get('reasoning_text')
            step.reasoning_items = output.get('reasoning_items')
            step.reasoning_details = output.get('reasoning_details')
            if output.get('tool_calls') is not None:
                step.tool_call_ids = [call['id'] for call in output['tool_calls']]
                step.tool_calls = output['tool_calls']
            return self.handle_action(step)
        except Exception as exc:
            if step.action == step.thought == '':
                step.thought = step.output
            exc.step = step
            raise

    def forward_with_handling(self, history):
        def stop(status, message):
            self.logger.warning(message)
            return self.attempt_autosubmission_after_error(
                StepOutput(thought=message, exit_status=status, output=message, done=True))

        # max_requeries counts additional attempts, each admitted by ProviderMeter.
        for _ in range(self.max_requeries + 1):
            try:
                return self.forward(history)
            except (KeyboardInterrupt, EOFError):
                raise
            except FormatError as exc:
                step = getattr(exc, 'step', StepOutput())
                self.add_step_to_trajectory(step)
                message = getattr(exc, 'message', '') or (exc.args[0] if exc.args else '')
                history = self.get_model_requery_history(FORMAT_ERROR_TEMPLATE,
                    **step.to_template_format_dict(), **getattr(exc, 'extra_info', {}), exception_message=message)
            except ContentPolicyViolationError:
                self.logger.warning('Content policy violation, trying to resample')
            except _TotalExecutionTimeExceeded:
                return stop('exit_total_execution_time', 'Exit due to total execution time exceeded')
            except ContextWindowExceededError:
                return stop('exit_context', 'Exit due to context window')
            except TotalCostLimitExceededError:
                raise
            except CostLimitExceededError:
                return stop('exit_cost', 'Exit due to cost limit')
            except RetryError as exc:
                return stop('exit_api', f'Exit due to retry error: {exc}')
            except RuntimeError as exc:
                return stop('exit_error', f'Exit due to runtime error: {exc}')
            except Exception as exc:
                self.logger.exception('Processing step failed')
                return stop('exit_error', f'Exit due to unknown error: {exc}')
        # Retain the prior private checkpoint wording for continuity with saved runs.
        return stop('exit_format', 'Exit due to repeated format/blocklist/bash syntax errors')

    def add_step_to_trajectory(self, step):
        self.trajectory.append({'action': step.action, 'observation': step.observation, 'response': step.output,
            'thought': step.thought, 'execution_time': step.execution_time, 'state': step.state,
            'query': step.query, 'extra_info': step.extra_info})

    def get_trajectory_data(self):
        return copy.deepcopy({'trajectory': self.trajectory, 'history': self.history, 'info': self.info,
                              'replay_config': None, 'environment': 'tableflow-swe'})

    def save_trajectory(self):
        assert self.traj_path is not None
        self.traj_path.write_text(json.dumps(self.get_trajectory_data(), indent=2), encoding='utf8')

    def step(self):
        result = self.forward_with_handling(self.messages)
        self.add_step_to_history(result)
        self.info.update(submission=result.submission, exit_status=result.exit_status,
                         model_stats=self.model.stats.model_dump())
        self.add_step_to_trajectory(result)
        return result

    def run(self, problem_statement: TaskStatement, output_dir: Path):
        self.setup(problem_statement=problem_statement, output_dir=output_dir)
        result = StepOutput()
        while not result.done:
            result = self.step()
            self.save_trajectory()
        return AgentRunResult(info=self.info, trajectory=self.trajectory)
