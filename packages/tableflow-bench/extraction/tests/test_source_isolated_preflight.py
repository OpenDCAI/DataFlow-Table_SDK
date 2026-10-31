import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[4]


def test_real_constructor_selects_frozen_entry_before_experimental_factory(tmp_path):
    source = tmp_path / 'frozen'
    shutil.copytree(ROOT / 'src/tableflow/extraction', source / 'tableflow/extraction',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    program = '''
import sys
from pathlib import Path
from types import SimpleNamespace
import run_spider2_module_trial as trial
source=Path(sys.argv[1]).resolve()
seen=[]
def factory(args, selected, **kwargs):
    from worklist_calculation_context import CalculationContextWorklistGenerator
    agent=CalculationContextWorklistGenerator(model='offline', api_base=kwargs['api_base'], api_key=kwargs['api_key'],
        dbt_executable='dbt', source_root=selected, profile='enhanced', agent_mode='project_actions',
        module_input_mode='logical', module_generation_mode='contract_first')
    seen.append(agent.runtime_metadata['module_entry_file'])
trial.configured_generator=factory
trial.offline_constructor_preflight(SimpleNamespace(), source)
assert len(seen)==1
assert Path(seen[0])==source/'tableflow/extraction/extraction_entry.py'
print('frozen_entry_verified_without_http')
'''
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONPATH': os.pathsep.join(map(str, [
        ROOT / 'src', ROOT / 'packages/tableflow-bench/extraction/src',
        ROOT / 'packages/tableflow-bench/extraction/scripts', ROOT / 'experiments/spider33']))}
    result = subprocess.run([sys.executable, '-c', program, str(source)], cwd=ROOT,
        env=environment, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'frozen_entry_verified_without_http' in result.stdout
