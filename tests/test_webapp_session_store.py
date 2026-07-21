from __future__ import annotations

import asyncio

import pytest

import webapp.backend.main as main_module
from webapp.backend.main import resume_analysis
from webapp.backend.schemas import AnalysisResumeRequest, ChatResponse
from webapp.backend.session import SessionStore


def test_session_workspace_is_rehydrated_after_restart(tmp_path) -> None:
    first_process = SessionStore(root=tmp_path)
    created = first_process.create()
    uploaded = created.uploads_dir / "sample.csv"
    uploaded.write_text("id,value\n1,10\n", encoding="utf-8")

    restarted_process = SessionStore(root=tmp_path)
    restored = restarted_process.get(created.session_id)

    assert restored.session_id == created.session_id
    assert restored.work_dir == created.work_dir
    assert (restored.uploads_dir / "sample.csv").read_text(encoding="utf-8") == (
        "id,value\n1,10\n"
    )
    assert restored.runs == {}


@pytest.mark.parametrize("sid", ["../outside", "not-a-session", "", "a" * 13])
def test_invalid_session_id_is_never_resolved_from_disk(tmp_path, sid: str) -> None:
    store = SessionStore(root=tmp_path)

    with pytest.raises(KeyError):
        store.get(sid)


def test_missing_valid_session_still_raises_key_error(tmp_path) -> None:
    store = SessionStore(root=tmp_path)

    with pytest.raises(KeyError):
        store.get("0123456789ab")


def test_needs_input_resume_reuses_files_and_user_choice(monkeypatch, tmp_path) -> None:
    local_store = SessionStore(root=tmp_path)
    session = local_store.create()
    previous = local_store.new_run(session, "哪些区域生意最好？")
    previous.done = True
    previous.resume_token = "resume-secret"
    previous.resume_context = {
        "file_paths": ["uploads/listings.csv"],
        "conversation_history": [],
        "deep_thinking": False,
    }
    captured = {}

    async def fake_chat(sid, req):
        captured["sid"] = sid
        captured["request"] = req
        return ChatResponse(run_id="next-run")

    monkeypatch.setattr(main_module, "store", local_store)
    monkeypatch.setattr(main_module, "chat", fake_chat)
    response = asyncio.run(
        resume_analysis(
            session.session_id,
            previous.run_id,
            AnalysisResumeRequest(
                resume_token="resume-secret",
                option_id="reviews_proxy",
                option_label="使用评论活跃度",
            ),
        )
    )

    assert response.run_id == "next-run"
    assert captured["request"].file_paths == ["uploads/listings.csv"]
    assert "使用评论活跃度" in captured["request"].task
    assert previous.resume_token is None
