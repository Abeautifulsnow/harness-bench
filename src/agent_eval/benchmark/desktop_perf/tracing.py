"""Long-task extraction from Chrome trace events (CDP ``Tracing.dataCollected``).

实测形态（2026-12-23，Si-Octo dev 实例抓 6s，2068 条事件里 1348 条是 ``RunTask``）：

    {"name": "RunTask", "ph": "X", "dur": 65802, "tdur": 13758, "ts": 526649256878}

``dur`` 是**微秒**。``RunTask`` 在同一线程上是**嵌套**的（一个长任务里包含多个子任务），
所以不能直接 ``sum(dur)``——那会把同一段时间重复计几次，jank 总量凭空放大。
这里只保留顶层区间：被前一个（更长的）区间包住的事件丢弃。
"""

from __future__ import annotations

from collections.abc import Sequence

LONG_TASK_THRESHOLD_US = 50_000.0
_THREAD_KEYS = ("pid", "tid")


def _numeric(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _same_thread(left: dict, right: dict) -> bool:
    return all(left.get(key) == right.get(key) for key in _THREAD_KEYS)


def top_level_long_tasks(
    events: Sequence[dict], threshold_us: float = LONG_TASK_THRESHOLD_US
) -> list[dict]:
    """Outermost ``RunTask`` spans at or above the threshold, ordered by start time."""
    tasks: list[dict] = []
    for event in events:
        if event.get("name") != "RunTask" or event.get("ph") != "X":
            continue
        start = _numeric(event.get("ts"))
        duration = _numeric(event.get("dur"))
        if start is None or duration is None or duration < threshold_us:
            continue
        tasks.append(
            {
                "ts": start,
                "dur": duration,
                "pid": event.get("pid"),
                "tid": event.get("tid"),
            }
        )
    tasks.sort(key=lambda item: (item["pid"] or 0, item["tid"] or 0, item["ts"]))

    outermost: list[dict] = []
    for task in tasks:
        if outermost and _same_thread(outermost[-1], task):
            previous = outermost[-1]
            if task["ts"] < previous["ts"] + previous["dur"]:
                # 包在上一个区间里（RunTask 的嵌套子任务），重复计数会放大 jank 总量。
                continue
        outermost.append(task)
    return outermost


def long_task_durations_ms(
    events: Sequence[dict], threshold_us: float = LONG_TASK_THRESHOLD_US
) -> list[float]:
    return [task["dur"] / 1000.0 for task in top_level_long_tasks(events, threshold_us)]
