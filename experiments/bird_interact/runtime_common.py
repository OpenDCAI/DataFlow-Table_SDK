"""Durable accounting shared by the fixed-300 BIRD agent and simulator."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time
import uuid

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with temporary.open('w', encoding='utf-8') as handle:
        json.dump(value, handle, indent=2, default=str)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def append(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(value, default=str) + '\n')
        handle.flush()
        os.fsync(handle.fileno())


def events(path):
    if not Path(path).exists():
        return []
    result = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        try:
            result.append(json.loads(line))
        except ValueError:
            continue
    return result


def buffer_sse_until_done(response):
    """An SSE completion ends at [DONE], not at an HTTP keep-alive socket close."""
    if response._content is not False or 'text/event-stream' not in response.headers.get('content-type', ''):
        return
    lines = []
    try:
        for line in response.iter_lines(chunk_size=128):
            lines.append(line)
            if line.startswith(b'data:') and line[5:].strip() == b'[DONE]':
                break
    finally:
        response.close()
    response._content = b'\n'.join(lines) + b'\n'
    response._content_consumed = True
    response.encoding = 'utf-8'


def completion_body(response):
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        return body
    choices, usage, reported_model, response_id = {}, None, None, None
    stream_error = None
    for line in response.content.decode('utf-8').splitlines():
        if not line.startswith('data:') or line[5:].strip() == '[DONE]':
            continue
        item = json.loads(line[5:])
        if item.get('error'):
            # Some gateways send the billable usage after an error frame.
            # Keep the error, but consume its accounting tail rather than
            # turning a known charge into unknown usage.
            stream_error = item
        usage = item.get('usage') or usage
        reported_model = item.get('model') or reported_model
        response_id = item.get('id') or response_id
        for choice in item.get('choices') or []:
            index = choice.get('index', 0)
            state = choices.setdefault(index, {'index': index, 'message': {'role': 'assistant', 'content': None},
                                               'finish_reason': None})
            state['finish_reason'] = choice.get('finish_reason') or state['finish_reason']
            delta = choice.get('delta') or choice.get('message') or {}
            message = state['message']
            for key in ('content', 'refusal'):
                value = delta.get(key)
                if isinstance(value, str):
                    message[key] = (message.get(key) or '') + value
            # Tool arguments are streamed JSON fragments, not visible prose.
            # Preserve them verbatim for the production bridge to validate.
            calls = state.setdefault('_tool_calls', {})
            for call in delta.get('tool_calls') or []:
                tool = calls.setdefault(call.get('index', 0), {'type': 'function',
                    'function': {'name': '', 'arguments': ''}})
                if call.get('id'):
                    tool['id'] = call['id']
                if call.get('type'):
                    tool['type'] = call['type']
                for key in ('name', 'arguments'):
                    value = (call.get('function') or {}).get(key)
                    if isinstance(value, str):
                        tool['function'][key] += value
    if stream_error is not None:
        body = {**stream_error}
        if usage is not None:
            body['usage'] = usage
        if reported_model:
            body['model'] = reported_model
        response._content = json.dumps(body).encode('utf-8')
        response.headers['content-type'] = 'application/json'
        return body
    result = []
    for index in sorted(choices):
        state = choices[index]
        calls = state.pop('_tool_calls', {})
        if calls:
            state['message']['tool_calls'] = [calls[i] for i in sorted(calls)]
        result.append(state)
    body = {'model': reported_model, 'choices': result}
    if response_id:
        body['id'] = response_id
    if usage is not None:
        body['usage'] = usage
    # A shared wire-format normalization, applied equally before either source parses JSON.
    response._content = json.dumps(body).encode()
    response.headers['content-type'] = 'application/json'
    return body


class ModelBudgetExceeded(RuntimeError):
    pass


class UpstreamIncompleteResponse(RuntimeError):
    pass


def diagnostic_transport_options(config):
    values = {"capture_responses": config.get("capture_model_responses", False),
              "detect_incomplete_responses": config.get("detect_incomplete_responses", False)}
    if any(type(value) is not bool for value in values.values()):
        raise ValueError("Explicit boolean diagnostic transport options required")
    if config.get('stream_model_requests'):
        if config['stream_model_requests'] is not True:
            raise ValueError('Explicit boolean stream-model-requests option required')
        values['streaming'] = True
    return values


def incomplete_generation_placeholder(parsed):
    """Recognize only the exact observed upstream template, not generic prose."""
    choices = parsed.get('choices')
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return False
    choice = choices[0]
    message = choice.get('message')
    return (choice.get('finish_reason') == 'stop' and isinstance(message, dict)
        and message.get('role') == 'assistant' and not message.get('tool_calls')
        and isinstance(message.get('content'), str)
        and message['content'].strip() == '\u672c\u6b21\u54cd\u5e94\u672a\u80fd\u5b8c\u6574\u751f\u6210\uff0c\u8bf7\u91cd\u8bd5\u3002')


class AccountedTransport:
    def __init__(self, output, run_root, base, key, component, limit, task_id, arm, *, guidance=False,
                 capture_responses=False, detect_incomplete_responses=False, network_device=None, streaming=False):
        self.output, self.run_root = Path(output), Path(run_root)
        self.base, self.key = base.rstrip('/'), key
        self.component, self.limit = component, limit
        self.task_id, self.arm, self.guidance = task_id, arm, guidance
        self.capture_responses = capture_responses
        self.detect_incomplete_responses = detect_incomplete_responses
        self.network_device = network_device
        self.streaming = streaming
        if network_device is not None:
            if (sys.platform != 'linux' or not isinstance(network_device, str)
                    or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', network_device)):
                raise ValueError('Explicit Linux network device required')
            socket.if_nametoindex(network_device)
        self.used = 0
        self.lock = threading.Lock()
        self.original_request = requests.sessions.Session.request

    def call(self, payload, timeout=600):
        with self.lock:
            if (self.run_root / 'dispatch-stop.json').exists():
                raise ModelBudgetExceeded('Run stopped before upstream dispatch.')
            if self.used >= self.limit:
                write(self.output / 'budget.json', {'used': self.used, 'limit': self.limit, 'blocked': True})
                raise ModelBudgetExceeded('Shared model request budget exhausted before dispatch.')
            self.used += 1
            number = self.used
        body = json.loads(json.dumps(payload))
        if self.streaming:
            body.update(stream=True, stream_options={'include_usage': True})
        if self.component == 'agent' and body.get('max_tokens') == 1200:
            body['max_tokens'] = 4000
        if self.guidance and number >= self.limit - 4:
            body.setdefault('messages', []).append({'role': 'user', 'content':
                f'Runtime model-request budget: request {number}/{self.limit}, {self.limit-number} remain afterward. '
                'Prioritize submitting your best grounded PostgreSQL SQL using submit_sql; stop broad exploration. '
                'Return one action JSON object. Do not claim success without the submission tool result.'})
        attempt = {'attempt_id': uuid.uuid4().hex, 'time_utc': now(), 'task_id': self.task_id,
                   'arm': self.arm, 'component': self.component, 'request_number': number,
                   'requested_model': body.get('model'), 'max_tokens': body.get('max_tokens'),
                   'payload_sha256': hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()}
        append(self.output / 'starts.jsonl', attempt)
        started = time.monotonic()
        terminal = {**attempt, 'usage_known': False, 'http_status': None, 'network_device': self.network_device,
                    'response_headers_received': False}
        try:
            session = requests.Session()
            session.trust_env = False
            if self.network_device is not None:
                device = self.network_device
                class BoundAdapter(HTTPAdapter):
                    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
                        kwargs['socket_options'] = [*HTTPConnection.default_socket_options,
                            (socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode() + b'\0')]
                        return super().init_poolmanager(connections, maxsize, block=block, **kwargs)
                session.mount(self.base.split('://')[0] + '://', BoundAdapter(max_retries=0))
            extra_options = {}
            if self.capture_responses:
                def received_headers(response, *unused, **ignored):
                    terminal.update(http_status=response.status_code, response_headers_received=True)
                    append(self.output / 'headers.jsonl', {'attempt_id': attempt['attempt_id'],
                        'time_utc': now(), 'seconds_to_headers': time.monotonic() - started,
                        'http_status': response.status_code, 'content_type': response.headers.get('content-type'),
                        'content_length': response.headers.get('content-length'),
                        'transfer_encoding': response.headers.get('transfer-encoding'),
                        'request_id': response.headers.get('x-request-id')})
                extra_options['hooks'] = {'response': received_headers}
            response = self.original_request(session, 'POST', self.base + '/chat/completions',
                headers={'Authorization': 'Bearer ' + self.key, 'Content-Type': 'application/json'},
                json=body, timeout=(15, timeout), allow_redirects=False, stream=self.streaming, **extra_options)
            terminal['http_status'] = response.status_code
            if self.streaming:
                buffer_sse_until_done(response)
            raw = response.content
            parsed = completion_body(response)
            usage = parsed.get('usage')
            terminal.update(reported_model=parsed.get('model'), usage=usage,
                usage_known=isinstance(usage, dict) and bool(usage) and
                any(key in usage for key in ('prompt_tokens', 'input_tokens')),
                request_id=response.headers.get('x-request-id') or parsed.get('id'))
            error = parsed.get('error') or {}
            terminal['error_type'] = error.get('type') if isinstance(error, dict) else 'upstream_error'
            terminal['error_code'] = error.get('code') if isinstance(error, dict) else None
            if response.status_code in {401, 402, 403}:
                write(self.run_root / 'dispatch-stop.json', {'reason': 'provider_auth_or_quota',
                    'http_status': response.status_code, 'time_utc': now()})
            if response.status_code == 200 and not terminal['usage_known']:
                write(self.run_root / 'dispatch-stop.json', {'reason': 'unknown_billed_usage', 'time_utc': now()})
            if self.capture_responses:
                evidence = response_evidence(response, parsed, raw, key=self.key)
                relative = Path('responses') / (attempt['attempt_id'] + '.json')
                write(self.output / relative, evidence)
                terminal['response_snapshot'] = relative.as_posix()
                terminal['response_snapshot_sha256'] = hashlib.sha256((self.output / relative).read_bytes()).hexdigest()
            if self.detect_incomplete_responses and response.status_code == 200 and incomplete_generation_placeholder(parsed):
                terminal['upstream_completion_failure'] = 'exact_incomplete_generation_placeholder'
                raise UpstreamIncompleteResponse('Upstream returned an incomplete-generation placeholder, not a model action.')
            return response
        except Exception as error:
            terminal['error_type'] = type(error).__name__
            raise
        finally:
            if 'session' in locals():
                session.close()
            terminal['elapsed_seconds'] = time.monotonic() - started
            append(self.output / 'receipts.jsonl', terminal)
            write(self.output / 'budget.json', {'used': self.used, 'limit': self.limit})


def response_evidence(response, parsed, raw, *, key):
    """Optional diagnostic capture, never used to repair or replace a reply."""
    text = raw.decode(response.encoding or 'utf-8', errors='replace')
    if key:
        text = text.replace(key, '[redacted]')
    text = re.sub(r'(?i)bearer\s+[^\s"<>]+|\bsk-[A-Za-z0-9_-]+', '[redacted]', text)
    maximum_characters = 256000
    choices = []
    for choice in parsed.get('choices') or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get('message') or {}
        if not isinstance(message, dict):
            message = {}
        content = message.get('content')
        tools = message.get('tool_calls')
        choices.append({'finish_reason': choice.get('finish_reason'),
            'message_keys': sorted(message), 'content_type': type(content).__name__,
            'content_characters': len(content) if isinstance(content, str) else None,
            'tool_calls': len(tools) if isinstance(tools, list) else 0,
            'refusal_present': bool(message.get('refusal'))})
    return {'kind': 'redacted_response_diagnostic_not_generation_input',
        'http_status': response.status_code, 'content_type': response.headers.get('content-type'),
        'original_wire_body_sha256': hashlib.sha256(raw).hexdigest(),
        'original_wire_bytes': len(raw), 'saved_text_truncated': len(text) > maximum_characters,
        'redacted_wire_text': text[:maximum_characters], 'choices': choices,
        'request_headers_captured': False, 'model_requests_added': 0}


def audit(output):
    starts, receipts = [], []
    for path in Path(output).rglob('starts.jsonl'):
        starts.extend(events(path))
    for path in Path(output).rglob('receipts.jsonl'):
        receipts.extend(events(path))
    a, b = [x['attempt_id'] for x in starts], [x['attempt_id'] for x in receipts]
    tokens = {'input': 0, 'output': 0, 'cached': 0}
    for row in receipts:
        usage = row.get('usage') or {}
        tokens['input'] += int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
        tokens['output'] += int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
        tokens['cached'] += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or
                                usage.get('cache_read_input_tokens') or 0)
    return {'starts': len(a), 'receipts': len(b), 'unclosed': len(set(a)-set(b)),
            'duplicate_ids': len(a)-len(set(a)) + len(b)-len(set(b)),
            'unknown_usage': sum(not x.get('usage_known') for x in receipts),
            'completion_errors': sum(x.get('http_status') == 200 and bool(x.get('error_type')) for x in receipts),
            'http_errors': sum(x.get('http_status') != 200 for x in receipts), 'tokens': tokens}
