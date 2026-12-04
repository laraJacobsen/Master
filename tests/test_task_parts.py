"""Scaffolded task parts (backend/task_parts.py): loader validation of task.yaml's parts,
import/export, matching tests to parts, unlocking and per-part progress. Temporary DB
only (tests/conftest.py)."""

import os

import pytest

from backend import store, task_format as tf, task_import as ti, task_parts as tp
from backend.task_format import TaskFormatError

EXAMPLE = os.path.join(os.path.dirname(__file__), "fixtures", "pandas-sales-summary")

BASE_YAML = """\
title: Two parts
description: Two functions.
language: python
grading: tests
editable: [solution.py]
"""
REFERENCE = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
FILES = {
    "starter/solution.py": "def a():\n    pass\n\n\ndef b():\n    pass\n",
    "reference/solution.py": REFERENCE,
    "tests/test_a.py": "from solution import a\n\n\ndef test_a_one():\n    assert a() == 1\n",
    "tests/test_b.py": "from solution import b\n\n\nclass TestB:\n    def test_b_two(self):\n        assert b() == 2\n",
    "hidden_tests/test_hidden.py": ("from solution import a, b\n\n\ndef test_a_hidden():\n    assert a() == 1\n\n\n"
                                    "def test_b_hidden():\n    assert b() == 2\n"),
}


def task(parts_yaml: str, **overrides) -> dict:
    files = {"task.yaml": BASE_YAML + parts_yaml, **FILES, **overrides}
    return {k: v.encode() for k, v in files.items() if v is not None}


TWO_PARTS = """\
parts:
  - title: Part one
    description: Write a().
    tests: [test_a.py, test_a_hidden]
  - title: Part two
    tests: [TestB, test_hidden.py::test_b_hidden]
    hints: [Return two.]
"""


def problems(raw) -> list[str]:
    with pytest.raises(TaskFormatError) as e:
        tf.parse_task(raw)
    return e.value.problems


# --- loader --------------------------------------------------------------------------------


def test_parts_load_in_order():
    spec = tf.parse_task(task(TWO_PARTS))
    assert spec.parts_unlock == "sequential"
    assert [p["title"] for p in spec.parts] == ["Part one", "Part two"]
    assert spec.parts[0]["description"] == "Write a()." and spec.parts[1]["hints"] == ["Return two."]


def test_a_task_without_parts_has_none():
    spec = tf.parse_task(task(""))
    assert spec.parts == [] and spec.parts_unlock == "sequential"


def test_every_test_must_be_in_exactly_one_part():
    unassigned = problems(task(TWO_PARTS.replace(", test_hidden.py::test_b_hidden", "")))
    assert any("test_hidden.py::test_b_hidden: not in any part" in p for p in unassigned)
    twice = problems(task(TWO_PARTS.replace("[test_a.py, test_a_hidden]", "[test_a.py, test_hidden.py]")))
    assert any("test_b_hidden: in parts A and B" in p for p in twice)


def test_unknown_test_names_are_reported():
    ps = problems(task(TWO_PARTS.replace("test_a_hidden]", "test_a_hidden, test_typo]")))
    assert any("part A lists 'test_typo', which matches no test" in p for p in ps)


def test_sequential_parts_need_a_visible_test_to_unlock_the_next():
    yaml = """\
parts:
  - title: Only hidden
    tests: [test_a_hidden]
  - title: The rest
    tests: [test_a.py, TestB, test_b_hidden]
"""
    assert any("part A has no visible test" in p for p in problems(task(yaml)))
    spec = tf.parse_task(task("parts_unlock: all\n" + yaml))
    assert spec.parts_unlock == "all"


