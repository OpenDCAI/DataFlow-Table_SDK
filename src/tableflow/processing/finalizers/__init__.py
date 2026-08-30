"""Historical semantic finalizers retained only for experiment reproduction.

The production Processing runtime exposes contract validation and bounded
evidence-based repair instead.  Task-shaped finalizers are deliberately not
re-exported as SDK capabilities; frozen experiments that need them must import
their legacy module explicitly.
"""

__all__: list[str] = []
