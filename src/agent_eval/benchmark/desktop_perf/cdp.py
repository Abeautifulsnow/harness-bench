"""CDP（Chrome DevTools Protocol）接入：连上桌面端 SUT 的渲染进程取原始 tracing。

为什么必须有它：8 个场景里有 6 个靠 ``cdp_tracing`` / ``cdp_performance``，这些量主进程
日志里没有。本模块只负责**连接与原始数据**；聚合与判定在 metrics/thresholds 层。

两个实测约束：
- Electron 的页面 target 在启动后一段时间才出现，必须轮询 ``/json/list``，不能一次请求定生死；
- ``Tracing.dataCollected`` 会分多批下发，只有收到 ``Tracing.tracingComplete`` 才算收完
  （提前退出会得到半份 trace，而半份 trace 的结论是「没卡过」）。
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
from websockets.asyncio.client import connect

TRACE_CATEGORIES = "devtools.timeline,v8,blink.user_timing,disabled-by-default-devtools.timeline"
_MAX_MESSAGE_BYTES = 128 * 1024 * 1024


def discover_page_target(port: int, *, timeout_s: float = 20.0) -> str:
    """Return the page target's ``webSocketDebuggerUrl``; poll until it shows up."""
    url = f"http://127.0.0.1:{port}/json/list"
    deadline = time.monotonic() + timeout_s
    last_error = "no page target"
    while time.monotonic() < deadline:
        try:
            targets = httpx.get(url, timeout=2.0).json()
        except (httpx.HTTPError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.5)
            continue
        for target in targets if isinstance(targets, list) else []:
            if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                return str(target["webSocketDebuggerUrl"])
        last_error = "page target has no webSocketDebuggerUrl yet"
        time.sleep(0.5)
    raise RuntimeError(f"no CDP page target on port {port} within {timeout_s}s: {last_error}")


async def _send(ws, message_id: int, method: str, params: dict | None = None) -> None:
    await ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))


async def collect_trace(ws_url: str, duration_s: float) -> list[dict]:
    """Record Chrome trace events for ``duration_s`` and return them all."""
    events: list[dict] = []
    async with connect(ws_url, max_size=_MAX_MESSAGE_BYTES) as ws:
        await _send(
            ws,
            1,
            "Tracing.start",
            {"categories": TRACE_CATEGORIES, "transferMode": "ReportEvents"},
        )
        await asyncio.sleep(duration_s)
        await _send(ws, 2, "Tracing.end")
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
            message = json.loads(raw)
            method = message.get("method")
            if method == "Tracing.dataCollected":
                events.extend(message.get("params", {}).get("value", []))
            elif method == "Tracing.tracingComplete":
                # 分批发完的标志；提前 break 会拿到半份 trace，结论会指向「没卡过」。
                break
    return events


def collect_trace_sync(ws_url: str, duration_s: float) -> list[dict]:
    """Blocking wrapper for scripts and the runner."""
    return asyncio.run(collect_trace(ws_url, duration_s))
