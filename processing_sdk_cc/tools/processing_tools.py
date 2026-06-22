"""In-process MCP tool server exposed to Claude SDK agents."""

from processing_sdk_cc.internal.runtime.tools import build_processing_mcp_server

__all__ = ["build_processing_mcp_server"]
