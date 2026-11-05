"""Credit grants are not negative spending."""


def spent_usd(opening, current):
    if 'total_used' in opening and 'total_used' in current:
        units = current['total_used'] - opening['total_used']
        if units < 0:
            raise ValueError('Usage counter reset; explicit billing reconciliation required.')
        return units / 500000
    if opening.get('total_granted') != current.get('total_granted'):
        raise ValueError('Credit grant changed without cumulative usage counters.')
    return max(0, opening['total_available'] - current['total_available']) / 500000
