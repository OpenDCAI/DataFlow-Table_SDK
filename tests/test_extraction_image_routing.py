import asyncio
import json

from tableflow.extraction.tools import core_tools
from tableflow.extraction.tools.core_tools import (
    CoreToolContext,
    build_core_mcp_server,
)


def _payload(response):
    return json.loads(response["content"][0]["text"])


def _image_context(path, *, required_columns=()):
    return CoreToolContext(
        question="Extract information from this image.",
        datasource_specs=[
            {
                "name": "image_input",
                "type": "image",
                "connection_config": {
                    "file_path": str(path),
                },
            }
        ],
        required_columns=list(required_columns),
    )


def _captured_server(monkeypatch, context, tool_name):
    monkeypatch.setattr(
        core_tools,
        "create_sdk_mcp_server",
        lambda **kwargs: kwargs,
    )
    server = build_core_mcp_server(context, {tool_name})
    return server["tools"][0]


def test_describe_image_registers_structured_result(
    tmp_path,
    monkeypatch,
):
    path = tmp_path / "chart.png"
    path.write_bytes(b"not-decoded-by-this-test")
    context = _image_context(path, required_columns=("finding",))
    monkeypatch.setattr(
        core_tools,
        "_describe_image",
        lambda *_args, **_kwargs: "Sales peak in June.",
    )
    tool = _captured_server(monkeypatch, context, "describe_image")

    response = asyncio.run(tool.handler({"path": str(path)}))
    payload = _payload(response)

    assert response.get("isError") is not True
    assert payload["result_registered"] is True
    assert context.last_success == {
        "sql": "-- described image: chart.png",
        "data": [{"finding": "Sales peak in June."}],
        "columns": ["finding"],
        "row_count": 1,
    }


def test_table_marker_requires_table_extraction(
    tmp_path,
    monkeypatch,
):
    path = tmp_path / "table.png"
    path.write_bytes(b"not-decoded-by-this-test")
    context = _image_context(path)
    monkeypatch.setattr(
        core_tools,
        "_describe_image",
        lambda *_args, **_kwargs: "TABLE_IMAGE",
    )
    tool = _captured_server(monkeypatch, context, "describe_image")

    response = asyncio.run(tool.handler({"path": str(path)}))
    payload = _payload(response)

    assert payload["result_registered"] is False
    assert payload["next_action"] == "call extract_image_table"
    assert context.last_success is None


def test_extract_image_table_registers_grid_result(
    tmp_path,
    monkeypatch,
):
    path = tmp_path / "scan.png"
    path.write_bytes(b"not-decoded-by-this-test")
    context = _image_context(path)
    table = {
        "title": "Scores",
        "n_rows": 3,
        "n_cols": 2,
        "cells": [
            {
                "row": 0,
                "col": 0,
                "text": "name",
                "rowspan": 1,
                "colspan": 1,
            },
            {
                "row": 0,
                "col": 1,
                "text": "score",
                "rowspan": 1,
                "colspan": 1,
            },
            {
                "row": 1,
                "col": 0,
                "text": "alice",
                "rowspan": 1,
                "colspan": 1,
            },
            {
                "row": 1,
                "col": 1,
                "text": "7",
                "rowspan": 1,
                "colspan": 1,
            },
        ],
    }
    monkeypatch.setattr(
        core_tools,
        "_extract_image_table_structured",
        lambda *_args, **_kwargs: table,
    )
    tool = _captured_server(
        monkeypatch,
        context,
        "extract_image_table",
    )

    response = asyncio.run(tool.handler({"path": str(path)}))
    payload = _payload(response)

    assert response.get("isError") is not True
    assert payload["row_count"] >= 1
    assert context.last_success["columns"] == ["name", "score"]
    assert context.last_success["row_count"] >= 1
    assert context.last_structured_table == table
