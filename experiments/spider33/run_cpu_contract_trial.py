"""Explicit bounded-CPU policy shared by both metadata-fragment arms."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))


def policy():
    return {'stop_before_next_model_dispatch': True, 'automatic_retry': True,
        'retry_only': '503/new_api_error/system_cpu_overloaded/no_choices/no_usage',
        'backoff_seconds': [30, 60], 'shared_request_limit_including_errors': 20,
        'unknown_usage_stops_trial': 'except_bounded_cpu_recovery', 'unknown_usage_is_zero_cost': False}


def main():
    import run_spider2_module_trial as trial
    from accounted_cpu_recovery import install
    from cpu_overload_recovery_policy import is_cpu_overload
    import run_contract_fragments_trial as fragments
    trial.transport_failure_policy = policy

    def initialize(journal, args, source):
        journal.initialize(args.model, str(args.output), 'format_adaptive', str(source),
            stop_on_transport_error=True, defer_transport_stop_for=is_cpu_overload)

    original = trial.install_budget

    def install_budget(limit, generator, output, **kwargs):
        budget = original(limit, generator, output, **kwargs)
        if limit:
            install(budget, output)
        return budget

    trial.initialize_journal, trial.install_budget = initialize, install_budget
    fragments.main()


if __name__ == '__main__':
    main()
