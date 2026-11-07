"""Pure accounting projection for sequential model windows on one prepaid key.

This module never authorizes a new spending cap. Live callers must establish
exclusive local ownership and retain source snapshots before
using any foreign-model interval. Unknown receipt usage is not subtracted from
its account movement. Model inference, result selection and retries are untouched.
"""

from decimal import Decimal, InvalidOperation
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path

UNITS_PER_USD = 500000


def counter(snapshot):
    used = snapshot.get('total_used')
    if type(used) is not int or used < 0:
        raise ValueError('Nonnegative cumulative usage counters are required.')
    return used


def usd_units(value):
    if type(value) not in (int, float, str, Decimal):
        raise ValueError('An explicit finite nonnegative balance amount is required.')
    try:
        amount = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError('An explicit finite nonnegative balance amount is required.') from error
    if not amount.is_finite() or amount < 0:
        raise ValueError('An explicit finite nonnegative balance amount is required.')
    units = amount * UNITS_PER_USD
    if units != units.to_integral_value():
        raise ValueError('The balance amount must be representable in account units.')
    return int(units)


def project(model, opening, current, windows, *, authorized_stop_usd=350, reserve_usd=20):
    """Calculate a model's net spend, retaining its immutable original origin.

    Windows are account-counter intervals, not sums of token estimates. A caller
    cannot omit a failed request with unknown usage from a measured interval.
    The closed/exclusive flags describe required external evidence, not a proof
    of that evidence: this pure function must never admit a paid worker itself.
    """
    origin, latest = counter(opening), counter(current)
    if latest < origin:
        raise ValueError('Usage counter reset; do not silently reset the origin.')
    limit, reserve = usd_units(authorized_stop_usd), usd_units(reserve_usd)
    available = current.get('total_available')
    if type(available) is not int or available < 0:
        raise ValueError('Verified nonnegative available balance is required.')
    intervals = []
    for window in windows:
        if (not window.get('model') or window['model'] == model
                or window.get('closed') is not True
                or window.get('exclusive') is not True):
            raise ValueError('Only evidenced closed exclusive foreign-model windows may be excluded.')
        start, end = counter(window['opening_quota']), counter(window['closing_quota'])
        if not origin <= start <= end <= latest:
            raise ValueError('Foreign-model window is outside the original accounting interval.')
        intervals.append((start, end))
    intervals.sort()
    for previous, following in zip(intervals, intervals[1:]):
        if following[0] < previous[1] or following == previous:
            raise ValueError('Foreign-model windows overlap or were listed twice.')
    excluded = sum(end - start for start, end in intervals)
    gross = latest - origin
    net = gross - excluded
    return {'original_opening_total_used': origin, 'current_total_used': latest,
            'gross_account_debit_units': gross, 'excluded_foreign_window_units': excluded,
            'model_debit_units': net, 'authorized_model_stop_units': limit,
            'remaining_model_allowance_units': max(0, limit - net),
            'equivalent_raw_stop_total_used': origin + excluded + limit,
            'reserve_units': reserve, 'available_units': available,
            'must_stop_dispatch': net >= limit or available <= reserve,
            'scope': 'Observed exclusive account windows, not per-request invoices. '
                     'No origin reset, token-estimate substitution or live guard change.'}


def evidence_reference(path):
    path = Path(path).resolve()
    return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def verified_windows(plan):
    """Verify frozen account anchors and local model exclusivity, not token prices."""
    reference = plan.get('model_budget_evidence')
    if not reference:
        return []
    path = Path(reference['path'])
    if hashlib.sha256(path.read_bytes()).hexdigest() != reference['sha256']:
        raise ValueError('Model accounting evidence changed.')
    evidence = json.loads(path.read_text(encoding='utf-8'))
    if (evidence['model'] != plan['model'] or evidence['original_opening_quota'] != plan['opening_quota']
            or evidence['authorized_stop_account_units'] != plan['observed_stop_usd']
            or evidence['physical_reserve_account_units'] != plan['reserve_usd']):
        raise ValueError('Accounting cannot change the original model, origin or authorization.')
    workspace = Path(evidence['evidence_workspace']).resolve()
    def verified_file(source):
        file = (workspace / source['path']).resolve()
        if not file.is_relative_to(workspace) or any(p.lower() in ('.git', 'config.local.py', '.env') for p in file.parts):
            raise ValueError('Unsafe accounting evidence path.')
        if hashlib.sha256(file.read_bytes()).hexdigest() != source['sha256']:
            raise ValueError('An accounting source snapshot changed.')
        return file
    result = []
    for window in evidence['foreign_windows']:
        for name in ('opening', 'closing'):
            source = window[name + '_source']
            body = json.loads(verified_file(source).read_text(encoding='utf-8'))
            if body[source['field']] != window[name + '_quota']:
                raise ValueError('Foreign-window quota differs from its frozen source.')
        inventory = verified_file(window['request_inventory'])
        start = datetime.fromisoformat(window['start_utc'])
        end = datetime.fromisoformat(window['end_utc'])
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError('Explicit increasing financial-window times are required.')
        count = 0
        with inventory.open(encoding='utf-8-sig', newline='') as handle:
            for row in csv.DictReader(handle):
                a, b = datetime.fromisoformat(row['started_utc']), datetime.fromisoformat(row['estimated_finished_utc'])
                if a < end and b >= start:
                    if row['model'] != window['model']:
                        raise ValueError('A foreign-model window contains another locally recorded model.')
                    count += 1
        if not count or count != window['local_request_count']:
            raise ValueError('Foreign-model interval has incomplete or empty request evidence.')
        result.append({**window, 'closed': True, 'exclusive': True})
    return result


def observed_plan_spend(plan, current):
    """Legacy field names retain numeric account units; no FX conversion is made."""
    if not plan.get('model_budget_evidence'):
        from eval_quota import spent_usd
        return spent_usd(plan['opening_quota'], current)
    value = project(plan['model'], plan['opening_quota'], current, verified_windows(plan),
                    authorized_stop_usd=plan['observed_stop_usd'], reserve_usd=plan['reserve_usd'])
    return value['model_debit_units'] / UNITS_PER_USD


def public_accounting(plan, current):
    """Expose verified numeric debit scopes without private evidence paths."""
    from eval_quota import spent_usd

    return {
        'unit': 'numeric station balance units; not verified cash USD',
        'shared_account_debit': spent_usd(plan['opening_quota'], current),
        'model_cycle_debit': observed_plan_spend(plan, current),
        'foreign_windows_excluded': bool(plan.get('model_budget_evidence')),
        'evidence_sha256': (plan.get('model_budget_evidence') or {}).get('sha256'),
        'scope': 'Both benchmarks, diagnostics and failed attempts since the original '
                 'financial origin; not a per-benchmark invoice or a new allowance.',
    }


def attach_evidence(plan, path=None):
    result = dict(plan)
    if path:
        result['model_budget_evidence'] = evidence_reference(path)
    if result.get('model_budget_evidence'):
        verified_windows(result)
        result['accounting_unit_note'] = 'Legacy *_usd fields are numeric station balance units; no cash-currency or FX claim.'
    return result
