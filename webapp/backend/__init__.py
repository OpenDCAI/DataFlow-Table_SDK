"""TableFlow chat web UI — FastAPI backend.

A thin consumer of the tableflow SDK. Not part of the SDK package itself; it
calls the public ``DataFlowSystem`` entry point and streams progress derived
from the SDK's existing ``tableflow`` logger.

Run:
    uvicorn webapp.backend.main:app --host 0.0.0.0 --reload --reload-dir webapp/backend --port 8001
"""