def test_bad_part_shapes():
    assert any("parts must be a list" in p for p in problems(task("parts: {title: x}\n")))
    assert any("part A: title is required" in p for p in problems(task("parts:\n  - tests: [test_a.py]\n")))
    assert any("part A: tests must be a non-empty list" in p
               for p in problems(task("parts:\n  - title: x\n    tests: []\n")))
    assert any("unknown key(s) colour" in p
               for p in problems(task(TWO_PARTS.replace("  - title: Part one\n", "  - title: Part one\n    colour: red\n"))))
    many = "parts:\n" + "".join(f"  - title: P{i}\n    tests: [test_a.py]\n" for i in range(9))
    assert any("at most 8 parts" in p for p in problems(task(many)))


def test_parts_unlock_is_checked():
    assert any("parts_unlock only applies" in p for p in problems(task("parts_unlock: all\n")))
    assert any("parts_unlock must be one of" in p for p in problems(task("parts_unlock: random\n" + TWO_PARTS)))


STDOUT_FILES = {
    "task.yaml": "title: Sum\ndescription: Sum the numbers.\nlanguage: python\ngrading: stdout\n",
    "reference/solution.py": "print(sum(map(int, input().split())))\n",
    "tests/example/stdin.txt": "1 2 3\n",
    "tests/example/expected_stdout.txt": "6\n",
    "hidden_tests/one/stdin.txt": "5\n",
    "hidden_tests/one/expected_stdout.txt": "5\n",
    "hidden_tests/two/stdin.txt": "2 2\n",
    "hidden_tests/two/expected_stdout.txt": "4\n",
}


def stdout_task(parts_yaml: str) -> dict:
    files = {**STDOUT_FILES, "task.yaml": STDOUT_FILES["task.yaml"] + parts_yaml}
    return {k: v.encode() for k, v in files.items()}


STDOUT_PARTS = """\
parts:
  - title: One number
    tests: [example, one]
  - title: Several numbers
    description: Now several numbers on one line, e.g. 2 2 gives 4.
    tests: [two]
"""


def test_stdout_parts_name_test_folders():
    spec = tf.parse_task(stdout_task(STDOUT_PARTS))
    assert [(c.name, c.part) for c in spec.stdout_cases] == [("example", 0), ("one", 0), ("two", 1)]


def test_stdout_example_belongs_to_part_a_and_every_part_needs_a_hidden_test():
    ps = problems(stdout_task(STDOUT_PARTS.replace("[example, one]", "[one]").replace("[two]", "[example, two]")))
    assert any("tests/example/: the example students see belongs to part A" in p for p in ps)
    ps = problems(stdout_task(STDOUT_PARTS.replace("[example, one]", "[example]").replace("[two]", "[one, two]")))
    assert any("part A has no hidden test" in p for p in ps)


def test_example_task_has_two_parts_and_round_trips():
    spec = tf.load_task_dir(EXAMPLE)
    assert [p["tests"] for p in spec.parts] == [["test_load.py", "test_load_hidden.py"],
                                               ["test_region.py", "test_region_hidden.py"]]
    fields = ti.question_fields(spec)
    assert fields["task_meta"]["parts"][1]["tests"] == ["test_region.py", "test_region_hidden.py"]
    qid = store.create_question(fields)
    row = store.get_question_row(qid)
    store.delete_question(qid)
    assert ti.spec_of_question(row) == spec
    assert tf.load_task_zip(tf.to_zip(ti.spec_of_question(row))) == spec


def test_stdout_parts_round_trip_through_the_question_row():
    spec = tf.parse_task(stdout_task(STDOUT_PARTS))
    fields = ti.question_fields(spec)
    assert [c.get("part") for c in fields["test_cases"]] == [0, 0, 1]
    assert "tests" not in fields["task_meta"]["parts"][0]  # the part travels with each case
    qid = store.create_question(fields)
    row = store.get_question_row(qid)
    store.delete_question(qid)
    back = ti.spec_of_question(row)
    assert back.parts == spec.parts and [c.part for c in back.stdout_cases] == [0, 0, 1]
    again = tf.parse_task({k: v.encode() for k, v in tf.to_folder_files(back).items()})
    assert again.parts == spec.parts and again.stdout_cases == back.stdout_cases


# --- matching tests to parts -------------------------------------------------------------------


