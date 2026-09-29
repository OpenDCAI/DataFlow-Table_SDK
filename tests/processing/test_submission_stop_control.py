import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tableflow.processing.tools.processing_tools import _stop_after_explicit_submission


@pytest.mark.parametrize("event", [None, {}, {"status":"rejected"}, {"status":"consumed"}])
def test_no_interruption_without_valid_pending_submission(event):
    callback=AsyncMock()
    session=SimpleNamespace(pending_submission=lambda:event,_on_explicit_submission=callback)
    asyncio.run(_stop_after_explicit_submission(session))
    assert callback.await_count==0


def test_standalone_tool_session_needs_no_controller():
    session=SimpleNamespace(pending_submission=lambda:{"status":"ready"})
    asyncio.run(_stop_after_explicit_submission(session))
    asyncio.run(_stop_after_explicit_submission(None))


def test_interrupt_after_durable_submission_only():
    callback=AsyncMock()
    event={"status":"ready","candidate_id":"candidate_1"}
    session=SimpleNamespace(pending_submission=lambda:event,_on_explicit_submission=callback)
    asyncio.run(_stop_after_explicit_submission(session))
    assert callback.await_count==1
    assert event=={"status":"ready","candidate_id":"candidate_1"}
    assert session._submission_stop_result['status']=='interrupted_before_tool_return'


def test_control_failure_preserves_submission_and_records_fallback(caplog):
    callback=AsyncMock(side_effect=RuntimeError('synthetic transport error'))
    event={"status":"ready","candidate_id":"candidate_1"}
    session=SimpleNamespace(pending_submission=lambda:event,_on_explicit_submission=callback)
    asyncio.run(_stop_after_explicit_submission(session))
    assert event['status']=='ready'
    assert session._submission_stop_result=={'status':'drain_fallback','exception_type':'RuntimeError'}
    assert 'existing drain boundary' in caplog.text
