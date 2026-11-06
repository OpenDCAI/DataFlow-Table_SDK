"""Pure accounting projection for sequential model windows on one prepaid key.

This module neither authorizes a window nor changes a live financial guard.
Callers must establish exclusive ownership and retain source snapshots before
using any foreign-model interval. Unknown receipt usage is not subtracted from
its account movement. Model inference, result selection and retries are untouched.
"""

from decimal import Decimal, InvalidOperation

UNITS_PER_USD = 500000


def counter(snapshot):
    used = snapshot.get('total_used')
    if type(used) is not int or used < 0:
        raise ValueError('Nonnegative cumulative usage counters are required.')
    return used


def usd_units(value):
    if type(value) not in (int, float, str, Decimal):
        raise ValueError('An explicit finite nonnegative USD amount is required.')
    try:
        amount = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError('An explicit finite nonnegative USD amount is required.') from error
    if not amount.is_finite() or amount < 0:
        raise ValueError('An explicit finite nonnegative USD amount is required.')
    units = amount * UNITS_PER_USD
    if units != units.to_integral_value():
        raise ValueError('The USD amount must be representable in account units.')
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
