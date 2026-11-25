"""The lecturer's live timer controls (backend/task_timer.py, store.change_timer): extend,
pause/resume, end now, the event log, and what a student who joins late or reloads
gets. Temporary DB only (tests/conftest.py)."""

import pytest
from fastapi.testclient import TestClient

from backend import main, rate_limit, store, task_timer

T0 = 1_800_000_000  # a fixed "now" for the pure functions


def q(started=T0, duration=600, paused_at=None, paused_total=0):
    return {
        "started_at": store.sqlite_ts(started) if started is not None else None,
        "duration_seconds": duration,
        "paused_at": store.sqlite_ts(paused_at) if paused_at is not None else None,
        "paused_total_s": paused_total,
    }


# --- the arithmetic -------------------------------------------------------------------


def test_remaining_counts_down_from_the_start():
    assert task_timer.seconds_remaining(q(), T0) == 600
    assert task_timer.seconds_remaining(q(), T0 + 100) == 500
    assert task_timer.seconds_remaining(q(), T0 + 900) == 0  # never negative


def test_before_the_start_the_full_duration_is_left():
    assert task_timer.seconds_remaining(q(started=None), T0 + 1000) == 600


def test_a_pause_freezes_the_countdown():
    paused = q(paused_at=T0 + 100)
    assert task_timer.seconds_remaining(paused, T0 + 100) == 500
    assert task_timer.seconds_remaining(paused, T0 + 400) == 500  # 5 minutes later, still 500
    assert task_timer.view(paused, T0 + 400)["paused"] is True
    # Resumed after 300 s: those seconds don't count.
    assert task_timer.seconds_remaining(q(paused_total=300), T0 + 500) == 400


# --- through the store and the API ----------------------------------------------------


@pytest.fixture
def live(monkeypatch):
    """A live stdout task in an open lecture, started through store.start_question()."""
    monkeypatch.setattr(rate_limit, "LIMITS", rate_limit.Limits.default())
    active = store.get_active_lecture()
    if active:
        store.end_lecture(active["id"])
    lecture = store.create_lecture("Timer tests")
    store.open_lobby(lecture["id"])
    qid = store.create_question({
        "title": "Timer task", "prompt": "Add the two numbers.", "language": "python",
        "test_cases": [{"stdin": "1 2", "expected_stdout": "3"}, {"stdin": "2 2", "expected_stdout": "4"}],
        "reference_solution": "a, b = map(int, input().split())\nprint(a + b)\n",
        "duration_seconds": 600,
    })
    store.update_question(qid, {"validated": 1})
    store.start_question(qid)
    with TestClient(main.app) as client:
        yield client, qid, lecture
    store.end_lecture(lecture["id"])


def started_epoch(qid):
    return store.epoch_of(store.get_question_row(qid)["started_at"])


def test_extend_adds_time_and_can_be_pressed_twice(live):
    _, qid, _ = live
    t = started_epoch(qid) + 100
    store.change_timer(qid, "extend", 120, now=t)
    row = store.change_timer(qid, "extend", 120, now=t + 1)
    assert row["duration_seconds"] == 840
    assert task_timer.seconds_remaining(row, t + 1) == 739


def test_extend_while_paused_keeps_the_timer_paused(live):
    _, qid, _ = live
    t = started_epoch(qid) + 100
    store.change_timer(qid, "pause", now=t)
    row = store.change_timer(qid, "extend", 60, now=t + 30)
    assert task_timer.is_paused(row)
    assert task_timer.seconds_remaining(row, t + 200) == 560  # 500 left at the pause, +60


def test_pause_and_resume(live):
    _, qid, _ = live
    t = started_epoch(qid)
    store.change_timer(qid, "pause", now=t + 100)
    with pytest.raises(store.TimerError):
        store.change_timer(qid, "pause", now=t + 110)  # already paused
    row = store.change_timer(qid, "resume", now=t + 400)
    assert not task_timer.is_paused(row) and row["paused_total_s"] == 300
    assert task_timer.seconds_remaining(row, t + 400) == 500
    assert task_timer.seconds_remaining(row, t + 450) == 450
    with pytest.raises(store.TimerError):
        store.change_timer(qid, "resume", now=t + 460)  # not paused


def test_no_changes_once_time_is_up_or_the_task_is_closed(live):
    _, qid, _ = live
    t = started_epoch(qid)
    with pytest.raises(store.TimerError, match="already up"):
        store.change_timer(qid, "extend", 120, now=t + 601)
    store.close_question(qid)
    with pytest.raises(store.TimerError, match="isn't running"):
        store.change_timer(qid, "pause", now=t + 10)


