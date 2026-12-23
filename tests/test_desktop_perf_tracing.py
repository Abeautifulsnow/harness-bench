"""LongTask extraction: nesting must not double-count, and 50ms is the floor."""

from __future__ import annotations

from agent_eval.benchmark.desktop_perf.tracing import long_task_durations_ms, top_level_long_tasks


def _task(ts: float, dur: float, pid: int = 1, tid: int = 2) -> dict:
    return {"name": "RunTask", "ph": "X", "ts": ts, "dur": dur, "pid": pid, "tid": tid}


def test_only_top_level_long_tasks_are_kept() -> None:
    """一个 120ms 的任务里套着 60ms 与 55ms 的子任务——只应计一次。"""
    events = [
        _task(1_000_000, 120_000),
        _task(1_010_000, 60_000),
        _task(1_070_000, 55_000),
    ]
    top = top_level_long_tasks(events)
    assert len(top) == 1
    assert top[0]["dur"] == 120_000


def test_adjacent_tasks_are_both_kept() -> None:
    events = [_task(1_000_000, 60_000), _task(1_060_000, 70_000)]
    assert len(top_level_long_tasks(events)) == 2


def test_short_tasks_are_filtered_at_50ms() -> None:
    events = [_task(1_000_000, 49_999), _task(2_000_000, 50_000)]
    durations = long_task_durations_ms(events)
    assert durations == [50.0]


def test_threads_are_tracked_separately() -> None:
    """两个线程的区间重叠不代表嵌套。"""
    events = [_task(1_000_000, 100_000, tid=2), _task(1_010_000, 80_000, tid=3)]
    assert len(top_level_long_tasks(events)) == 2


def test_non_runtask_and_complete_events_are_ignored() -> None:
    events = [
        {"name": "RunTask", "ph": "B", "ts": 1_000_000, "dur": 90_000, "pid": 1, "tid": 2},
        {"name": "Paint", "ph": "X", "ts": 1_000_000, "dur": 90_000, "pid": 1, "tid": 2},
        {"name": "RunTask", "ph": "X", "ts": 5_000_000, "dur": "bad", "pid": 1, "tid": 2},
    ]
    assert top_level_long_tasks(events) == []


def test_unsorted_input_is_ordered_before_nesting_check() -> None:
    events = [_task(1_070_000, 55_000), _task(1_000_000, 120_000), _task(1_010_000, 60_000)]
    top = top_level_long_tasks(events)
    assert [task["dur"] for task in top] == [120_000]
