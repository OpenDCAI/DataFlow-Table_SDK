"""Experiment-only bounded memoization; execute the pinned official rule body.

This is not enabled in the production scorer. Unknown evaluator versions fail
closed. Unknown scalar objects take the original path, not a cached comparison.
"""

import ast
import builtins
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import functools
import hashlib
import inspect
import textwrap
from types import FunctionType
from time import perf_counter


OFFICIAL_FILE_SHA256 = '126e00d703941dbaf05b6d6273df33959d041b692b913e30a19744599ebb6144'


def make_memoized_compare(original, *, max_sorted_values=20_000_000, max_pairs=65536):
    """Keep official sorting, tolerance, null handling and column search intact."""
    source_path = inspect.getsourcefile(original)
    with open(source_path, 'rb') as handle:
        if hashlib.sha256(handle.read()).hexdigest() != OFFICIAL_FILE_SHA256:
            raise ValueError('Unrecognized official evaluator source; no optimization applied.')
    tree = ast.parse(textwrap.dedent(inspect.getsource(original)))
    outer = tree.body[0]
    if not isinstance(outer, ast.FunctionDef) or outer.name != 'compare_pandas_table':
        raise ValueError('Unexpected official comparator.')
    nested = [node for node in outer.body if isinstance(node, ast.FunctionDef)]
    if len(nested) != 1 or nested[0].name != 'vectors_match':
        raise ValueError('Unexpected official vector comparator.')
    nested[0].decorator_list.append(ast.Name(id='_memoize_vectors', ctx=ast.Load()))
    ast.fix_missing_locations(tree)
    namespace = dict(original.__globals__)
    namespace['_memoize_vectors'] = lambda fn: fn
    exec(compile(tree, source_path, 'exec'), namespace)
    code = namespace[outer.name].__code__
    safe_types = {str, int, float, bool, type(None), bytes, date, datetime, time, timedelta, Decimal}
    pd = namespace['pd']
    safe_types.update({pd.Timestamp, pd.Timedelta, type(pd.NaT), type(pd.NA)})
    stats = {'calls': 0, 'sort_hits': 0, 'pair_hits': 0, 'sort_calls': 0,
             'sort_seconds': 0.0, 'sorted_values': 0,
             'uncached_vectors': 0, 'max_sorted_values': max_sorted_values, 'max_pairs': max_pairs}

    @functools.wraps(original)
    def compare(pred, gold, condition_cols=[], ignore_order=False):
        if (type(pred) is not pd.DataFrame or type(gold) is not pd.DataFrame
                or type(ignore_order) is not bool):
            return original(pred, gold, condition_cols, ignore_order)
        eligibility, sorted_cache, pairs = {}, {}, {}
        value_count = 0
        stats['calls'] += 1

        def safe(values):
            identity = id(values)
            if identity not in eligibility:
                eligible = type(values) is list and all(
                    type(value) in safe_types
                    and (type(value) not in {datetime, time, pd.Timestamp}
                         or value.tzinfo is None or type(value.tzinfo) is timezone)
                    for value in values)
                # Retain the vector so Python cannot reuse an identity during this call.
                eligibility[identity] = (values, eligible)
                if not eligible:
                    stats['uncached_vectors'] += 1
            return eligibility[identity][1]

        def sorted_once(values, *args, **kwargs):
            nonlocal value_count
            identity = id(values)
            if safe(values) and identity in sorted_cache:
                stats['sort_hits'] += 1
                return sorted_cache[identity]
            before = perf_counter()
            stats['sort_calls'] += 1
            try:
                result = builtins.sorted(values, *args, **kwargs)
            finally:
                stats['sort_seconds'] += perf_counter() - before
            if safe(values) and value_count + len(result) <= max_sorted_values:
                sorted_cache[identity] = result
                value_count += len(result)
                stats['sorted_values'] += len(result)
            return result

        def memoize_vectors(fn):
            @functools.wraps(fn)
            def vector(v1, v2, tol=1e-2, ignore_order_=False):
                eligible = safe(v1) and safe(v2)
                key = (id(v1), id(v2), tol, ignore_order_)
                if eligible and key in pairs:
                    stats['pair_hits'] += 1
                    return pairs[key]
                result = fn(v1, v2, tol, ignore_order_)
                if eligible and len(pairs) < max_pairs:
                    pairs[key] = result
                return result
            return vector

        globals_for_call = {**namespace, 'sorted': sorted_once, '_memoize_vectors': memoize_vectors}
        comparator = FunctionType(code, globals_for_call, original.__name__, original.__defaults__)
        return comparator(pred, gold, condition_cols, ignore_order)

    compare.memoization_stats = stats
    return compare