@pytest.mark.parametrize("selector, test_id, match", [
    ("test_x", "tests/test_a.py::test_x", True),
    ("test_x", "tests/test_a.py::test_x[1-2]", True),
    ("test_x", "tests/test_a.py::test_xy", False),
    ("test_a.py", "tests/test_a.py::test_x", True),
    ("tests/test_a.py", "tests/test_a.py::test_x", True),
    ("test_a.py", "hidden_tests/test_a.py::test_x", True),
    ("test_b.py", "tests/test_a.py::test_x", False),
    ("test_a.py::test_x", "tests/test_a.py::test_x", True),
    ("test_a.py::test_y", "tests/test_a.py::test_x", False),
    ("TestC", "tests/test_a.py::TestC::test_x", True),
    ("test_a.py::TestC::test_x", "tests/test_a.py::TestC::test_x", True),
    ("sub/test_a.py", "tests/sub/test_a.py::test_x", True),
])
def test_selectors(selector, test_id, match):
    assert tp.selector_matches(selector, test_id) is match


# --- unlocking and progress (pure) -------------------------------------------------------------

A_VIS, A_HID = "tests/test_load.py::test_revenue_column", "hidden_tests/test_load_hidden.py::test_missing_units_count_as_zero"
B_VIS, B_HID = "tests/test_region.py::test_largest_region_first", "hidden_tests/test_region_hidden.py::test_uses_the_dataframe_it_is_given"
ALL_IDS = (A_VIS, B_VIS, A_HID, B_HID)
PARTS_META = {"parts": [{"title": "Load", "tests": ["test_load.py", "test_load_hidden.py"]},
                        {"title": "Region", "tests": ["test_region.py", "test_region_hidden.py"]}]}


def pytest_question(unlock="sequential", parts=True):
    meta = {**PARTS_META, "parts_unlock": unlock} if parts else {}
    return {"grading_mode": "tests", "task_meta": meta, "hint_ladder": ["task hint"]}


def run(*passing):
    return [{"test_id": t, "visibility": "hidden" if t.startswith("hidden") else "visible", "passed": t in passing}
            for t in ALL_IDS]


def rows(*runs):
    return [{"created_at": store.sqlite_ts(1_800_000_000 + 10 * i), "raw_test_results": r} for i, r in enumerate(runs)]


def parts_state(question, *runs):
    return tp.student_parts(question, rows(*runs), store.epoch_of)


def test_a_task_without_parts_is_one_implicit_part():
    q = pytest_question(parts=False)
    assert [p.key for p in tp.parts_of(q)] == ["A"]
    s = parts_state(q, run(A_VIS))
    assert (s.count, s.unlocked, s.current, s.progress) == (1, 1, 0, 0)
    s = parts_state(q, run(*ALL_IDS))
    assert s.done and s.progress == 1
    assert tp.submission_part(q, s, run()) == 0


def test_part_b_unlocks_when_part_a_visible_tests_pass():
    q = pytest_question()
    s = parts_state(q)
    assert (s.unlocked, s.current) == (1, 0)
    s = parts_state(q, run(B_VIS, B_HID))  # B's tests pass but B isn't open yet
    assert s.unlocked == 1 and s.current == 0
    s = parts_state(q, run(A_VIS))  # A's visible test passes, A's hidden doesn't
    assert (s.unlocked, s.current, s.progress, s.completed) == (2, 1, 0, [False, False])
    assert s.unlocked_at == [None, 1_800_000_000.0]


def test_unlocking_sticks_when_a_later_submission_breaks_part_a():
    s = parts_state(pytest_question(), run(A_VIS), run())
    assert s.unlocked == 2 and s.current == 1


def test_progress_counts_parts_completed_in_a_row():
    q = pytest_question()
    s = parts_state(q, run(A_VIS, A_HID))
    assert (s.progress, s.current, s.completed_at[0]) == (1, 1, 1_800_000_000.0)
    s = parts_state(q, run(A_VIS, A_HID), run(*ALL_IDS))
    assert s.done and s.progress == 2
    # Part B complete but A's hidden test never passed: progress 0, back to A.
    s = parts_state(q, run(A_VIS), run(A_VIS, B_VIS, B_HID))
    assert (s.progress, s.current, s.completed) == (0, 0, [False, True])


