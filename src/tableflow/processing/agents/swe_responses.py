"""Native Responses transport for the existing SWE tool loop.

The SWE-facing result remains a ModelResponse; no Chat endpoint is called.
Reasoning/output items are retained per assistant tool turn, not flattened into
text or silently discarded. The existing ProviderMeter owns retries/budget.
"""
from __future__ import annotations

import copy
import json
import sys
import time
import uuid
from pathlib import Path


def provider_request_hints(model_name, prompt_cache_key):
    """Optional cache and verbosity hints for supported Responses providers."""
    if 'deepseek' not in str(model_name).casefold():
        return {}
    return {
        'prompt_cache_key': prompt_cache_key,
        'text': {'verbosity': 'low'},
    }


class ResponseStreamFailure(RuntimeError):
    def __init__(self, event_type, payload):
        response = payload.get('response') or {}
        error = response.get('error') or payload.get('error') or payload
        if not isinstance(error, dict):
            error = {}
        self.code = error.get('code')
        self.retryable = event_type != 'response.incomplete' and self.code in {
            'server_error', 'overloaded', 'overloaded_error', 'rate_limit_exceeded',
            'temporarily_unavailable', 'service_unavailable'}
        if event_type in {'response.failed','error'} and self.code in {
                'upstream_error','transport_stream_ended'} and not response.get('output'):
            # Server/transport failed before a completed action was delivered.
            # ProviderMeter retries the identical input, consumes call slots and
            # retains uncertain billing. Never retry auth/schema or incomplete.
            self.retryable=True
        if (event_type == 'error' and self.code == 'bad_response'
                and 'upstream Responses stream ended without a terminal response'
                in str(error.get('message', '')) and not response.get('output')):
            # Only this explicit pre-terminal transport failure, not arbitrary
            # bad_response/auth/schema errors. The first terminal ends iteration.
            self.retryable = True
        self.provider_usage = response.get('usage')
        super().__init__(f"{event_type}: {self.code or 'unknown'}: {error.get('message', '')}")


class ResponsePayloadFailure(ValueError):
    """A completed, billed response may still contain invalid output."""
    def __init__(self,message,usage):
        self.provider_usage=usage
        super().__init__(message)


class ResponseIncompleteFailure(ResponsePayloadFailure):
    """A billed, incomplete generation is not a gateway outage or an action."""
    def __init__(self, raw):
        details = raw.get('incomplete_details') or {}
        self.reason = details.get('reason') if isinstance(details, dict) else None
        self.stop_code = 'output_limit' if self.reason == 'max_output_tokens' else 'response_incomplete'
        self.response_status = 'incomplete'
        super().__init__('Responses not completed: ' + str(self.reason or 'unknown'), raw.get('usage'))


def completed_output(raw,done,added):
    """Prefer canonical output; otherwise require complete, ordered done items.

    Never synthesize tool arguments from deltas, or drop an unfinished item.
    """
    output=raw.get('output')
    if isinstance(output,list) and output:
        return output,False
    if output not in (None,[]):
        raise ResponsePayloadFailure('Responses output is not an array',raw.get('usage'))
    if not done or sorted(done)!=list(range(len(done))) or added-set(done):
        raise ResponsePayloadFailure('Responses completed without complete output items',raw.get('usage'))
    result=[done[index] for index in range(len(done))]
    ids=set();calls=set()
    for item in result:
        identity=item.get('id')
        if not isinstance(identity,str) or not identity or identity in ids:
            raise ResponsePayloadFailure('Responses output item identity invalid',raw.get('usage'))
        ids.add(identity)
        kind=item.get('type')
        if kind=='function_call':
            call=item.get('call_id')
            if not isinstance(call,str) or not call or call in calls or not isinstance(item.get('name'),str) or not isinstance(item.get('arguments'),str):
                raise ResponsePayloadFailure('Responses completed function call is incomplete',raw.get('usage'))
            calls.add(call)
        elif kind=='reasoning':
            if item.get('status')=='in_progress':
                raise ResponsePayloadFailure('Unfinished reasoning item',raw.get('usage'))
        elif kind=='message':
            if not isinstance(item.get('content'),list) or item.get('status')=='in_progress':
                raise ResponsePayloadFailure('Responses completed message is incomplete',raw.get('usage'))
        else:
            raise ResponsePayloadFailure('Unsupported Responses output item: '+str(kind),raw.get('usage'))
    return result,True


