"""Bounded, literal retrieval of explicitly referenced public DBT docs blocks."""

from collections import defaultdict, deque
import hashlib
import json
from pathlib import Path
import re


DOC = re.compile(r'''\bdoc\s*\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*\)''')
BLOCK = re.compile(r'\{%[-+]?\s*docs\s+([A-Za-z_][A-Za-z0-9_]*)\s*[-+]?%\}(.*?)\{%[-+]?\s*enddocs\s*[-+]?%\}', re.S)


def documentation_references(documentation: str) -> list[str]:
    """Inspect literal JSON values before regex matching escaped doc references."""
    try:
        payload = json.loads(documentation)
    except RecursionError:
        return []
    except (ValueError, TypeError):
        payload = documentation
    pending, names = [payload], []
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            names.extend(DOC.findall(item))
        elif isinstance(item, dict):
            pending.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            pending.extend(reversed(item))
    return list(dict.fromkeys(names))


def public_documentation_blocks(workspace: Path, documentation: str, *, max_characters=6000, max_blocks=24):
    """Return source text and provenance, never render or execute Jinja.

    Duplicate names remain explicitly ambiguous candidates. Package namespaces
    are not guessed, and no text outside the isolated public project is read.
    """
    requested = documentation_references(documentation)
    if not requested:
        return {}
    root = workspace.resolve()
    ignored = {'target', 'logs', '.git', '__pycache__', 'gold', 'evaluation_suite', 'submission'}
    index = defaultdict(list)
    for file in sorted(root.rglob('*.md')):
        relative = file.relative_to(root)
        if ignored.intersection(relative.parts) or not file.resolve().is_relative_to(root) or file.stat().st_size > 1000000:
            continue
        raw = file.read_bytes()
        text = raw.decode('utf-8', errors='replace')
        for name, body in BLOCK.findall(text):
            index[name].append({'name': name, 'path': relative.as_posix(),
                                'text': body.strip(), 'sha256': hashlib.sha256(raw).hexdigest(),
                                'namespace': relative.parts[1] if relative.parts[0] == 'dbt_packages' and len(relative.parts) > 2 else None})
    pending, seen = deque(requested), set()
    blocks, missing, remaining, truncated = [], [], max(0, max_characters), False
    while pending:
        name = pending.popleft()
        if name in seen:
            continue
        seen.add(name)
        choices = index.get(name, [])
        if not choices:
            missing.append(name)
        for item in choices:
            if len(blocks) >= max(0, max_blocks) or remaining <= 0:
                truncated = True
                break
            content = item['text'][:remaining]
            clipped = len(content) != len(item['text'])
            blocks.append({**item, 'text': content, 'truncated': clipped,
                           'ambiguous_name': len(choices) > 1})
            remaining -= len(content)
            truncated |= clipped
            pending.extend(DOC.findall(content))
    return {'blocks': blocks, 'unavailable_names': missing, 'truncated': truncated,
            'text_character_budget': max_characters,
            'scope': 'Only literal public docs blocks referenced by the supplied documentation. '
                     'Jinja remains unexecuted. Duplicate names are alternatives, not resolved declarations.'}
