"""Typed tool definitions and ordered structured-call parsing for Processing.

Schema construction and required/extra-argument validation are adapted from
SWE-agent. The original MIT notice is retained in ../LICENSE.swe-agent.
"""
from __future__ import annotations

import base64
import json
from functools import cached_property
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..runtime.agent_errors import FunctionCallingFormatError

ACTION_MARKER = '__TABLEFLOW_SWE_TOOL__'
FORMAT_ERROR_TEMPLATE = ('Tool-call parsing failed: {{exception_message}}. '
    'Use one or more available function calls with valid JSON arguments. '
    'Calls execute in the listed order. Submit existing outputs when ready.')

# bool is not an integer for tool admission.
ARGUMENT_TYPES = {
    'string': lambda value: isinstance(value, str),
    'integer': lambda value: type(value) is int,
    'array': lambda value: isinstance(value, list),
    'object': lambda value: isinstance(value, dict),
    'boolean': lambda value: type(value) is bool,
}


class ToolArgument(BaseModel):
    name: str
    type: str
    description: str
    required: bool
    items: dict[str, str] | None = None
    enum: list[str] | None = None
    model_config = ConfigDict(extra='forbid')


class ToolCommand(BaseModel):
    name: str
    docstring: str
    arguments: list[ToolArgument] = Field(default_factory=list)
    model_config = ConfigDict(extra='forbid')

    @model_validator(mode='after')
    def unique_arguments(self):
        names = [arg.name for arg in self.arguments]
        if len(names) != len(set(names)):
            raise ValueError('Duplicate tool argument: ' + self.name)
        for argument in self.arguments:
            if argument.type not in ARGUMENT_TYPES:
                raise ValueError('Unsupported tool argument type: ' + argument.type)
        return self

    def get_function_calling_tool(self) -> dict:
        properties, required = {}, []
        for arg in self.arguments:
            properties[arg.name] = {'type': arg.type, 'description': arg.description}
            if arg.items:
                properties[arg.name]['items'] = arg.items
            if arg.required:
                required.append(arg.name)
            if arg.enum:
                properties[arg.name]['enum'] = arg.enum
        return {'type': 'function', 'function': {'name': self.name, 'description': self.docstring,
            'parameters': {'type': 'object', 'properties': properties, 'required': required}}}


class ToolConfig(BaseModel):
    commands: list[ToolCommand]
    execution_timeout: int
    total_execution_timeout: float
    model_config = ConfigDict(extra='forbid')

    @model_validator(mode='after')
    def unique_commands(self):
        names = [command.name for command in self.commands]
        if len(names) != len(set(names)):
            raise ValueError('Duplicate tool names')
        return self

    @cached_property
    def tools(self) -> list[dict]:
        return [command.get_function_calling_tool() for command in self.commands]

    @property
    def use_function_calling(self) -> bool:
        return True


class FunctionCallingParser:
    """Validate proposals without changing the provider's original tool calls."""

    def __init__(self, private: Path):
        self.private = private

    def _parse_tool_call(self, call, commands):
        if (not isinstance(call, dict) or not isinstance(call.get('function'), dict)
                or not {'name', 'arguments'} <= call['function'].keys()):
            raise FunctionCallingFormatError('Tool call requires name and arguments', 'invalid_json')
        args = call['function']['arguments']
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, TypeError) as exc:
                raise FunctionCallingFormatError('Tool arguments must be valid JSON', 'invalid_json') from exc
        if not isinstance(args, dict):
            raise FunctionCallingFormatError('Tool arguments must be an object', 'invalid_json')
        command = next((c for c in commands if c.name == call['function']['name']), None)
        if command is None:
            raise FunctionCallingFormatError(
                f"Command '{call['function']['name']}' not found in list of available commands.", 'invalid_command')
        for field in command.arguments:
            check_type = ARGUMENT_TYPES[field.type]
            if field.name in args and (not check_type(args[field.name])
                    or field.enum and args[field.name] not in field.enum):
                raise FunctionCallingFormatError(
                    f'{command.name}.{field.name} requires {field.type}'
                    + (f' from {field.enum}' if field.enum else ''), 'invalid_argument')
        if command.name == 'run_python' and sum(k in args for k in ('code', 'script')) != 1:
            raise FunctionCallingFormatError('Provide exactly one of code, script', 'invalid_argument')
        missing = {arg.name for arg in command.arguments if arg.required} - args.keys()
        if missing:
            raise FunctionCallingFormatError(f"Required argument(s) missing: {', '.join(missing)}", 'missing_arg')
        extra = args.keys() - {arg.name for arg in command.arguments}
        if extra:
            raise FunctionCallingFormatError(f"Unexpected argument(s): {', '.join(extra)}", 'unexpected_arg')
        return ACTION_MARKER + base64.b64encode(json.dumps(
            {'tool': call['function']['name'], 'arguments': args}).encode()).decode()

    def __call__(self, model_response, commands, strict=False):
        try:
            return self._parse_response(model_response, commands, strict)
        except FunctionCallingFormatError as exc:
            exc.extra_info = {**getattr(exc, 'extra_info', {}),
                'rejected_tool_calls': json.dumps(
                    model_response.get('tool_calls') if isinstance(model_response, dict) else model_response,
                    ensure_ascii=False)}
            raise
        except (KeyError, TypeError, ValueError) as exc:
            with (self.private / 'parser_failures.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'origin': 'harness', 'phase': 'tool_parsing',
                    'exception_type': type(exc).__name__, 'execution_started': False}) + '\n')
            raise FunctionCallingFormatError(
                'Internal tool parser failure; no tool executed. Retry the same intended call; '
                'this is not evidence that your arguments were wrong.',
                'parser_failure', origin='harness', model_actionable=False,
                execution_started=False) from exc

    def _parse_response(self, model_response, commands, strict=False):
        if not isinstance(model_response, dict):
            raise FunctionCallingFormatError('Model response must be an object', 'invalid_json')
        calls = model_response.get('tool_calls')
        if not isinstance(calls, list) or not calls:
            raise FunctionCallingFormatError('No function calls were provided', 'missing')
        ids = [call.get('id') for call in calls if isinstance(call, dict)]
        if len(ids) != len(calls) or any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            raise FunctionCallingFormatError('Tool call IDs must be nonempty and unique', 'invalid_json')
        parsed = []
        for call in calls:
            if (not isinstance(call, dict) or not isinstance(call.get('function'), dict)
                    or not {'name', 'arguments'} <= call['function'].keys()):
                raise FunctionCallingFormatError('Tool call requires name and arguments', 'invalid_json')
            if not isinstance(call['function']['name'], str):
                raise FunctionCallingFormatError('Tool name must be a string', 'invalid_command')
            action = self._parse_tool_call(call, commands)
            parsed.append(dict(json.loads(base64.b64decode(action[len(ACTION_MARKER):])), id=call['id']))
        if len(parsed) == 1:
            return model_response.get('message', ''), action
        envelope = base64.b64encode(json.dumps({'calls': parsed}).encode()).decode()
        return model_response.get('message', ''), ACTION_MARKER + envelope