def test_a_submission_belongs_to_the_part_the_student_was_on():
    q = pytest_question()
    assert tp.submission_part(q, parts_state(q), run(A_VIS)) == 0
    assert tp.submission_part(q, parts_state(q, run(A_VIS)), run()) == 1


def test_all_mode_opens_every_part_and_files_a_submission_under_its_first_failing_part():
    q = pytest_question("all")
    s = parts_state(q)
    assert s.unlocked == 2
    assert tp.submission_part(q, s, run(A_VIS, A_HID)) == 1
    assert tp.submission_part(q, s, run(B_VIS, B_HID)) == 0


def test_part_results_and_per_part_hints():
    q = pytest_question()
    per = tp.part_results(q, run(A_VIS, B_VIS))
    assert [(p.passed, p.total, p.visible_passed, p.visible_total) for p in per] == [(1, 2, 1, 1), (1, 2, 1, 1)]
    assert [r["test_id"] for r in tp.results_of_part(q, run(), 1)] == [B_VIS, B_HID]
    assert tp.hint_ladder_of(q, 0) == ["task hint"]  # no part hints: the task's
    q["task_meta"]["parts"][1]["hints"] = ["part B hint"]
    assert tp.hint_ladder_of(q, 1) == ["part B hint"]


def stdout_question():
    return {"grading_mode": "stdout", "task_meta": {"parts": [{"title": "One"}, {"title": "Two"}]},
            "test_cases": [{"part": 0}, {"part": 0}, {"part": 1}, {"part": 1}]}


def test_stdout_parts_grade_without_the_example_and_unlock_on_completion():
    q = stdout_question()
    passing = lambda *ok: [{"passed": i in ok} for i in range(4)]  # noqa: E731
    per = tp.part_results(q, passing(0, 1))
    assert [(p.passed, p.total) for p in per] == [(1, 1), (0, 2)]  # the example (0) isn't graded
    s = tp.student_parts(q, [{"raw_test_results": passing(0)}])
    assert s.unlocked == 1  # only the example passed: nothing graded passed
    s = tp.student_parts(q, [{"raw_test_results": passing(1)}])
    assert (s.unlocked, s.current, s.progress) == (2, 1, 1)


# --- through the API: grading, hints and what students see per part ---------------------------

from fastapi.testclient import TestClient  # noqa: E402

from backend import main, rate_limit, task_runner  # noqa: E402
from backend.task_runner import TestResult  # noqa: E402


def fake_run_tests(question, files, include_hidden=True):
    """Passes the tests whose ids the student's code lists in a "# passes:" comment."""
    code = files.get("solution.py", "")
    passing = set(code.split("# passes:", 1)[1].split()) if "# passes:" in code else set()
    short = {"AV": A_VIS, "AH": A_HID, "BV": B_VIS, "BH": B_HID}
    ok = {short[p] for p in passing}
    out = []
    for tid in (A_VIS, B_VIS, A_HID, B_HID):
        if tid.startswith("hidden") and not include_hidden:
            continue
        out.append(TestResult(id=tid, name=tid.rsplit("::", 1)[1], file=tid.split("::")[0],
                              visibility="hidden" if tid.startswith("hidden") else "visible",
                              outcome="passed" if tid in ok else "failed",
                              message="" if tid in ok else "assert 1 == 2",
                              error_type=None if tid in ok else "AssertionError"))
    return out


