"""Manual, zero-provider replay of immutable fault files through real Excel.

Run with PYTHONPATH pointing at this release's src. The manifest supplies local
source paths/hashes, never model credentials. Outputs must use a new directory.
Captured error injection is labelled separately from actual error reproduction.
"""
import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import zipfile
from xml.etree import ElementTree as ET
from unittest.mock import patch

from openpyxl import load_workbook

from tableflow.processing.runtime import excel_recalculation as xl
from tableflow.processing.runtime.ooxml_preflight import stage_public_input


def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def cell_facts(path):
    book=load_workbook(path,read_only=False,data_only=False,keep_links=True)
    formulas,constants={},{}
    try:
        for sheet in book:
            # Avoid materializing a huge rectangle from one styled XFD cell.
            for cell in sheet._cells.values():
                key=sheet.title+'!'+cell.coordinate
                if cell.data_type=='f':
                    value=cell.value
                    formulas[key]=value if isinstance(value,str) else vars(value)
                elif cell.value is not None:constants[key]=cell.value
        return formulas,constants,book.epoch.isoformat()
    finally:book.close()


def caches(path):
    formula_count=cached=errors=0
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.startswith('xl/worksheets/') or not name.endswith('.xml'):continue
            with archive.open(name) as stream:
                for _,node in ET.iterparse(stream,events=('end',)):
                    if node.tag.rsplit('}',1)[-1]!='c':continue
                    children={x.tag.rsplit('}',1)[-1]:x for x in node}
                    if 'f' in children:
                        formula_count+=1
                        if 'v' in children and (children['v'].text not in ('',None) or node.get('t')=='str'):cached+=1
                        if node.get('t')=='e':errors+=1
                    node.clear()
    return {'formula_count':formula_count,'cached_formula_count':cached,'formula_error_caches':errors}


def constants_equal(before,after):
    if before.keys()!=after.keys():return False
    for key,value in before.items():
        other=after[key]
        if type(value) in (int,float) and type(other) in (int,float):
            # Excel stores 15 significant decimal digits; disclose tolerance.
            if not math.isclose(value,other,rel_tol=5e-14,abs_tol=1e-12):return False
        elif value!=other:return False
    return True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest',required=True,type=Path)
    parser.add_argument('--output-dir',required=True,type=Path)
    parser.add_argument('--timeout',type=int,default=180)
    parser.add_argument('--queue-timeout',type=int,default=720)
    parser.add_argument('--task-reuse',action='store_true')
    parser.add_argument('--repeat',type=int,default=1)
    args=parser.parse_args()
    if not 1<=args.repeat<=3:parser.error('--repeat must be1..3')
    args.output_dir.mkdir(parents=True,exist_ok=False)
    os.environ['DF_PROCESSING_ALLOW_PAID']='0'
    manifest=json.loads(args.manifest.read_text(encoding='utf8'))
    report={'at':datetime.now(timezone.utc).isoformat(),'runtime_file':xl.__file__,
        'provider_requests_attempted':0,'cases':[],
        'scope':'Infrastructure replay only; no answer generation, task scoring, or checkpoint mutation',
        'constant_numeric_tolerance':{'relative':5e-14,'absolute':1e-12}}
    def no_provider(*a,**kw):
        report['provider_requests_attempted']+=1
        raise AssertionError('Provider/network requests forbidden in infrastructure replay')
    import requests
    with patch.object(requests.Session,'send',no_provider):
        for case in manifest['cases']:
            source=Path(case['source']).resolve()
            if digest(source)!=case['source_sha256']:raise ValueError('Fault fixture hash changed')
            directory=args.output_dir/case['id'];directory.mkdir()
            target=directory/source.name
            preflight=stage_public_input(source,target)
            before=cell_facts(target);policy=xl._saved_calculation_policy(target)
            real_worker=xl._run_recalculation_batch_worker
            calls=[]
            def replay_worker(paths,executable,**kwargs):
                calls.append({'paths':[str(p) for p in paths],
                    'method':kwargs['calculation_method'],'timeout':kwargs['per_workbook_timeout_sec']})
                if len(calls)==1 and case.get('inject_recovery_kind'):
                    # Simulate an interrupted Save on this private copy, then
                    # prove recovery restores it before running real Excel.
                    paths[0].write_bytes(b'interrupted private Save fault injection')
                    return {'ok':False,'items':[{'file':paths[0].name,'ok':False,
                        'error':case['captured_error'],'recovery_kind':case['inject_recovery_kind'],
                        'elapsed_seconds':31 if case['inject_recovery_kind'].startswith('automatic') else 1}],
                        'failures':[],'cleanup':{'confirmed':True},'queue_wait_seconds':0}
                return real_worker(paths,executable,**kwargs)
            repetitions=[];host=None
            with contextlib.ExitStack() as stack:
                if args.task_reuse:
                    host=xl.TaskExcelHost(directory/'excel-host');stack.callback(host.close)
                with patch.object(xl,'_run_recalculation_batch_worker',replay_worker):
                    for _ in range(args.repeat):
                        result=xl.recalculate_workbook_copies([target],timeout_sec=args.timeout,queue_timeout_sec=args.queue_timeout,
                            **({'task_excel_host':host.ensure(args.timeout)} if host is not None else {}))
                        repetitions.append(result)
            after=cell_facts(target);stats=caches(target)
            row={'id':case['id'],'source':str(source),'source_sha256':digest(source),
                'original_unchanged':digest(source)==case['source_sha256'],
                'validation_mode':'captured_error_injection_then_real_excel' if case.get('inject_recovery_kind') else 'real_excel_replay',
                'preflight':preflight,'result':result,'repetitions':repetitions,'worker_calls':calls,**stats,
                'task_reuse_requested':args.task_reuse,
                'host_cleanup_confirmed':json.loads((host.directory/'cleanup.json').read_text())['confirmed'] if host is not None else None,
                'formulas_unchanged':before[0]==after[0],
                'constants_unchanged_with_excel_precision_tolerance':constants_equal(before[1],after[1]),
                'date_system_unchanged':before[2]==after[2],
                'iteration_and_saved_calculation_policy_unchanged':policy==xl._saved_calculation_policy(target)}
            row['passed']=(all(r.get('status')=='available' for r in repetitions) and row['original_unchanged'] and
                (host is None or row['host_cleanup_confirmed']) and
                row['formulas_unchanged'] and row['constants_unchanged_with_excel_precision_tolerance'] and
                row['date_system_unchanged'] and row['iteration_and_saved_calculation_policy_unchanged'] and
                stats['formula_count']==stats['cached_formula_count'])
            report['cases'].append(row)
            (args.output_dir/'REPORT.json').write_text(json.dumps(report,ensure_ascii=True,indent=2),encoding='utf8')
            print(json.dumps({k:row[k] for k in ('id','passed','validation_mode','formula_count','cached_formula_count')}),flush=True)
    report['passed']=all(row['passed'] for row in report['cases']) and not report['provider_requests_attempted']
    (args.output_dir/'REPORT.json').write_text(json.dumps(report,ensure_ascii=True,indent=2),encoding='utf8')
    return 0 if report['passed'] else 1


if __name__=='__main__':raise SystemExit(main())
