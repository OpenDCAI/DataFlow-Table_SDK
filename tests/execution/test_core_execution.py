"""Core execution engine tests: bounded process, file ABI, snapshot worker."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from tableflow.core.execution.bounded import (
    run_bounded,
    run_bounded_process,
)
from tableflow.core.execution.contracts import (
    ExecutionLimit,
    ProcessExecutionResult,
    invalid_snapshot_outcome,
    parse_snapshot_outcome,
)
from tableflow.core.execution.file_io import (
    collect_output_files,
    file_io_command,
    run_file_io_script,
)
from tableflow.core.execution.snapshot import run_snapshot_worker


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class TestRunBounded:
    def test_incremental_read_returns_exit_code_and_streams(self):
        code, stdout, stderr = run_bounded(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"],
            timeout=10,
            env={"PATH": os.environ.get("PATH", "")},
        )
        assert code == 3
        assert b"out" in stdout and b"err" in stderr

    def test_deadline_exceeded_raises_execution_limit(self):
        with pytest.raises(ExecutionLimit, match="deadline"):
            run_bounded(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                timeout=0.5,
                env={"PATH": os.environ.get("PATH", "")},
            )

    def test_output_limit_exceeded_raises_execution_limit(self):
        with pytest.raises(ExecutionLimit, match="output limit"):
            run_bounded(
                [sys.executable, "-c", "print('x' * 1_000_000)"],
                timeout=10,
                output_limit=65536,
                env={"PATH": os.environ.get("PATH", "")},
            )

    def test_timeout_kills_the_whole_process_tree(self, tmp_path: Path):
        pid_file = tmp_path / "pids.txt"
        child = (
            "import os, subprocess, sys, time\n"
            "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            f"open({str(pid_file)!r}, 'w').write(f'{{os.getpid()}} {{grandchild.pid}}')\n"
            "time.sleep(120)\n"
        )
        started = time.monotonic()
        result = run_bounded_process(
            [sys.executable, "-c", child],
            timeout_sec=1,
            env=dict(os.environ),
            cwd=tmp_path,
        )
        assert time.monotonic() - started < 20
        assert result.returncode == 124
        assert result.timed_out is True
        leader_pid, grandchild_pid = (int(part) for part in pid_file.read_text().split())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (
            _pid_alive(leader_pid) or _pid_alive(grandchild_pid)
        ):
            time.sleep(0.1)
        assert not _pid_alive(leader_pid)
        assert not _pid_alive(grandchild_pid)


class TestRunBoundedProcess:
    def test_successful_exit_carries_streams_and_evidence(self, tmp_path: Path):
        result = run_bounded_process(
            [sys.executable, "-c", "print('hello'); raise SystemExit(0)"],
            timeout_sec=10,
            env=dict(os.environ),
            cwd=tmp_path,
        )
        assert result.returncode == 0 and result.ok
        assert result.stdout.strip() == "hello"
        assert result.timed_out is False
        assert result.command[-1] != ""
        evidence = result.evidence
        assert evidence["process_started"] is True
        assert evidence["process_terminated"] is True
        assert evidence["timeout_kind"] is None

    def test_timeout_yields_124_with_note(self, tmp_path: Path):
        result = run_bounded_process(
            [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"],
            timeout_sec=1,
            env=dict(os.environ),
            cwd=tmp_path,
        )
        assert result.returncode == 124
        assert result.timed_out is True
        assert "started" in result.stdout
        assert "limit" in result.stderr
        assert result.evidence["timeout_kind"] == "activity"

    def test_total_wall_clock_timeout(self, tmp_path: Path):
        # The activity budget is never consumed: a wait sampler that always
        # reports a controlled wait must push the run into the total timeout.
        result = run_bounded_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout_sec=1,
            total_timeout_sec=1.5,
            env=dict(os.environ),
            cwd=tmp_path,
            wait_sampler=lambda: (True, True),
        )
        assert result.returncode == 124
        assert result.evidence["timeout_kind"] == "total"
        assert result.evidence["controlled_wait_seconds"] > 0

    def test_spawn_failure_yields_127(self, tmp_path: Path):
        result = run_bounded_process(
            ["/nonexistent/binary/xyz"],
            timeout_sec=5,
            env=dict(os.environ),
            cwd=tmp_path,
        )
        assert result.returncode == 127
        assert "Failed to start child process" in result.stderr
        assert result.evidence["process_started"] is False

    def test_capture_dir_persists_full_streams_and_bounded_tails(self, tmp_path: Path):
        capture = tmp_path / "exec"
        result = run_bounded_process(
            [sys.executable, "-c", "import sys; print('captured-out'); print('captured-err', file=sys.stderr)"],
            timeout_sec=10,
            env=dict(os.environ),
            cwd=tmp_path,
            capture_dir=capture,
        )
        assert result.stdout.strip() == "captured-out"
        assert result.stderr.strip() == "captured-err"
        assert (capture / "stdout.log").read_text().strip() == "captured-out"
        assert (capture / "stderr.log").read_text().strip() == "captured-err"
        assert result.evidence["capture_complete"] is True
        assert result.evidence["stdout_file"].endswith("stdout.log")
        assert result.evidence["truncated"] is False

    def test_capture_tail_truncates_large_streams(self, tmp_path: Path):
        result = run_bounded_process(
            [sys.executable, "-c", "print('y' * 60_000)"],
            timeout_sec=10,
            env=dict(os.environ),
            cwd=tmp_path,
            capture_dir=tmp_path / "exec",
        )
        assert len(result.stdout) <= 20_001
        assert result.evidence["truncated"] is True
        assert result.evidence["stdout_bytes"] >= 60_000


class TestSnapshotOutcome:
    def test_valid_outcome(self):
        outcome = parse_snapshot_outcome('{"ok": true, "result": {"a": 1}}')
        assert outcome["ok"] is True and outcome["result"] == {"a": 1}

    def test_ok_false_needs_no_result(self):
        outcome = parse_snapshot_outcome('{"ok": false, "error": {"type": "x"}}')
        assert outcome["ok"] is False

    def test_rejects_json_constants(self):
        with pytest.raises(ValueError):
            parse_snapshot_outcome('{"ok": true, "result": {"a": NaN}}')

    @pytest.mark.parametrize(
        "payload",
        [
            "not json",
            "[]",
            '{"ok": 1}',
            '{"ok": "true"}',
            '{"ok": true, "result": 3}',
            '{"ok": true}',
        ],
    )
    def test_rejects_invalid_shapes(self, payload):
        with pytest.raises(ValueError):
            parse_snapshot_outcome(payload)

    def test_invalid_outcome_helper_shape(self):
        outcome = invalid_snapshot_outcome(ValueError("boom"))
        assert outcome == {
            "ok": False,
            "result": None,
            "error": {"type": "invalid_output", "message": "boom"},
        }


class TestRunSnapshotWorker:
    def _worker(self, tmp_path: Path, body: str) -> str:
        script = tmp_path / "worker.py"
        script.write_text(body, encoding="utf-8")
        return str(script)

    def test_valid_outcome_round_trip(self, tmp_path: Path):
        worker = self._worker(
            tmp_path,
            "import json\nprint(json.dumps({'ok': True, 'result': {'rows': 2}}))\n",
        )
        stdout, stderr, outcome = run_snapshot_worker(
            [sys.executable, "-I", "-B", worker],
            timeout=10,
            env={"PATH": os.environ.get("PATH", "")},
            cwd=tmp_path,
        )
        assert outcome["ok"] is True and outcome["result"] == {"rows": 2}
        assert b"rows" in stdout and stderr == b""

    def test_process_exit_degrades_to_failure(self, tmp_path: Path):
        worker = self._worker(
            tmp_path,
            "import sys\nprint('boom', file=sys.stderr)\nsys.exit(2)\n",
        )
        _, stderr, outcome = run_snapshot_worker(
            [sys.executable, "-I", "-B", worker],
            timeout=10,
            env={"PATH": os.environ.get("PATH", "")},
            cwd=tmp_path,
        )
        assert outcome["ok"] is False
        assert outcome["error"]["type"] == "process_exit"
        assert "exit=2" in outcome["error"]["message"]
        assert b"boom" in stderr

    def test_invalid_output_degrades_to_invalid_output(self, tmp_path: Path):
        worker = self._worker(tmp_path, "print('garbage')\n")
        _, _, outcome = run_snapshot_worker(
            [sys.executable, "-I", "-B", worker],
            timeout=10,
            env={"PATH": os.environ.get("PATH", "")},
            cwd=tmp_path,
        )
        assert outcome["ok"] is False
        assert outcome["error"]["type"] == "invalid_output"

    def test_deadline_propagates_execution_limit(self, tmp_path: Path):
        worker = self._worker(tmp_path, "import time\ntime.sleep(30)\n")
        with pytest.raises(ExecutionLimit):
            run_snapshot_worker(
                [sys.executable, "-I", "-B", worker],
                timeout=0.5,
                env={"PATH": os.environ.get("PATH", "")},
                cwd=tmp_path,
            )


class TestFileIoContract:
    SCRIPT = (
        "import sys\n"
        "args = sys.argv[1:]\n"
        "input_paths = args[args.index('--input') + 1:args.index('--output_path_dir')]\n"
        "output_dir = args[args.index('--output_path_dir') + 1]\n"
        "with open(output_dir + '/result.csv', 'w') as fh:\n"
        "    fh.write('value\\n%d\\n' % len(input_paths))\n"
        "print('files:', len(input_paths))\n"
    )

    def test_command_assembly_directory_and_file_list(self, tmp_path: Path):
        command = file_io_command(tmp_path / "s.py", [tmp_path / "in"], tmp_path / "out")
        assert command[:3] == [sys.executable, str(tmp_path / "s.py"), "--input"]
        assert command[-2:] == ["--output_path_dir", str(tmp_path / "out")]
        legacy = file_io_command(tmp_path / "s.py", [tmp_path / "a.csv", tmp_path / "b.csv"], tmp_path / "out")
        assert legacy[3:5] == [str(tmp_path / "a.csv"), str(tmp_path / "b.csv")]

    def test_success_collects_output_files(self, tmp_path: Path):
        script = tmp_path / "solution.py"
        script.write_text(self.SCRIPT, encoding="utf-8")
        input_dir = tmp_path / "in"
        input_dir.mkdir()
        (input_dir / "data.csv").write_text("x\n1\n", encoding="utf-8")
        result = run_file_io_script(
            script,
            input_paths=[input_dir],
            output_dir=tmp_path / "out",
            timeout_sec=30,
            env=dict(os.environ),
            cwd=tmp_path,
        )
        assert result.ok
        assert [Path(p).name for p in result.output_files] == ["result.csv"]
        assert Path(result.output_files[0]).read_text() == "value\n1\n"
        assert result.stdout.strip() == "files: 1"

    def test_failure_reports_nonzero_exit_without_outputs(self, tmp_path: Path):
        script = tmp_path / "solution.py"
        script.write_text("raise ValueError('bad')\n", encoding="utf-8")
        input_dir = tmp_path / "in"
        input_dir.mkdir()
        result = run_file_io_script(
            script,
            input_paths=[input_dir],
            output_dir=tmp_path / "out",
            timeout_sec=30,
            env=dict(os.environ),
            cwd=tmp_path,
        )
        assert not result.ok and result.returncode == 1
        assert result.output_files == []
        assert "ValueError" in result.stderr

    def test_timeout_yields_124(self, tmp_path: Path):
        script = tmp_path / "solution.py"
        script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        input_dir = tmp_path / "in"
        input_dir.mkdir()
        result = run_file_io_script(
            script,
            input_paths=[input_dir],
            output_dir=tmp_path / "out",
            timeout_sec=1,
            env=dict(os.environ),
            cwd=tmp_path,
        )
        assert result.returncode == 124 and result.timed_out
        assert result.output_files == []


class TestLegacyFileListRetry:
    """The processing retry policy rides on the core file-ABI engine."""

    SCRIPT = (
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "input_paths = args[args.index('--input') + 1:args.index('--output_path_dir')]\n"
        "output_dir = args[args.index('--output_path_dir') + 1]\n"
        "first = input_paths[0]\n"
        "if os.path.isdir(first):\n"
        "    raise IsADirectoryError(21, 'Is a directory', first)\n"
        "with open(os.path.join(output_dir, 'result.csv'), 'w') as fh:\n"
        "    fh.write('recovered\\n')\n"
    )

    def test_directory_abi_failure_retries_with_file_list(self, tmp_path: Path):
        from tableflow.processing.sandbox.python_runner import run_solution_script

        script = tmp_path / "solution.py"
        script.write_text(self.SCRIPT, encoding="utf-8")
        input_dir = tmp_path / "in"
        input_dir.mkdir()
        (input_dir / "data.csv").write_text("x\n1\n", encoding="utf-8")
        result = run_solution_script(
            script_path=script,
            input_dir=input_dir,
            output_dir=tmp_path / "out",
            timeout_sec=30,
        )
        assert result.ok
        assert Path(result.output_files[0]).read_text() == "recovered\n"
        evidence = result.execution_evidence
        assert evidence["input_compatibility"]["kind"] == "legacy_file_list"
        assert evidence["input_compatibility"]["canonical_input_kind"] == "directory"
        assert "IsADirectoryError" in result.execution_event["attempts"][0].get(
            "cause_evidence", {}
        ).get("stderr_classification", "") or result.execution_event.get("attempts")


class TestProcessExecutionResult:
    def test_field_order_and_defaults(self):
        result = ProcessExecutionResult(0, "o", "e", ["cmd"], ["f"])
        assert result.ok and not result.timed_out
        assert result.workbook_operations == {} and result.execution_event == {}
        assert result.evidence == {} and result.execution_evidence == {}

    def test_to_dict_includes_ok(self):
        payload = ProcessExecutionResult(2, "", "", [], []).to_dict()
        assert payload["ok"] is False and payload["returncode"] == 2
