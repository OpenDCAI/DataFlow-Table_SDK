"""Audited common-runtime deployment after a separately confirmed task drain."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess

from probe_recovered_request import live
from runtime_common import append, audit, events, now, read, write


FILES = ("runtime_common.py", "agent_job.py", "service_host.py", "run_comparison.py")
REVISION = "response_capture_r1"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_hashes(root, hashes):
    for name, expected in hashes.items():
        if digest(root / name) != expected:
            raise ValueError("Audited file changed: " + name)


def prepare(run, coordinator, network_device=None, terminal=False):
    revision = run / "runtime_revisions" / REVISION
    if revision.exists():
        raise ValueError('Fresh revision required')
    if terminal:
        if (live(coordinator) or (run / 'coordinator.lock').exists() or task_processes(run)
                or read(run / 'progress.json')['state'] != 'stopped'):
            raise ValueError('Terminal stopped coordinator and no live workers required')
    elif not live(coordinator) or int((run / 'coordinator.lock').read_text()) != coordinator:
        raise ValueError('Verified live locked coordinator required')
    if network_device is not None and not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', network_device):
        raise ValueError('Safe explicit Linux device required')
    config = read(run / "runtime.json")
    validate_hashes(run, read(run / "runtime_hashes.json"))
    source = Path(config["source_root"])
    validate_hashes(source, read(source / "freeze_hashes.json"))
    for name in ("runtime.json", "runtime_hashes.json", "progress.json", "records.jsonl",
                 *("runtime/" + name for name in FILES)):
        target = revision / "original" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(run / name, target)
    write(revision / "plan.json", {"revision": REVISION, "time_utc": now(),
        "coordinator_pid": coordinator, "reason": (
            'Trial process-local simulator network path after exact-request diagnostic' if network_device else
            'Observed exact upstream HTTP200 incomplete-generation template'),
        'started_from_terminal_stop': terminal, 'proposed_simulator_network_device': network_device,
        'network_trial_reason': 'Exact failed simulator payload returned valid actions in Windows and process-local eth3 probes; time/cache confounding remains.' if network_device else None,
        "policy": "Stop admissions by stopping only coordinator; drain live task processes under original watchdog before deployment.",
        "source_algorithms_changed": False, "valid_results_retried": False,
        "queued_work_scope": "Original fixed300 paired manifest; unchanged budgets and source snapshots",
        "replacement_sha256": {name: digest(Path(__file__).parent / name) for name in FILES},
        "original_snapshot": read(run / "progress.json")})
    print(json.dumps({"prepared": str(revision), "coordinator": coordinator,
                      "model_calls": 0, "runtime_deployed": False}))


def task_processes(run):
    escaped = str(run).replace("'", "''")
    command = ("@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object {"
        "$_.CommandLine -and $_.CommandLine.Contains('" + escaped + "') -and "
        "$_.CommandLine.Contains('agent_job.py')} | ForEach-Object { [pscustomobject]@{"
        "pid=$_.ProcessId; parent_pid=$_.ParentProcessId; command=$_.CommandLine; "
        "created_utc=$_.CreationDate.ToUniversalTime().ToString('o')}}) | ConvertTo-Json -Depth 3 -Compress")
    text = subprocess.check_output(["powershell.exe", "-NoProfile", "-Command", command],
                                   text=True, encoding="utf-8").strip()
    values = json.loads(text) if text else []
    return values if isinstance(values, list) else [values]


def snapshot_drain(run):
    revision = run / "runtime_revisions" / REVISION
    plan = read(revision / "plan.json")
    if live(plan["coordinator_pid"]):
        raise ValueError("Coordinator still admitting jobs")
    processes = task_processes(run)
    write(revision / "drain.json", {"time_utc": now(), "coordinator_stopped": True,
        "task_processes": processes, "snapshot_only_not_task_cancellation": True})
    print(json.dumps({"coordinator_stopped": True, "task_processes": processes}))


def restage(run):
    revision = run / 'runtime_revisions' / REVISION
    plan = read(revision / 'plan.json')
    if live(plan['coordinator_pid']) or (revision / 'deployment.json').exists():
        raise ValueError('Only an undeployed drained coordinator can restage diagnostic code')
    validate_hashes(run, read(run / 'runtime_hashes.json'))
    prior = revision / 'plan.before_staging_refresh.json'
    if prior.exists():
        raise ValueError('Only one explicit pre-deployment staging refresh is allowed')
    shutil.copyfile(revision / 'plan.json', prior)
    plan['replacement_sha256'] = {name: digest(Path(__file__).parent / name) for name in FILES}
    plan['staging_refresh_utc'] = now()
    plan['staging_refresh_reason'] = 'Add response-header timing and distinguish external run stop from model step exhaustion before first deployment'
    write(revision / 'plan.json', plan)
    print(json.dumps({'restaged': str(revision), 'deployed': False, 'model_calls': 0}))


def deploy(run, resolve_three_infra=False):
    revision = run / "runtime_revisions" / REVISION
    plan = read(revision / "plan.json")
    if live(plan["coordinator_pid"]) or (revision / "deployment.json").exists():
        raise ValueError("Old coordinator must be stopped; deployment is one-shot")
    drain = read(revision / "drain.json")
    if any(live(row["pid"]) for row in drain["task_processes"]):
        raise ValueError("Task process still live; never change its runtime")
    if task_processes(run):
        raise ValueError("Additional owned task process still live")
    linux_run = "/mnt/" + str(run)[0].lower() + str(run)[2:].replace("\\", "/")
    services = subprocess.check_output(["wsl.exe", "-d", "Ubuntu-24.04", "--", "ps", "-eo", "pid=,args="],
                                       text=True, encoding="utf-8")
    if any(linux_run + "/runtime/service_host.py" in line for line in services.splitlines()):
        raise ValueError("Old owned service still live; stop only these drained services before deployment")
    config = read(run / "runtime.json")
    validate_hashes(run, read(run / "runtime_hashes.json"))
    validate_hashes(Path(config["source_root"]), read(Path(config["source_root"]) / "freeze_hashes.json"))
    validate_hashes(Path(__file__).parent, plan["replacement_sha256"])
    hashes = read(run / "runtime_hashes.json")
    replacement_keys = {}
    for name in FILES:
        matches = [key for key in hashes if Path(key) == Path("runtime") / name]
        if len(matches) != 1:
            raise ValueError("Expected one existing audited runtime entry: " + name)
        replacement_keys[name] = matches[0]
    lock = run / "coordinator.lock"
    if lock.exists():
        if int(lock.read_text()) != plan['coordinator_pid']:
            raise ValueError('Coordinator lock ownership changed')
    elif not plan.get('started_from_terminal_stop'):
        raise ValueError('Coordinator lock unexpectedly missing')
    stop = run / 'dispatch-stop.json'
    stop_info = read(stop) if stop.exists() else None
    if stop_info and (not resolve_three_infra or stop_info.get('reason') != 'three_consecutive_infrastructure_failures'):
        raise ValueError('A non-maintenance/auth/quota stop cannot be bypassed by this deployment')
    existing = {str(Path(row["output"]).resolve()) for row in events(run / "records.jsonl")}
    imported = []
    for arm in ("control52", "current"):
        for folder in sorted((run / "trials" / arm).glob("*/attempt-*")):
            if str(folder.resolve()) in existing:
                continue
            if not (folder / "record.json").is_file():
                raise ValueError("Unjournaled attempt lacks a closed record: " + str(folder))
            record = read(folder / "record.json")
            if record["task_id"] != folder.parent.name or record["metadata"]["arm"] != arm:
                raise ValueError("Closed record identity mismatch")
            if (stop_info and record.get('error_class') == 'agent_failure'
                    and 'run stopped before upstream dispatch' in str(record.get('error') or '').lower()):
                record = {**record, 'error_class': 'infra_failure', 'metadata': {
                    **record['metadata'], 'classification_audit': {
                        'reason': 'Verified external run-level circuit stop, not exhaustion of the task model budget',
                        'original_record_sha256': digest(folder / 'record.json'),
                        'original_error_class': 'agent_failure', 'original_record_unchanged': True}}}
            entry = {"time_utc": now(), "arm": arm, "task_id": record["task_id"],
                "attempt": int(folder.name.split("-")[-1]), "output": str(folder), "record": record}
            append(run / "records.jsonl", entry)
            imported.append({"arm": arm, "task_id": record["task_id"], "record_sha256": digest(folder / "record.json")})
    accounting = audit(run / "trials")
    if accounting["unclosed"]:
        raise ValueError("Request starts still lack terminal receipts; preserve and investigate before deployment")
    for name in FILES:
        shutil.copyfile(Path(__file__).parent / name, run / "runtime" / name)
    revised = {**config, "capture_model_responses": True, "detect_incomplete_responses": True,
               "common_transport_revision": REVISION}
    if plan.get('proposed_simulator_network_device') is not None:
        revised['simulator_network_device'] = plan['proposed_simulator_network_device']
    write(run / "runtime.json", revised)
    for name in FILES:
        hashes[replacement_keys[name]] = digest(run / "runtime" / name)
    write(run / "runtime_hashes.json", hashes)
    if lock.exists():
        lock.unlink()
    if stop_info:
        shutil.copyfile(stop, revision / 'resolved-dispatch-stop.json')
        stop.unlink()
    write(revision / "deployment.json", {"time_utc": now(), "source_algorithms_changed": False,
        "normal_model_payloads_changed": False, "model_calls_during_deployment": 0,
        "imported_closed_attempts": imported, "closed_request_audit": accounting,
        "previous_config_sha256": digest(revision / "original/runtime.json"),
        "new_config_sha256": digest(run / "runtime.json"),
        "new_runtime_hashes": hashes,
        'resolved_circuit_stop': stop_info,
        "changed_config_fields": [key for key in revised if revised[key] != config.get(key)]})
    print(json.dumps({"deployed": str(revision), "imported_closed_attempts": imported,
                      "request_starts": accounting["starts"], "request_receipts": accounting["receipts"],
                      "unclosed": accounting["unclosed"], "model_calls": 0}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("prepare", "snapshot", "restage", "deploy"))
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--coordinator", type=int)
    parser.add_argument('--revision', default=REVISION)
    parser.add_argument('--network-device')
    parser.add_argument('--terminal', action='store_true')
    parser.add_argument('--resolve-three-infra', action='store_true')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_]{1,60}', args.revision):
        raise ValueError('Safe revision label required')
    REVISION = args.revision
    if args.mode == "prepare":
        prepare(args.run.resolve(), args.coordinator, args.network_device, args.terminal)
    elif args.mode == "snapshot":
        snapshot_drain(args.run.resolve())
    elif args.mode == 'restage':
        restage(args.run.resolve())
    else:
        deploy(args.run.resolve(), args.resolve_three_infra)
