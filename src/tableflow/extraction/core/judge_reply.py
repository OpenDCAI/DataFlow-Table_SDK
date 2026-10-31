"""Decode JSON judge replies, allowing a single whole-response Markdown fence."""

import json
import re


def decode_judge_reply(value):
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith('```'):
        match = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', text, re.S | re.I)
        if not match:
            raise ValueError('Not a single fenced JSON response.')
        text = match.group(1)
    return json.loads(text)
