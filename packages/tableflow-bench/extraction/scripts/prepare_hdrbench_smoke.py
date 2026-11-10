"""Materialize a few original HDRBench cases without downloading the full suite."""

from __future__ import annotations

import argparse
import json
import random
import shutil
from pathlib import Path


def prepare(source: Path, output: Path, limit: int = 3, seed: int | None = None) -> dict:
    source, output = source.resolve(), output.resolve()
    if not source.is_dir():
        raise ValueError(f'HDRBench source directory does not exist: {source}')
    if limit < 1:
        raise ValueError('limit must be positive')
    if source == output or source in output.parents or output in source.parents:
        raise ValueError('Source and output must be separate directories.')
    candidates = sorted(
        case for case in source.iterdir()
        if case.is_dir() and (case / 'variants/A/manifest_public.json').is_file()
    )
    candidates = (sorted(random.Random(seed).sample(candidates, min(limit, len(candidates))))
                  if seed is not None else candidates[:limit])
    if not candidates:
        raise ValueError('No variant-A HDRBench cases found.')
    selected, total = [], 0
    for case in candidates:
        variant = case / 'variants/A'
        relatives = ['case_card.md', 'manifest_public.json', 'universe_b/manifest_dirty.json']
        for folder in ['universe_l0', 'universe_b/l1', 'universe_b/l2', 'universe_b/l3/full']:
            directory = variant / folder
            if not directory.is_dir():
                raise ValueError(f'Missing original HDRBench level: {directory}')
            relatives.extend(str(path.relative_to(variant)) for path in directory.rglob('*') if path.is_file())
        files = [(variant / name, output / case.name / 'variants/A' / name) for name in relatives]
        present = [(src, dst) for src, dst in files if src.is_file()]
        size = sum(src.stat().st_size for src, _ in present)
        if size > 64 * 1024 * 1024:
            raise ValueError(f'Case exceeds lightweight size limit: {case.name}')
        for src, dst in present:
            if not src.resolve().is_relative_to(source):
                raise ValueError(f'Source file escapes benchmark root: {src}')
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        selected.append(case.name)
        total += size
    manifest = {
        'source': str(source), 'cases': selected, 'variant': 'A', 'seed': seed,
        'levels': ['l0', 'l1', 'l2', 'l3'], 'bytes': total,
        'note': 'Original files; no private manifest or oracle/trimmed outputs copied.',
    }
    (output / '_smoke_manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=3)
    parser.add_argument('--seed', type=int)
    args = parser.parse_args()
    print(json.dumps(prepare(args.source, args.output, args.limit, args.seed), indent=2))
