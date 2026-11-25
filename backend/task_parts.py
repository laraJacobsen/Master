"""Scaffolded tasks: a task split into ordered parts (A, B, C...), each with its own
short description, its own tests, and optionally its own hints.

Where parts are stored (questions.task_meta):

    parts:        [{"title", "description", "hints": [...] or None,
                    "tests": [selector, ...]}]   # "tests" only for test-graded tasks
    parts_unlock: "sequential" (default) | "all"

  - Test-graded tasks name their tests with selectors, matched against pytest ids
    ("tests/test_load.py::test_revenue_column"): a test name ("test_revenue_column"),
    a file ("test_load.py" or "tests/test_load.py"), or both ("test_load.py::test_x";
    class tests "test_x.py::TestC::test_y" or just "TestC"). Parametrised ids match by
    their name without the [params].
  - Stdout tasks store the part on each test case (test_cases[i]["part"], 0 = A): the
    setup page edits test cases one by one, so the part travels with the case. The
    visible example (test 0) is always part A's.

A task without `parts` is one implicit part, and everything below gives the same
answers as before parts existed.

The rules (decided with the lecturer, see the README):
  - Part complete: all its tests pass, hidden ones included (stdout: all its graded
    tests; the example isn't graded).
  - Sequential unlocking: part k+1 unlocks once a counted submission passes all of
    part k's visible tests (stdout: all of part k's graded tests, as there are no
    visible graded ones). Unlocking sticks: breaking part A later doesn't lock B again.
  - A student's progress = how many parts in a row from A they've completed (in any
    submission); the task is correct when one submission passes every part.
  - Each counted submission belongs to one part: the part the student was on when they
    submitted (sequential), or the first part it fails ("all"). Its category, hint and
    cluster come from that part's tests only, so part-A and part-B mistakes don't mix.
"""

from __future__ import annotations

import json
import posixpath
import string
from dataclasses import dataclass

UNLOCK_MODES = ("sequential", "all")
MAX_PARTS = 8
MAX_TITLE_CHARS = 80
MAX_DESCRIPTION_CHARS = 2000


def key_of(index: int) -> str:
    return string.ascii_uppercase[index]


@dataclass(frozen=True)
class Part:
    index: int
    key: str  # "A", "B", ...
    title: str | None  # None for the implicit part of a task without parts
    description: str
    hints: tuple | None  # None = the task's own hints


def has_parts(question: dict) -> bool:
    return bool((question.get("task_meta") or {}).get("parts"))


def parts_of(question: dict) -> list[Part]:
    raw = (question.get("task_meta") or {}).get("parts") or []
    if not raw:
        return [Part(0, "A", None, "", None)]
    return [Part(i, key_of(i), p.get("title"), p.get("description") or "",
                 tuple(p["hints"]) if p.get("hints") else None) for i, p in enumerate(raw)]


def unlock_mode(question: dict) -> str:
    mode = (question.get("task_meta") or {}).get("parts_unlock")
    return mode if mode in UNLOCK_MODES else "sequential"


def hint_ladder_of(question: dict, part: int) -> list | None:
    """The hints for a mistake in this part: the part's own, else the task's."""
    parts = parts_of(question)
    own = parts[part].hints if 0 <= part < len(parts) else None
    return list(own) if own else question.get("hint_ladder")


# --- which part a test belongs to ----------------------------------------------------------


def _split_id(test_id: str) -> tuple[str, list[str]]:
    """"tests/test_x.py::TestC::test_y[1]" -> ("tests/test_x.py", ["TestC", "test_y"])."""
    file, *rest = test_id.split("::")
    if rest:
        rest[-1] = rest[-1].split("[", 1)[0]
    return file, rest


def _file_matches(selector_file: str, file: str) -> bool:
    if selector_file == file:
        return True
    # "test_load.py" or "sub/test_load.py" against "tests/sub/test_load.py"
    return file.split("/", 1)[-1] == selector_file or posixpath.basename(file) == selector_file


def selector_matches(selector: str, test_id: str) -> bool:
    file, names = _split_id(test_id)
    selector = selector.strip()
    if "::" in selector:
        sel_file, sel_rest = selector.split("::", 1)
        sel_names = [n.split("[", 1)[0] for n in sel_rest.split("::")]
        return _file_matches(sel_file, file) and (sel_names == names or sel_names == names[-1:])
    if selector.endswith(".py"):
        return _file_matches(selector, file)
    return bool(names) and (selector == names[-1] or selector in names[:-1])


def part_of_test(question: dict, test_id: str) -> int:
    """The part a test-graded task's test belongs to (0 when the task has no parts, or
    -- never after validation -- no selector matches it)."""
    for i, p in enumerate((question.get("task_meta") or {}).get("parts") or []):
        if any(selector_matches(s, test_id) for s in p.get("tests") or []):
            return i
    return 0


def result_parts(question: dict, results: list) -> list[int]:
    """The part of each test result, in order."""
    if not has_parts(question):
        return [0] * len(results)
    if question.get("grading_mode") == "tests":
        return [part_of_test(question, r.get("test_id") or "") for r in results]
    # Stdout results come in test-case order.
    cases = question.get("test_cases") or []
    return [int(cases[i].get("part") or 0) if i < len(cases) else 0 for i in range(len(results))]


