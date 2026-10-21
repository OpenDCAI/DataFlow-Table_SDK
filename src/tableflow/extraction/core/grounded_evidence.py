"""Bounded relationship observations, without heuristic semantic confidence."""

from __future__ import annotations

from collections import Counter


def has_supported_format_bridge(rows: list[dict]) -> bool:
    for row in rows:
        coverage = row.get('coverage') or {}
        if not row.get('normalization_sql'):
            continue
        if (coverage.get('left_unique') and coverage.get('left_complete') and coverage.get('right') == 1
                or coverage.get('right_unique') and coverage.get('right_complete') and coverage.get('left') == 1):
            return True
    return False


def relationship_observations(candidates: list[dict], limit: int = 8,
                              *, preserve_format_bridges: bool = False) -> list[dict]:
    unique = {}
    for row in candidates:
        key = tuple(str(row.get(name) or '') for name in ('left', 'left_column', 'right', 'right_column'))
        coverage = row.get('coverage') or {}
        if all(key) and coverage.get('left', 0) > 0 and coverage.get('right', 0) > 0:
            unique.setdefault(key, row)

    def priority(item):
        key, row = item
        c = row['coverage']
        keyed = bool(c.get('left_unique') or c.get('right_unique'))
        # Inclusion into a unique sampled domain is evidence, not an FK proof.
        if c.get('left_unique') and not c.get('right_unique'):
            inclusion = c['right']
        elif c.get('right_unique') and not c.get('left_unique'):
            inclusion = c['left']
        else:
            inclusion = min(c['left'], c['right'])
        return (-int(keyed), -inclusion, -min(c['left'], c['right']),
                -int(bool(c.get('complete'))), key)

    ordered = sorted(unique.items(), key=priority)
    reserved = []
    if preserve_format_bridges:
        pairs = Counter()
        for item in ordered:
            row = item[1]
            pair = tuple(sorted((row['left'], row['right'])))
            if not has_supported_format_bridge([row]) or pairs[pair] >= 2:
                continue
            reserved.append(item)
            pairs[pair] += 1
            if len(reserved) >= max(1, limit // 2):
                break
    selected, pairs, seen, structures = [], Counter(), set(), set()
    # Coverage alone cannot distinguish a small numeric measure from an FK.
    # Keep differing observed cardinality structures before a second similar edge.
    for require_diversity in (True, False):
        for key, row in [*reserved, *ordered]:
            if key in seen or len(selected) >= max(0, limit):
                continue
            pair = tuple(sorted((row['left'], row['right'])))
            coverage = row['coverage']
            uniqueness = (bool(coverage.get('left_unique')), bool(coverage.get('right_unique')))
            if require_diversity and not any(uniqueness):
                continue
            if row['left'] != pair[0]:
                uniqueness = uniqueness[::-1]
            structure = (pair, uniqueness)
            if pairs[pair] >= 2 or (require_diversity and structure in structures):
                continue
            seen.add(key)
            pairs[pair] += 1
            structures.add(structure)
            selected.append({name: row[name] for name in (
                'left', 'left_column', 'right', 'right_column', 'coverage', 'normalization_sql',
                'name_role_evidence',
            ) if name in row})
    positions = {}
    for key, _ in [*reserved, *ordered]:
        positions.setdefault(key, len(positions))
    selected.sort(key=lambda row: positions[(row['left'], row['left_column'], row['right'], row['right_column'])])
    return selected if limit > 0 else []
