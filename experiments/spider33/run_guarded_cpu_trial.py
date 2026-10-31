"""Common explicit materialization budget plus the accounted CPU transport."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))

BUDGET = {'maximum_rows': 1_000_000, 'maximum_bytes': 512 * 1024 ** 2, 'timeout_seconds': 90}


def policy():
    # The CPU trial resolves this function dynamically; retain its old policy
    # before installing this wrapper to avoid recursive lookup.
    return {**_cpu_policy(), 'quota_read_retry_seconds': [60, 120],
            'quota_read_failure': 'pause_new_dispatch_preserve_local_work_during_backoff'}


from run_cpu_contract_trial import policy as _cpu_policy


def main():
    import run_spider2_module_trial as trial
    import run_cpu_contract_trial as cpu
    original = trial.configured_generator

    def generator(*args, **kwargs):
        agent = original(*args, **kwargs)
        run = agent.run

        def bounded_run(task, *, workspace):
            from tableflow.extraction.core.execution_budget import native_execution_budget
            agent.runtime_metadata['native_execution_budget'] = dict(BUDGET)
            with native_execution_budget(**BUDGET):
                return run(task, workspace=workspace)

        agent.run = bounded_run
        return agent

    trial.configured_generator = generator
    trial.native_execution_policy = lambda: dict(BUDGET)
    cpu.policy = policy
    cpu.main()


if __name__ == '__main__':
    main()
