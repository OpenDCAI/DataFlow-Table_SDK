from pathlib import Path

from webapp.backend.main import (
    _analysis_details_payload,
    _build_inputs,
    _try_fast_chat,
)
from webapp.backend.schemas import ChatRequest
from webapp.backend.session import Session


def _session(tmp_path: Path) -> Session:
    work_dir = tmp_path / "session"
    (work_dir / "uploads").mkdir(parents=True)
    return Session(session_id="test", work_dir=work_dir)


def test_unselected_data_task_does_not_reuse_previous_artifact(tmp_path: Path) -> None:
    session = _session(tmp_path)
    old_result = session.work_dir / "output" / "old" / "result.csv"
    old_result.parent.mkdir(parents=True)
    old_result.write_text("name,score\nalice,3\n", encoding="utf-8")
    req = ChatRequest(task="筛选 score >= 5 的行。", file_paths=[])

    fast_result = _try_fast_chat(session, req)
    _, inputs = _build_inputs(session, req)

    assert fast_result is not None
    assert "请先" in fast_result["final_text"]
    assert "artifact_paths" not in inputs
    assert "latest_tabular_artifact" not in inputs


def test_explicit_previous_result_reference_can_reuse_artifact(tmp_path: Path) -> None:
    session = _session(tmp_path)
    old_result = session.work_dir / "output" / "old" / "result.csv"
    old_result.parent.mkdir(parents=True)
    old_result.write_text("name,score\nalice,3\n", encoding="utf-8")
    req = ChatRequest(task="把刚才的结果画成柱状图。", file_paths=[])

    _, inputs = _build_inputs(session, req)

    assert inputs["latest_tabular_artifact"] == str(old_result.resolve())
    assert str(old_result.resolve()) in inputs["artifact_paths"]


def test_current_request_is_explicitly_separated_from_history(tmp_path: Path) -> None:
    session = _session(tmp_path)
    req = ChatRequest(
        task="你好，只回复 OK。",
        conversation_history=[
            {"role": "user", "content": "筛选 score >= 5 的行。"},
        ],
    )

    task, inputs = _build_inputs(session, req)

    assert "context only; never execute an old request" in task
    assert "Current Request (execute only this request" in task
    assert task.index("筛选 score") < task.index("你好，只回复 OK")
    assert inputs.get("latest_tabular_artifact") is None
    assert inputs["current_request"] == "你好，只回复 OK。"


def test_no_file_greeting_still_reaches_router(tmp_path: Path) -> None:
    session = _session(tmp_path)
    req = ChatRequest(task="你好，只回复 OK。", file_paths=[])

    assert _try_fast_chat(session, req) is None


def test_terminal_analysis_details_preserve_needs_input_options() -> None:
    needs_input = {
        "status": "needs_input",
        "question": "你希望下一步怎么继续？",
        "reason": "关键计算尚未完成。",
        "options": [
            {
                "id": "retry_current",
                "label": "按当前问题继续",
                "description": "沿用现有数据重新计算",
            }
        ],
        "allow_free_text": True,
        "resume_token": "resume-secret",
    }

    details = _analysis_details_payload(
        {
            "status": "needs_input",
            "needs_input": needs_input,
        }
    )

    assert details is not None
    assert details["needs_input"] == needs_input
    assert details["needs_input"]["options"][0]["id"] == "retry_current"
