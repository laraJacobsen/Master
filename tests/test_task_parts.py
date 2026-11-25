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