class ResponsesCompletion:
    def __init__(self, config, private, *, client=None, clock=time.monotonic):
        from openai import OpenAI
        self.client = client or OpenAI(api_key=config.api_key, base_url=config.base_url,
                                       max_retries=0)
        self.config, self.private, self.clock = config, Path(private), clock
        self.outputs = {}
        self.sequence = 0
        self.last_timing = {}
        # Codex scopes this hint to one CLI session with a fresh UUID.  Keep it
        # stable for this completion instance, but never share it across tasks.
        self.prompt_cache_key = str(uuid.uuid4())

    def checkpoint(self):
        """Private session state, covered by the controller's checkpoint hash."""
        return {'version': 1, 'prompt_cache_key': self.prompt_cache_key,
                'outputs': [{'ids': list(k), 'output': copy.deepcopy(v)} for k,v in self.outputs.items()]}

    def restore_checkpoint(self, saved):
        # Old checkpoints retained the complete output chain but not cache
        # identity. Keep them readable without pretending to recover that key.
        rows = saved if isinstance(saved, list) else saved.get('outputs') if isinstance(saved, dict) else None
        key = self.prompt_cache_key
        if isinstance(saved, dict):
            if saved.get('version') != 1:
                raise ValueError('Unsupported Responses checkpoint version')
            candidate = saved.get('prompt_cache_key')
            if not isinstance(candidate, str) or str(uuid.UUID(candidate)) != candidate:
                raise ValueError('Invalid Responses cache identity')
            key = candidate
        if not isinstance(rows, list):
            raise ValueError('Responses checkpoint requires output records')
        outputs = {}
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get('ids'), list) or not row['ids']
                    or not all(isinstance(i,str) and i for i in row['ids'])
                    or len(set(row['ids'])) != len(row['ids']) or not isinstance(row.get('output'), list)
                    or tuple(row['ids']) in outputs):
                raise ValueError('Invalid retained Responses output identity')
            outputs[tuple(row['ids'])] = copy.deepcopy(row['output'])
        self.outputs, self.prompt_cache_key = outputs, key

    def input_items(self, messages):
        items = []
        for message in messages:
            role, content = message['role'], message.get('content')
            if role == 'tool':
                items.append({'type': 'function_call_output',
                              'call_id': message['tool_call_id'], 'output': content or ''})
            elif role == 'assistant' and message.get('tool_calls'):
                calls = message['tool_calls']
                key = tuple(call['id'] for call in calls)
                retained = self.outputs.get(key)
                if retained is None:
                    # Unknown historical turns must not pretend their reasoning
                    # state was preserved (e.g. a Chat conversation migration).
                    raise ValueError('Responses assistant state unavailable; do not silently migrate a Chat session')
                items.extend(copy.deepcopy(retained))
            elif role in {'system', 'developer', 'user', 'assistant'}:
                if not isinstance(content, str):
                    raise ValueError('SWE Responses transport requires text messages')
                items.append({'role': role, 'content': content})
            else:
                raise ValueError('Unsupported SWE message role: ' + str(role))
        return items

    def __call__(self, *args, **kwargs):
        from litellm.types.utils import ModelResponse
        if args or kwargs.get('n') not in {None, 1}:
            raise ValueError('SWE Responses supports one completion per request')
        effort = kwargs.get('reasoning_effort') or 'medium'
        self.last_timing = {'wire_api': 'responses', 'reasoning_effort': effort}
        request = {'model': self.config.model_name,
                   'input': self.input_items(kwargs['messages']),
                   'tools': [dict(type='function', **copy.deepcopy(t['function']))
                             for t in kwargs.get('tools', [])],
                   'tool_choice': kwargs.get('tool_choice', 'required'),
                   'reasoning': {'effort': effort},
                   'max_output_tokens': kwargs.get('max_tokens', self.config.chat_max_output_tokens),
                   'store': False, 'include': ['reasoning.encrypted_content'], 'stream': True}
        request.update(provider_request_hints(
            self.config.model_name,
            self.prompt_cache_key,
        ))
        self.last_timing.update({
            'prompt_cache_key_enabled': 'prompt_cache_key' in request,
            'text_verbosity': (request.get('text') or {}).get('verbosity'),
        })
        payload_sizes = {
            'input_chars': len(json.dumps(request['input'], ensure_ascii=False)),
            'tool_schema_chars': len(json.dumps(request['tools'], ensure_ascii=False)),
            'tool_result_chars': sum(len(json.dumps(i, ensure_ascii=False)) for i in request['input']
                                     if i.get('type') == 'function_call_output'),
            'reasoning_item_chars': sum(len(json.dumps(i, ensure_ascii=False)) for i in request['input']
                                        if i.get('type') == 'reasoning')}
        self.last_timing.update(payload_sizes)
        self.sequence += 1
        stem = self.private / ('responses-' + str(self.sequence))
        stem.with_suffix('.request.json').write_text(json.dumps(request, ensure_ascii=False), encoding='utf8')
        started, first_event, first_content, final = self.clock(), None, None, None
        event_count = 0
        done,added,created = {},set(),{}
        stream_item_conflicts = []
        # SDK retries disabled: exactly one owner (ProviderMeter) admits retries.
        stream = None
        try:
            stream = self.client.responses.create(**request, timeout=kwargs.get('timeout', 180))
            for event in stream:
                event_count += 1
                if hasattr(event,'model_dump'):
                    packet=event.model_dump(mode='json')
                    serialized=json.dumps(packet,ensure_ascii=False)
                    if self.config.api_key:serialized=serialized.replace(self.config.api_key,'[REDACTED]')
                    with stem.with_suffix('.events.jsonl').open('a',encoding='utf8') as evidence:
                        evidence.write(serialized+'\n')
                else:
                    packet={}
                if event.type=='response.created' and isinstance(packet.get('response'),dict):
                    created=packet['response']
                elif event.type=='response.output_item.added':
                    index=packet.get('output_index')
                    if type(index) is int and index>=0:added.add(index)
                elif event.type=='response.output_item.done':
                    index=packet.get('output_index');item=packet.get('item')
                    if type(index) is not int or index<0 or not isinstance(item,dict):
                        stream_item_conflicts.append({'kind':'invalid_done','index':index})
                    elif index in done and done[index]!=item:
                        # Wait for canonical completed output and usage rather
                        # than accepting a conflicting intermediate item.
                        stream_item_conflicts.append({'kind':'conflicting_done','index':index,
                            'first_type':done[index].get('type'),'second_type':item.get('type')})
                    else:
                        done[index]=copy.deepcopy(item)
                if first_event is None:
                    first_event = self.clock()
                if first_content is None and event.type in {
                        'response.output_text.delta', 'response.function_call_arguments.delta',
                        'response.reasoning_text.delta', 'response.reasoning_summary_text.delta'}:
                    first_content = self.clock()
                if event.type == 'response.completed':
                    final = event.response
                    # The canonical terminal owns status and usage. A trailing
                    # gateway error must not erase it or trigger paid retries.
                    break
                elif event.type in {'response.failed', 'response.incomplete', 'error'}:
                    payload = event.model_dump(mode='json')
                    serialized = json.dumps(payload, ensure_ascii=False)
                    if self.config.api_key:
                        serialized = serialized.replace(self.config.api_key, '[REDACTED]')
                    stem.with_suffix('.failure.json').write_text(serialized, encoding='utf8')
                    raw = payload.get('response')
                    if isinstance(raw, dict):
                        terminal = json.dumps(raw, ensure_ascii=False)
                        if self.config.api_key:
                            terminal = terminal.replace(self.config.api_key, '[REDACTED]')
                        stem.with_suffix('.response.json').write_text(terminal, encoding='utf8')
                        if raw.get('status') == 'incomplete':
                            raise ResponseIncompleteFailure(raw)
                    raise ResponseStreamFailure(event.type, payload)
        finally:
            pending_error = sys.exc_info()[0]
            close_error = None
            if stream is not None:
                try:
                    stream.close()
                except Exception as exc:
                    close_error = type(exc).__name__
                    # Cleanup cannot override an already received terminal.
                    if final is None and pending_error is None:
                        raise
            self.last_timing = {'time_to_first_event_seconds': None if first_event is None else first_event-started,
                                'time_to_first_content_seconds': None if first_content is None else first_content-started,
                                'stream_event_count': event_count,
                                'stream_seconds': self.clock()-started, 'reasoning_effort': effort,
                                'wire_api': 'responses', 'stream_item_conflicts':stream_item_conflicts,
                                'max_output_tokens': request['max_output_tokens'],
                                'stream_close_error': close_error,
                                'prompt_cache_key_enabled': 'prompt_cache_key' in request,
                                'text_verbosity': (request.get('text') or {}).get('verbosity'),
                                **payload_sizes}
        if final is None:
            raise ResponseStreamFailure('response.failed',{'error':{
                'code':'transport_stream_ended','message':'Missing completed Responses result/usage'}})
        raw = final.model_dump(mode='json')
        serialized = json.dumps(raw, ensure_ascii=False)
        if self.config.api_key:
            serialized = serialized.replace(self.config.api_key, '[REDACTED]')
        stem.with_suffix('.response.json').write_text(serialized, encoding='utf8')
        self.last_timing['response_status'] = raw.get('status')
        self.last_timing['incomplete_details'] = raw.get('incomplete_details')
        if raw.get('status') == 'incomplete':
            raise ResponseIncompleteFailure(raw)
        if final.status != 'completed' or final.usage is None:
            raise ResponsePayloadFailure('Missing completed Responses result/usage', raw.get('usage'))
        if stream_item_conflicts and not (isinstance(raw.get('output'),list) and raw['output']):
            # Ambiguous stream fallback is still rejected, with usage retained.
            raise ResponsePayloadFailure('Responses missing canonical output after conflicting stream items',raw.get('usage'))
        output,reconstructed=completed_output(raw,done,added)
        if reconstructed:
            self.last_timing['output_from_complete_stream_items']=True
            stem.with_suffix('.assembled.json').write_text(json.dumps({
                'output':output,'source':'response.output_item.done','created_model':created.get('model'),
                'terminal_output_missing':True},ensure_ascii=False),encoding='utf8')
        calls, text = [], []
        for item in output:
            if item['type'] == 'function_call':
                calls.append({'id': item['call_id'], 'type': 'function',
                              'function': {'name': item['name'], 'arguments': item['arguments']}})
            elif item['type'] == 'message':
                for part in item.get('content', []):
                    if part['type'] == 'output_text':
                        text.append(part['text'])
                    else:
                        raise ValueError('Unsupported Responses message content: ' + part['type'])
            elif item['type'] != 'reasoning':
                raise ValueError('Unsupported Responses output item: ' + item['type'])
        usage = raw['usage']
        if not calls and not ''.join(text).strip():
            # Do not send gateway whitespace into paid format-correction turns.
            raise ResponsePayloadFailure('Responses completed with blank text and no tool calls',usage)
        # Responses input_tokens includes cached input; ProviderMeter subtracts
        # it once. Output includes reasoning tokens: never bill them twice.
        normalized = {'prompt_tokens': usage['input_tokens'],
                      'completion_tokens': usage['output_tokens'],
                      'total_tokens': usage['total_tokens'],
                      'prompt_tokens_details': usage.get('input_tokens_details') or {},
                      'completion_tokens_details': usage.get('output_tokens_details') or {}}
        # Requested-model label is not evidence of provider route/model identity.
        actual_model=raw.get('model') or created.get('model')
        self.last_timing['provider_model_reported']=actual_model
        result = ModelResponse(model=actual_model or self.config.model_name, choices=[{'index': 0,
            'finish_reason': 'tool_calls' if calls else 'stop',
            'message': {'role': 'assistant', 'content': ''.join(text), 'tool_calls': calls}}], usage=normalized)
        if calls:
            self.outputs[tuple(c['id'] for c in calls)] = copy.deepcopy(output)
        self.last_timing['reasoning_tokens'] = (usage.get('output_tokens_details') or {}).get('reasoning_tokens')
        return result
