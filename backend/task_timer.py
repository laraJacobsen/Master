"""The live task's timer: how much time is left, and the lecturer's changes to it.

The server is the source of truth. A question row carries:

  started_at       when it went live (UTC "YYYY-MM-DD HH:MM:SS")
  duration_seconds the running time it gets; "+2 min" adds to it, "End task now"
                   shortens it to the time already used
  paused_at        set while the timer is paused (NULL when running)
  paused_total_s   seconds spent paused in earlier, finished pauses

Running time used = (now - started_at) - paused_total_s - (now - paused_at, if paused),
and time left = duration_seconds - used. Clients only display what the status poll
reports (seconds_remaining, paused), so a student who joins late or reloads gets the
same time as everyone else.

Every change is logged in timer_events (store.log_timer_event) for the thesis.
"""

from __future__ import annotations

from datetime import datetime, timezone

# What "+N" may add in one press, and the most a task can run in total.
MIN_EXTEND_SECONDS = 30
MAX_EXTEND_SECONDS = 30 * 60
MAX_DURATION_SECONDS = 4 * 60 * 60

ACTIONS = ("start", "extend", "pause", "resume", "end_now")


def _epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def seconds_used(question: dict, now: float) -> float:
    """Running (not paused) seconds since the question went live; 0 before it starts."""
    started = _epoch(question.get("started_at"))
    if started is None:
        return 0.0
    paused_at = _epoch(question.get("paused_at"))
    paused = (question.get("paused_total_s") or 0) + (max(0.0, now - paused_at) if paused_at is not None else 0)
    return max(0.0, now - started - paused)


def seconds_remaining(question: dict, now: float) -> int:
    """Whole seconds left (never negative). The full duration before the task starts."""
    if not question.get("started_at"):
        return int(question["duration_seconds"])
    return max(0, int(question["duration_seconds"] - seconds_used(question, now)))


def is_paused(question: dict) -> bool:
    return bool(question.get("paused_at"))


def view(question: dict, now: float) -> dict:
    """What every page gets about the timer."""
    left = seconds_remaining(question, now)
    return {
        "seconds_remaining": left,
        "duration_seconds": int(question["duration_seconds"]),
        # A paused timer that has already run out is simply over.
        "paused": is_paused(question) and left > 0,
    }
