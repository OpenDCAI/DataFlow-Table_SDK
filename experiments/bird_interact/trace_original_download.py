"""Read compressed local conversation evidence for the original BIRD data source."""

import argparse
import io
import json
from pathlib import Path
import re

import zstandard


PATTERN = re.compile(r'bird_interact_with_gt|bird-interact-lite-exp|gt_kg_testcases|combine_public_with_gt', re.I)


def redact(value):
    value = re.sub(r'\bsk-[A-Za-z0-9_-]+', '[REDACTED]', value)
    value = re.sub(r'(?i)(bearer\s+)[^\s"\\]+', r'\1[REDACTED]', value)
    return re.sub(r'(?i)(api[_-]?key["\s:=]+)[^\s,";]+', r'\1[REDACTED]', value)


def scan(source, output, until, limit):
    hits = []
    scanned = 0
    with source.open('rb') as raw:
        with zstandard.ZstdDecompressor().stream_reader(raw) as stream:
            for number, line in enumerate(io.TextIOWrapper(stream, encoding='utf-8')):
                scanned += 1
                if not PATTERN.search(line):
                    continue
                row = json.loads(line)
                timestamp = str(row.get('timestamp') or '')
                if timestamp and timestamp[:10] > until:
                    break
                payload = row.get('payload') or {}
                text = json.dumps(payload, ensure_ascii=False)
                # A repeated full conversation in a context window is not original download evidence.
                if len(text) > 150000:
                    continue
                snippets = []
                for match in PATTERN.finditer(text):
                    snippets.append(redact(text[max(0, match.start() - 700):match.end() + 1600]))
                    if len(snippets) == 4:
                        break
                hits.append({'line': number + 1, 'timestamp': timestamp, 'type': row.get('type'),
                             'payload_type': payload.get('type'), 'role': payload.get('role'),
                             'snippets': snippets})
                if len(hits) >= limit:
                    break
    report = {'source': str(source), 'lines_scanned': scanned, 'until': until, 'hits': hits}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'lines_scanned': scanned, 'hits': len(hits), 'output': str(output)}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--until', default='2026-09-01')
    parser.add_argument('--limit', type=int, default=100)
    args = parser.parse_args()
    scan(args.source, args.output, args.until, args.limit)