def _graded_flags(question: dict, results: list) -> list[bool]:
    """Which results count toward the grade: every test of a test-graded task; every
    stdout test but the example (test 0), unless it's the only one."""
    if question.get("grading_mode") == "tests" or len(results) <= 1:
        return [True] * len(results)
    return [i > 0 for i in range(len(results))]


def _visible_flags(question: dict, results: list) -> list[bool]:
    if question.get("grading_mode") == "tests":
        return [r.get("visibility") != "hidden" for r in results]
    return [False] * len(results)  # stdout: the only visible test is the ungraded example


def results_of_part(question: dict, results: list, part: int) -> list:
    """The results of one part's tests, in order. Stdout tasks keep the example (test 0)
    first when it's part A's, so the caller can still treat results[0] as the example."""
    if not has_parts(question):
        return list(results)
    return [r for r, p in zip(results, result_parts(question, results)) if p == part]


@dataclass
class PartResult:
    passed: int
    total: int  # graded tests of the part
    visible_passed: int
    visible_total: int

    @property
    def complete(self) -> bool:
        return self.total > 0 and self.passed == self.total

    def unlocks_next(self, grading_mode: str) -> bool:
        if grading_mode == "tests" and self.visible_total > 0:
            return self.visible_passed == self.visible_total
        return self.complete


def part_results(question: dict, results: list) -> list[PartResult]:
    """Per part: graded tests passed/total and visible tests passed/total, for one run.
    An empty run (rejected before running) passes nothing."""
    n = len(parts_of(question))
    out = [PartResult(0, 0, 0, 0) for _ in range(n)]
    if not results:
        return out
    graded = _graded_flags(question, results)
    visible = _visible_flags(question, results)
    for r, p, g, v in zip(results, result_parts(question, results), graded, visible):
        if not 0 <= p < n:
            continue
        ok = bool(r.get("passed"))
        if g:
            out[p].total += 1
            out[p].passed += ok
        if v:
            out[p].visible_total += 1
            out[p].visible_passed += ok
    return out


# --- where a student stands -------------------------------------------------------------------


@dataclass
class StudentParts:
    count: int  # parts in the task
    unlocked: int  # parts unlocked so far (1..count)
    unlocked_at: list  # epoch seconds each part unlocked (None = from the start / not yet)
    completed: list  # per part: completed in some counted submission
    completed_at: list  # epoch seconds of that first completing submission, or None
    current: int | None  # the part they're working on; None = every part done

    @property
    def progress(self) -> int:
        """Parts completed in a row from A."""
        n = 0
        for done in self.completed:
            if not done:
                break
            n += 1
        return n

    @property
    def done(self) -> bool:
        return self.current is None


def _results_of_row(row: dict) -> list:
    raw = row.get("raw_test_results")
    if isinstance(raw, list):
        return raw
    try:
        return json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []


def _current(question: dict, unlocked: int, completed: list) -> int | None:
    if all(completed):
        return None
    if unlock_mode(question) == "all":
        return completed.index(False)
    highest = unlocked - 1
    if not completed[highest]:
        return highest
    return completed.index(False)


def student_parts(question: dict, rows: list, epoch_of=None) -> StudentParts:
    """Replays a student's counted submissions (oldest first; dicts with created_at and
    raw_test_results) into their part state."""
    n = len(parts_of(question))
    sequential = unlock_mode(question) == "sequential"
    unlocked = 1 if sequential else n
    unlocked_at = [None] * n
    completed = [False] * n
    completed_at = [None] * n
    mode = question.get("grading_mode") or "stdout"
    for row in rows:
        at = epoch_of(row["created_at"]) if epoch_of and row.get("created_at") else None
        per_part = part_results(question, _results_of_row(row))
        for i, pr in enumerate(per_part):
            if pr.complete and not completed[i]:
                completed[i], completed_at[i] = True, at
        while sequential and unlocked < n and per_part[unlocked - 1].unlocks_next(mode):
            unlocked_at[unlocked] = at
            unlocked += 1
    return StudentParts(n, unlocked, unlocked_at, completed, completed_at, _current(question, unlocked, completed))


def submission_part(question: dict, before: StudentParts, results: list) -> int:
    """The part a new counted submission belongs to (see the module docstring)."""
    if not has_parts(question):
        return 0
    if unlock_mode(question) == "all":
        per_part = part_results(question, results)
        failing = [i for i, pr in enumerate(per_part) if not pr.complete]
        if failing:
            return failing[0]
        return before.current if before.current is not None else before.count - 1
    return before.current if before.current is not None else before.unlocked - 1


def student_view(question: dict, state: StudentParts) -> dict | None:
    """The student's own part list, or None for a task without parts."""
    if not has_parts(question):
        return None
    parts = []
    for p in parts_of(question):
        unlocked = p.index < state.unlocked
        parts.append({
            "key": p.key,
            "title": p.title,
            "description": p.description if unlocked else None,
            "unlocked": unlocked,
            "completed": state.completed[p.index],
        })
    return {"parts": parts, "unlock": unlock_mode(question), "current": state.current,
            "progress": state.progress, "done": state.done}