@pytest.fixture
def live_parts(monkeypatch):
    monkeypatch.setattr(rate_limit, "LIMITS", rate_limit.Limits.default())
    monkeypatch.setattr(task_runner, "run_tests", fake_run_tests)
    active = store.get_active_lecture()
    if active:
        store.end_lecture(active["id"])
    lecture = store.create_lecture("Parts tests")
    store.open_lobby(lecture["id"])
    fields = ti.question_fields(tf.load_task_dir(EXAMPLE))
    fields["task_meta"]["test_ids"] = [{"id": t, "visibility": "hidden" if t.startswith("hidden") else "visible"}
                                       for t in (A_VIS, B_VIS, A_HID, B_HID)]
    fields["hint_policy"] = {"free_attempts": 0, "unlock": "attempt"}
    qid = store.create_question(fields)
    store.update_question(qid, {"validated": 1})
    store.start_question(qid)
    with TestClient(main.app) as client:
        token = store.join_student(lecture["id"], "Pia")["token"]
        yield client, qid, {"X-Student-Token": token}
    store.end_lecture(lecture["id"])


def submit(client, qid, headers, passes: str, n: int):
    code = f"import pandas as pd\n\n\ndef load_sales(path='data/sales.csv'):\n    return {n}\n# passes: {passes}\n"
    r = client.post("/api/submit", json={"question_id": qid, "source_code": "", "files": {"solution.py": code}},
                    headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_parts_flow_for_one_student(live_parts):
    client, qid, h = live_parts
    status = client.get("/api/lecture/status").json()["question"]
    assert [p["key"] for p in status["parts"]] == ["A", "B"] and "description" not in status["parts"][0]
    view = client.get("/api/lecture/parts", params={"question_id": qid}, headers=h).json()["parts"]
    assert [p["unlocked"] for p in view["parts"]] == [True, False]
    assert view["parts"][0]["description"].startswith("load_sales") and view["parts"][1]["description"] is None

    first = submit(client, qid, h, "", 1)
    assert first["part"] == "A" and first["verdict"] == "incorrect"
    # Part A's own hints, and part B's tests are hidden from the student while B is locked.
    assert first["feedback"].startswith("Print df.head()")
    assert [t["name"] for t in first["test_results"]] == ["test_revenue_column"]
    assert first["hidden_tests"]["total"] == 1

    # A release now reaches part A (the part Pia is on).
    client.post(f"/api/lecturer/questions/{qid}/hint_release")
    hs = client.get("/api/lecture/hint_state", params={"question_id": qid}, headers=h).json()
    assert hs["state"]["level"] == 2 and hs["state"]["released_level"] == 1
    assert hs["hint"]["feedback"].startswith("A missing value")

    second = submit(client, qid, h, "AV AH", 2)
    assert second["part"] == "A" and second["verdict"] == "partially_correct"
    assert second["feedback"] == "Part A done. Part B is open: read its description."
    assert second["parts"]["current"] == 1 and second["parts"]["progress"] == 1
    assert second["tests_passed"] == 2 and second["tests_total"] == 4
    assert [t["part"] for t in second["test_results"]] == ["A", "B"]

    # Part B has its own ladder: attempts on A and the release before B opened don't count.
    hs = client.get("/api/lecture/hint_state", params={"question_id": qid}, headers=h).json()
    assert hs["state"]["level"] == 0 and hs["state"]["released_level"] == 0 and hs["hint"] is None
    third = submit(client, qid, h, "AV AH BV", 3)
    assert third["part"] == "B" and third["verdict"] == "partially_correct"
    assert third["feedback"].startswith("Group the DataFrame by region")  # part B's first hint

    done = submit(client, qid, h, "AV AH BV BH", 4)
    assert done["verdict"] == "correct" and done["parts"]["done"] and done["parts"]["progress"] == 2
    attempts = client.get("/api/lecture/attempts", params={"question_id": qid}, headers=h).json()
    assert [a["part"] for a in attempts] == ["B", "B", "A", "A"]


def test_workspace_marks_each_test_file_with_its_part(live_parts):
    client, qid, _ = live_parts
    files = client.get(f"/api/lecture/questions/{qid}/workspace").json()["files"]
    assert {f["path"]: f.get("parts") for f in files if f["kind"] == "test"} == {
        "tests/test_load.py": ["A"], "tests/test_region.py": ["B"]}