def test_extend_amount_is_checked(live):
    _, qid, _ = live
    for bad in (0, 10, 31 * 60, None):
        with pytest.raises(store.TimerError):
            store.change_timer(qid, "extend", bad)


def test_end_now_while_paused_ends_the_task(live):
    _, qid, _ = live
    t = started_epoch(qid)
    store.change_timer(qid, "pause", now=t + 100)
    row = store.change_timer(qid, "end_now", now=t + 300)
    assert not task_timer.is_paused(row)
    assert task_timer.seconds_remaining(row, t + 300) == 0
    assert row["duration_seconds"] == 100  # the running time actually used


def test_every_change_is_logged(live):
    _, qid, _ = live
    t = started_epoch(qid)
    store.change_timer(qid, "extend", 120, now=t + 10)
    store.change_timer(qid, "pause", now=t + 20)
    store.change_timer(qid, "resume", now=t + 80)
    store.change_timer(qid, "end_now", now=t + 90)
    events = store.timer_events(qid)
    assert [(e["action"], e["delta_seconds"], e["seconds_remaining"]) for e in events] == [
        ("start", None, 600),
        ("extend", 120, 710),
        ("pause", None, 700),
        ("resume", None, 700),
        ("end_now", -690, 0),
    ]
    assert events[1]["created_at"] == store.sqlite_ts(t + 10)


def test_api_extend_reaches_a_student_who_joins_late(live):
    client, qid, lecture = live
    r = client.post(f"/api/lecturer/questions/{qid}/timer", json={"action": "extend", "seconds": 120})
    assert r.status_code == 200, r.text
    assert 700 <= r.json()["seconds_remaining"] <= 720
    assert [e["action"] for e in r.json()["events"]] == ["start", "extend"]
    # A student who joins now (or reloads) reads the same server count from the poll.
    store.join_student(lecture["id"], "Late Lou")
    status = client.get("/api/lecture/status").json()["question"]
    assert status["duration_seconds"] == 720 and 700 <= status["seconds_remaining"] <= 720
    assert status["paused"] is False


def test_api_pause_shows_in_the_status_poll(live):
    client, qid, _ = live
    assert client.post(f"/api/lecturer/questions/{qid}/timer", json={"action": "pause"}).json()["paused"] is True
    assert client.get("/api/lecture/status").json()["question"]["paused"] is True
    assert client.post(f"/api/lecturer/questions/{qid}/timer", json={"action": "pause"}).status_code == 409
    assert client.post(f"/api/lecturer/questions/{qid}/timer", json={"action": "resume"}).json()["paused"] is False
    assert client.post(f"/api/lecturer/questions/{qid}/timer", json={"action": "jump"}).status_code == 422
    assert client.post("/api/lecturer/questions/nope/timer", json={"action": "pause"}).status_code == 404


def test_api_end_now_still_works_and_is_logged(live):
    client, qid, _ = live
    assert client.post(f"/api/lecturer/questions/{qid}/end_now").status_code == 200
    assert client.get("/api/lecture/status").json()["question"]["seconds_remaining"] == 0
    assert client.get(f"/api/lecturer/questions/{qid}/timer").json()["events"][-1]["action"] == "end_now"


def test_no_one_is_idle_while_paused(live):
    client, qid, lecture = live
    store.update_question(qid, {"idle_nudge_seconds": 1})
    token = store.join_student(lecture["id"], "Quiet Quinn")["token"]
    store.record_activity(qid, "Quiet Quinn", False)
    with store._lock:
        conn = store._connect()
        conn.execute("UPDATE student_activity SET first_seen_at = datetime('now', '-60 seconds') WHERE student_name = ?",
                     ("Quiet Quinn",))
        conn.commit()
        conn.close()
    client.post(f"/api/lecturer/questions/{qid}/timer", json={"action": "pause"})
    rows = {r["student_name"]: r for r in client.get(f"/api/lecturer/questions/{qid}/activity").json()}
    assert rows["Quiet Quinn"]["status"] == "active"
    beat = client.post("/api/lecture/activity", json={"question_id": qid, "edited": False},
                       headers={"X-Student-Token": token})
    assert beat.json() == {"nudge": None}
    # Resumed: idle time counts from the resume, so they aren't idle straight away.
    client.post(f"/api/lecturer/questions/{qid}/timer", json={"action": "resume"})
    rows = {r["student_name"]: r for r in client.get(f"/api/lecturer/questions/{qid}/activity").json()}
    assert rows["Quiet Quinn"]["idle_seconds"] <= 2
