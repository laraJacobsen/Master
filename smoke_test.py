"""
Structural smoke test for the prototype backend.

Mocks Judge0's HTTP API (always) and IDUN's OpenAI-compatible chat-completions API
(only reached from backend/aggregation.py, for describing a shared code pattern
inside a wrong_answer sub-cluster -- see that module's docstring for the pipeline
and why this is a different, narrower risk than the lecturer discussion-point call
this project removed twice before). Both Judge0 and IDUN are reached through the
same `requests` module object regardless of which file imports it (patch() on
either module's `requests.post` patches the single shared module in sys.modules),
so fake_post below MUST dispatch on URL rather than assuming every call is a
Judge0 call -- an earlier version of this file didn't do that, and the LLM calls
were silently swallowed by the Judge0 mock's `json["source_code"]` lookup raising
and being caught by the retry loop, masking a real bug as a passing test.

IDUN_API_KEY is set below (to a fake test value) BEFORE backend.aggregation is
ever imported, since that module reads it at import time via `os.environ.get()`
into a module-level constant -- leaving it unset makes `_llm_available()` return
False, which skips the mocked call entirely and silently exercises the generic
fallback line instead. That happened here for real after the Ollama->IDUN
migration (see backend/aggregation.py's module docstring): this file's mock still
targeted Ollama's old /api/chat endpoint and shape, which the migrated code never
calls, so the discussion-point-wording assertion below was exercising nothing
real. A live IDUN call needs the NTNU network/VPN and a real key, neither of which
belongs in an offline smoke test -- a test double that matches IDUN's actual
request/response shape (chat-completions endpoint, Bearer auth, OpenAI-style
`choices[0].message.content`) is the right fix here, not a real key.

Proves the FastAPI app, SQLite store, and request/response plumbing are wired
correctly end to end, including that the sub-clustering step actually separates
differently-shaped bugs and that the narrowed IDUN call it uses never sees student names or comments.
Does NOT prove Judge0 execution or real IDUN's actual output quality; those need
a live Judge0 (see README.md) and a live IDUN endpoint.

Run: python3 smoke_test.py   (from /root/prototype)
"""

import base64
import io
import json as json_lib  # `fake_post` below has its own `json` parameter (the request body)
import os
import re
import sys
import zipfile
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ["PROTOTYPE_DB_PATH"] = "/tmp/smoke_prototype.db"
if os.path.exists(os.environ["PROTOTYPE_DB_PATH"]):
    os.remove(os.environ["PROTOTYPE_DB_PATH"])

# Must be set before `backend.aggregation` is first imported (below, via
# backend.main) -- it reads this into a module-level constant at import time.
# A fake value is correct here: this test never reaches the real IDUN endpoint,
# it only needs `_llm_available()` to return True so the mocked call path below
# actually runs instead of silently short-circuiting to the fallback line.
os.environ.setdefault("IDUN_API_KEY", "smoke-test-fake-key")
# Pinned, so an LLM_PROVIDER=ollama left in the shell doesn't change what's tested;
# the Ollama config is checked separately in _run_llm_provider_checks().
os.environ["LLM_PROVIDER"] = "idun"
# Lecturer auth off, whatever the shell has -- _run_lecturer_auth_checks turns
# it on for its own checks only.
os.environ.pop("LECTURER_PASSWORD", None)

NAME_ERROR_MARKER = "num = inpt().split()"
# Test-file programs (backend/test_files.py): fake_post sums numbers.txt from the
# attached files; the LEAK variant instead crashes with the file's content in its
# error output whenever the file is bigger than the example's (i.e. on hidden tests).
FILE_SUM_CODE = "print(sum(int(x) for x in open('numbers.txt').read().split()))"
FILE_LEAK_CODE = "# LEAK\n" + FILE_SUM_CODE
file_runs = []  # attached file names per Judge0 call, in order
output_runs = []  # zip contents of graded-output-file (multi-file) Judge0 calls
DOUBLE_MARKER = "int(input()) * 2"  # substring fake_post dispatches on
DOUBLE_MARKER_CODE = f"print({DOUBLE_MARKER})"  # reference solution for the question-setup flow test below

# Two structurally different wrong_answer bugs on the same exercise -- real code, not bare
# marker strings, so _canonicalize()/TF-IDF has something genuine to tell apart. Each
# marker is inside a comment, which _canonicalize() and _strip_comments() both drop, so it
# can't leak into the clustering signal or the Label prompt.
BUG_A_CODE = "nums = input().split()\nprint(sum(int(n) for n in nums) + 1)  # bug_a_add_one"
# Deliberately "count instead of sum" -- guaranteed wrong on every test case (unlike an
# earlier draft using product, which coincidentally equals the sum for a couple of the
# real test cases, e.g. the single-number one, giving false partial credit).
BUG_B_CODE = "nums = input().split()\nprint(len(nums))  # bug_b_count_instead_of_sum"
# One student only, for the "Raise in class" check -- a third shape, so it lands in
# its own single-student sub-cluster.
BUG_C_CODE = "nums = input().split()\nprint(sum(int(n) for n in nums) - 1)  # bug_c_subtract_one"
# The same wrong behavior (sum + 10) written two different ways -- the double-it
# shape-vs-behavior case (feedback-research/decisions/double-it-shape-vs-behavior-
# limitation-2026-09-21.md) in miniature. Their diffs against the reference differ; their outputs
# don't, so output-signature grouping must put them in ONE sub-cluster.
BUG_D_INLINE_CODE = "nums = input().split()\nprint(sum(int(n) for n in nums) + 10)  # bug_d_plus_ten"
BUG_D_LOOP_CODE = (
    "total = 10\nfor n in input().split():\n    total = total + int(n)\nprint(total)  # bug_d_plus_ten"
)

# Test-graded tasks (backend/task_runner.py): Judge0 runs pytest in a run script. The fake
# answers with a real Judge0 run recorded for the same solution (tests/fixtures/judge0_runs.json,
# see tests/fixtures/make_judge0_runs.py), with that run's random report marker
# swapped for this one's -- so the JUnit parsing and crash mapping run on real output.
EXAMPLE_TASK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests", "fixtures", "pandas-sales-summary")
JUDGE0_RUNS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests", "fixtures", "judge0_runs.json")
PYTEST_RUNS = {}  # solution.py text -> recorded scenario name; filled in _run_test_graded_checks
pytest_runs = []  # scenario names the fake answered, in order


def _example_solutions() -> dict:
    """The example task's solutions by name, the same texts the fixtures were recorded from."""
    with open(os.path.join(EXAMPLE_TASK, "reference", "solution.py")) as f:
        reference = f.read()
    with open(os.path.join(EXAMPLE_TASK, "starter", "solution.py")) as f:
        starter = f.read()
    out = {"all_pass": reference, "starter": starter,
           "syntax_error": reference.replace("return df.groupby", "return (df.groupby")}
    for name in os.listdir(os.path.join(EXAMPLE_TASK, "wrong")):
        with open(os.path.join(EXAMPLE_TASK, "wrong", name, "solution.py")) as f:
            out[f"wrong_{name}"] = f.read()
    return out


def _fake_pytest_run(json):
    z = zipfile.ZipFile(io.BytesIO(base64.b64decode(json["additional_files"])))
    marker = re.search(r"'(@@REPORT-[0-9a-f]{24}@@)'", z.read("run").decode()).group(1)
    scenario = PYTEST_RUNS[z.read("solution.py").decode()]
    pytest_runs.append(scenario)
    with open(JUDGE0_RUNS) as f:
        run = json_lib.load(f)[scenario]
    recorded = re.search(r"@@REPORT-[0-9a-f]{24}@@", run["stdout"]).group(0)
    b64 = lambda t: base64.b64encode(t.encode()).decode() if t is not None else None
    return {
        "status": {"id": run["status_id"], "description": run["status_description"]},
        "stdout": b64(run["stdout"].replace(recorded, marker)), "stderr": b64(run["stderr"]),
        "compile_output": None, "message": b64(run["message"]), "time": run["time_s"],
        "wall_time": run.get("wall_time_s"), "memory": run["memory_kb"], "exit_code": run["exit_code"],
    }


_idun_state = {"available": True}
idun_chat_calls = []  # Label request bodies sent to IDUN's /chat/completions, for the no-leakage assertion
idun_headline_calls = []  # the dashboard's title/action calls (aggregation.HEADLINE_PROMPT), kept apart


def fake_post(url, params=None, json=None, headers=None, timeout=None):
    """Stands in for requests.post to either Judge0's /submissions endpoint or IDUN's
    /chat/completions endpoint -- see module docstring for why one fake must dispatch
    on URL."""
    resp = MagicMock()
    resp.raise_for_status = lambda: None

    if url.endswith("/chat/completions"):
        if not _idun_state["available"]:
            raise ConnectionError("simulated IDUN outage")
        from backend import aggregation
        if json["messages"][0]["content"] == aggregation.HEADLINE_PROMPT:
            idun_headline_calls.append(json)
            answer = {"title": "Same overall structure", "action": "Trace one example on the board."}
        else:
            idun_chat_calls.append(json)
            answer = {"discussion_point": "All snippets share the same overall structure."}
        resp.json.return_value = {"choices": [{"message": {"content": json_lib.dumps(answer)}}]}
        return resp

    if json.get("language_id") == 89 and "enable_network" in json:
        resp.json.return_value = _fake_pytest_run(json)  # a test-graded task's pytest run
        return resp

    if json.get("language_id") == 89:
        # Graded output file (Judge0 "Multi-file program"): the fake program sums
        # numbers.txt, prints a debug line, and writes the sum to result.txt
        # only if its source opens result.txt for writing.
        z = zipfile.ZipFile(io.BytesIO(base64.b64decode(json["additional_files"])))
        names = z.namelist()
        marker = re.search(r"'(@@OUTPUT-[0-9a-f]+@@)'", z.read("run").decode()).group(1)
        src = z.read("script.py").decode()
        output_runs.append({"names": sorted(names), "stdin": base64.b64decode(json.get("stdin") or "").decode()})
        nums = [int(x) for x in z.read("numbers.txt").decode().split()] if "numbers.txt" in names else []
        file_part = f"{sum(nums)}\n" if "open('result.txt', 'w')" in src else marker + "MISSING"
        resp.json.return_value = {
            "status": {"id": 3, "description": "Accepted"},
            "stdout": base64.b64encode(f"debug\n\n{marker}\n{file_part}".encode()).decode(),
            "stderr": None, "compile_output": None, "message": None, "time": "0.01", "memory": 1234, "exit_code": 0,
        }
        return resp

    source = base64.b64decode(json["source_code"]).decode()
    if "open('numbers.txt')" in source:
        files = {}
        if json.get("additional_files"):
            z = zipfile.ZipFile(io.BytesIO(base64.b64decode(json["additional_files"])))
            files = {n: z.read(n).decode() for n in z.namelist()}
        file_runs.append(sorted(files))
        content = files.get("numbers.txt", "")
        nums = [int(x) for x in content.split()]
        if "# LEAK" in source and len(nums) > 3:
            resp.json.return_value = {
                "status": {"id": 11, "description": "Runtime Error (NZEC)"},
                "stdout": base64.b64encode(b"").decode(),
                "stderr": base64.b64encode(
                    ("Traceback (most recent call last):\n  File \"script.py\", line 1\nValueError: " + content).encode()
                ).decode(),
                "compile_output": None, "message": None, "time": "0.01", "memory": 1234, "exit_code": 1,
            }
            return resp
        resp.json.return_value = {
            "status": {"id": 3, "description": "Accepted"},
            "stdout": base64.b64encode(f"{sum(nums)}\n".encode()).decode(),
            "stderr": None, "compile_output": None, "message": None, "time": "0.01", "memory": 1234, "exit_code": 0,
        }
        return resp

    if NAME_ERROR_MARKER in source:
        resp.json.return_value = {
            "status": {"id": 11, "description": "Runtime Error (NZEC)"},
            "stdout": base64.b64encode(b"").decode(),
            "stderr": base64.b64encode(
                b"Traceback (most recent call last):\n"
                b'  File "main.py", line 1, in <module>\n'
                b"NameError: name 'inpt' is not defined"
            ).decode(),
            "compile_output": None,
            "message": None,
            "time": "0.01",
            "memory": 1234,
            "exit_code": 1,
        }
        return resp

    stdin = base64.b64decode(json["stdin"]).decode()
    if DOUBLE_MARKER in source:
        status = {"id": 3, "description": "Accepted"}
        resp.json.return_value = {
            "status": status,
            "stdout": base64.b64encode((str(int(stdin.strip()) * 2) + "\n").encode()).decode(),
            "stderr": None,
            "compile_output": None,
            "message": None,
            "time": "0.01",
            "memory": 1234,
            "exit_code": 0,
        }
        return resp

    nums = [int(x) for x in stdin.split()]
    if "bug_a_add_one" in source:
        stdout_val = str(sum(nums) + 1)  # deliberately off by one
    elif "bug_b_count_instead_of_sum" in source:
        stdout_val = str(len(nums))  # deliberately the wrong operation entirely
    elif "bug_c_subtract_one" in source:
        stdout_val = str(sum(nums) - 1)  # deliberately off by one, the other direction
    elif "bug_d_plus_ten" in source:
        stdout_val = str(sum(nums) + 10)  # same output from two differently-written programs
    else:
        stdout_val = str(sum(nums))

    status = {"id": 3, "description": "Accepted"}
    resp.json.return_value = {
        "status": status,
        "stdout": base64.b64encode((stdout_val + "\n").encode()).decode(),
        "stderr": None,
        "compile_output": None,
        "message": None,
        "time": "0.01",
        "memory": 1234,
        "exit_code": 0,
    }
    return resp


def _run_canonicalize_boundary_checks():
    """Regression test for the 2026-09-21 _canonicalize() statement-boundary fix.

    Before the fix, tokenize.NEWLINE was dropped with no placeholder, so two
    adjacent statements on separate lines collapsed into one space-joined token
    run indistinguishable from a single expression -- e.g. this exact case
    ("nums = input().split()" + "print(int(nums[0]))") canonicalized to a token
    stream where the only thing between the two statements was a bare space, which
    a real Label-step spot-check showed an LLM misreading as a missing-`.`-between-
    chained-calls bug that was never in the source (see backend/aggregation.py's
    _canonicalize() docstring). No network/DB needed -- pure function.
    """
    from backend import aggregation as agg

    # Exactly the real row-4 spot-check case (see this fix's git history) --
    # asserted against the full exact expected token stream, not just "a marker
    # appears somewhere", so a future change that moves the marker to the wrong
    # join point still fails this.
    two_statements = agg._canonicalize("nums = input().split()\nprint(int(nums[0]))")
    assert two_statements == (
        f"VAR1 = VAR2 ( ) . VAR3 ( ) {agg._STMT_BREAK} VAR4 ( VAR5 ( VAR1 [ 0 ] ) ) {agg._STMT_BREAK}"
    ), two_statements

    # A single logical statement split across lines by parens (a line continuation,
    # not a statement boundary -- tokenize.NL, not NEWLINE) must NOT get a spurious
    # break in the middle -- that would fabricate a false boundary inside one
    # expression, trading the join-collision bug for the opposite one.
    one_statement = agg._canonicalize("x = (\n    1 +\n    2\n)")
    assert one_statement.count(agg._STMT_BREAK) == 1, one_statement  # only the trailing one at EOF

    print("_canonicalize() statement-boundary fix   OK")


def _run_classify_submission_checks():
    """Regression tests for the two hints.classify_submission() fixes from the
    CodeNet eval (feedback-research/codenet-eval/): a program that didn't compile
    was graded wrong_answer, and a failing test whose last printed line happened to
    match was graded "pass" with no hint. Plus judge0_client asking Judge0 for
    exit_code (the fake above returns it unasked, which is how that went unnoticed).
    Pure functions, no network/DB."""
    from backend import hints, judge0_client
    from backend.ai_feedback import judge_and_feedback

    def case(passed, status_id=3, stdout="", stderr=None, compile_output=None):
        return {"passed": passed, "status_id": status_id,
                "status_description": {3: "Accepted", 6: "Compilation Error"}[status_id],
                "stdout": stdout, "stderr": stderr, "compile_output": compile_output,
                "exit_code": None if status_id == 6 else 0, "expected_stdout": "6\n"}

    compile_error = case(False, status_id=6, compile_output="main.c:3:5: error: expected ';'\n")
    assert hints.classify_submission([compile_error]) == ("compile_error", None)
    graded = judge_and_feedback("", "", [compile_error], language="c")
    assert graded["exec_verdict"] == "compile_error" and graded["verdict"] == "error", graded
    assert graded["hint_tier"] == 1 and "compiler reports" in graded["feedback"], graded
    assert graded["traceback"] == compile_error["compile_output"], graded  # shown to the student

    # An extra printed line: the whole-output test comparison fails, the last line matches.
    extra_line = case(False, stdout="debug\n6\n")
    assert hints.classify_submission([extra_line]) == ("wrong_answer", None)
    assert hints.classify_submission([case(True, stdout="6\n")]) == ("pass", None)

    assert "exit_code" in judge0_client.RESPONSE_FIELDS.split(",")

    # Trailing whitespace per line is ignored; spacing inside a line and blank lines still count.
    assert judge0_client.outputs_match("5 4 3 2 1 \n", "5 4 3 2 1")
    assert judge0_client.outputs_match("a \r\nb\t\n", "a\nb\n")
    assert not judge0_client.outputs_match("Case1: 3", "Case 1: 3")
    assert not judge0_client.outputs_match("2  3", "2 3")
    assert not judge0_client.outputs_match("a\n\nb", "a\nb")

    print("classify_submission() CodeNet-eval fixes OK")


def _run_c_java_classify_checks():
    """C and Java crash classification (classify.py's per-language crash rules) and
    their hint families, on stderr/exit codes as real Judge0 produced them in the
    CodeNet eval. Python's rules are covered by the end-to-end submits above."""
    from backend import hints
    from backend.ai_feedback import judge_and_feedback

    def failing(language, exit_code, stderr=None, stdout="", status=(11, "Runtime Error (NZEC)")):
        result = {"passed": False, "status_id": status[0], "status_description": status[1],
                  "stdout": stdout, "stderr": stderr, "compile_output": None,
                  "exit_code": exit_code, "expected_stdout": "7\n"}
        return hints.classify_submission([result], language=language)

    shell = "run: line 1:     3 {} (core dumped) ./a.out\n"
    assert failing("c", 139, shell.format("Segmentation fault")) == ("runtime_error", "SegmentationFault")
    assert failing("c", 136, shell.format("Floating point exception")) == ("runtime_error", "FloatingPointException")
    assert failing("c", None, shell.format("Segmentation fault")) == ("runtime_error", "SegmentationFault")
    assert failing("c", 153, shell.format("File size limit exceeded")) == ("output_limit_exceeded", None)
    # main() without `return 0;`: right output, but a non-zero exit -- not a wrong answer.
    assert failing("c", 10, stdout="7\n") == ("runtime_error", "NonZeroExit")
    assert failing("c", 0, stdout="8\n", status=(3, "Accepted")) == ("wrong_answer", None)

    java_trace = ('Exception in thread "main" java.util.NoSuchElementException\n'
                  "\tat java.base/java.util.Scanner.throwFor(Scanner.java:937)\n"
                  "\tat Main.main(Main.java:12)\n")
    assert failing("java", 1, java_trace) == ("runtime_error", "NoSuchElementException")
    no_main = ("Error: Could not find or load main class Main\n"
               "Caused by: java.lang.ClassNotFoundException: Main\n")
    assert failing("java", 1, no_main) == ("runtime_error", "MainNotFound")
    assert failing("java", 137, "run: line 1:     3 Killed   /usr/local/openjdk13/bin/java Main\n") == ("oom", None)

    # The same stderr read as Python is unchanged (no Python exception in it -> Unknown).
    assert failing("python", 1, java_trace) == ("runtime_error", "Unknown")

    # Every C/Java type seen in the eval has its own hint family, not the generic
    # fallback -- and aliased Java index exceptions still show their own name.
    for error_type in ["SegmentationFault", "FloatingPointException", "NonZeroExit",
                       "MainNotFound", "NoSuchElementException", "InputMismatchException",
                       "NumberFormatException", "NullPointerException", "ArithmeticException",
                       "ArrayIndexOutOfBoundsException", "StringIndexOutOfBoundsException",
                       "IndexOutOfBoundsException"]:
        key = hints._feedback.family_key_for("runtime_error", error_type)
        assert key[1] != "_fallback", error_type
        assert hints.discussion_point_for_cluster("runtime_error", error_type, 2), error_type
    tier2 = hints.hint_for_verdict("runtime_error", "StringIndexOutOfBoundsException", 1)["hint_text"]
    assert tier2.startswith("StringIndexOutOfBoundsException:"), tier2

    graded = judge_and_feedback("", "", [{
        "passed": False, "status_id": 11, "status_description": "Runtime Error (NZEC)",
        "stdout": "", "stderr": no_main, "compile_output": None, "exit_code": 1,
        "expected_stdout": "7\n"}], language="java")
    assert graded["exec_verdict"] == "runtime_error" and graded["error_type"] == "MainNotFound", graded
    assert "public class Main" in graded["feedback"], graded

    # The Python package allow-list must not reject Java's own imports.
    from backend.validation import pre_execution_check
    java_source = "import java.util.Scanner;\npublic class Main { public static void main(String[] a) {} }"
    assert pre_execution_check(java_source, language="java") is None
    assert pre_execution_check("import numpy", language="python") == "disallowed_package"

    print("C/Java crash classification + hints        OK")


def _run_llm_provider_checks():
    """LLM_PROVIDER=ollama sends the same Label call to local Ollama: no auth header,
    Ollama's URL and model, and no key needed to count as available. An unknown
    provider fails loudly rather than silently using the fallback line."""
    from backend import aggregation as agg

    ollama = agg._resolve_llm_config("ollama")
    assert ollama["base_url"] == agg.OLLAMA_BASE_URL and ollama["api_key"] is None, ollama
    assert agg._resolve_llm_config(" IDUN ")["provider"] == "idun"
    try:
        agg._resolve_llm_config("olama")
        raise AssertionError("unknown LLM_PROVIDER should raise")
    except ValueError:
        pass

    calls = []

    def fake_ollama_post(url, json=None, headers=None, timeout=None):
        calls.append((url, json, headers))
        resp = MagicMock()
        resp.raise_for_status = lambda: None
        resp.json.return_value = {
            "choices": [{"message": {"content": json_lib.dumps({"discussion_point": "Both add 1."})}}]
        }
        return resp

    with patch.object(agg, "LLM", ollama),          patch("backend.aggregation.requests.post", side_effect=fake_ollama_post):
        assert agg._llm_available()
        assert agg._call_llm_subcluster_pattern(["print(1)", "print(2)"]) == "Both add 1."
    url, body, headers = calls[0]
    assert url == f"{agg.OLLAMA_BASE_URL}/chat/completions" and body["model"] == agg.OLLAMA_MODEL, calls
    assert "Authorization" not in headers, headers
    print("LLM_PROVIDER=ollama config + call shape   OK")


def _run_code_shape_checks():
    """backend/code_shape.py -- the dashboard's "same code, different names"
    grouping. Pure function, no network/DB."""
    from backend.code_shape import code_shape

    def key(src):
        return code_shape(src, "python")["shape_key"]

    base = "nums = list(map(int, input().split()))\nbest = 0\nfor n in nums:\n    if n > best:\n        best = n\nprint(best)\n"
    renamed = "# mine\nxs = list(map(int, input().split()))\nm = 0\nfor x in xs:\n    if x > m:\n        m = x\nprint(m)  # done\n"
    assert key(base) == key(renamed), "own names/comments must not split a group"
    # Unlike _canonicalize(), names the student didn't bind stay as written --
    # max vs min is the bug, not a naming choice.
    assert key("a = input().split()\nprint(max(a))") != key("b = input().split()\nprint(min(b))")
    # Indentation is structure: the same lines with print() moved into the loop differ.
    assert key(base) != key(base.replace("\nprint(best)", "\n    print(best)"))
    assert key("print('YES')") == key('print("YES")')
    # Names inside f-strings (one STRING token before Python 3.12) count too.
    assert key('avg = 1\nprint(f"{avg:.1f}")') == key('mean = 1\nprint(f"{mean:.1f}")')
    assert key('avg = 1\nprint(f"{avg:.1f}")') != key('avg = 1\nprint(f"{avg:.2f}")')
    # obj.best is an attribute, not the variable best.
    shape = code_shape("best = 1\nclass A: pass\na = A()\na.best = best", "python")
    assert shape["shape_names"] == ["best", "A", "a"], shape["shape_names"]
    # Spans point at every occurrence of the student's own names.
    shape = code_shape(renamed, "python")
    assert [renamed[s:e] for _, s, e in shape["shape_spans"]][:3] == ["xs", "m", "x"], shape["shape_spans"]
    # No shape (exact-text fallback) for code that doesn't parse, or isn't Python.
    assert code_shape("for x in y\n  pass", "python")["shape_key"] is None
    assert code_shape("int x = 0;", "java")["shape_key"] is None

    print("code_shape() same-code-different-names grouping   OK")


def _run_same_second_draft_checks():
    """A task created in the same second the previous lecture ended (finish,
    then straight into a new lecture) belongs to the new lecture: the startup
    backfill for leftover drafts mustn't retire it under the old one."""
    import tempfile
    from backend import store

    old_path = store.DB_PATH
    with tempfile.TemporaryDirectory() as tmp:
        store.DB_PATH = os.path.join(tmp, "same-second.db")
        try:
            store.init_db()
            conn = store._connect()
            # The seeded lecture ends at 10:00:00 and the next one starts that same second.
            conn.execute("UPDATE lectures SET started_at = '2026-11-16 09:00:00', ended_at = '2026-11-16 10:00:00'")
            conn.execute("INSERT INTO lectures (started_at, label) VALUES ('2026-11-16 10:00:00', 'next')")
            conn.commit()
            conn.close()
            store.create_question({
                "title": "Same second", "prompt": "p", "language": "python",
                "test_cases": [{"stdin": "", "expected_stdout": "1"}],
            })
            conn = store._connect()
            conn.execute("UPDATE questions SET created_at = '2026-11-16 10:00:00' WHERE title = 'Same second'")
            conn.commit()
            conn.close()
            store.init_db()  # what every server start runs
            conn = store._connect()
            row = conn.execute("SELECT status, lecture_id FROM questions WHERE title = 'Same second'").fetchone()
            conn.close()
            assert row["status"] == "draft" and row["lecture_id"] is None, dict(row)
        finally:
            store.DB_PATH = old_path
    print("Draft created the second a lecture ended stays with the new lecture   OK")


def main():
    _run_same_second_draft_checks()
    _run_canonicalize_boundary_checks()
    _run_code_shape_checks()
    _run_llm_provider_checks()
    _run_classify_submission_checks()
    _run_c_java_classify_checks()

    with patch("backend.judge0_client.requests.post", side_effect=fake_post), \
         patch("backend.aggregation.requests.post", side_effect=fake_post):

        from fastapi.testclient import TestClient

        from backend.main import app

        # TestClient must be used as a context manager for startup events
        # (store.init_db()) to actually fire.
        with TestClient(app) as client:
            _run_lecturer_auth_checks(client)
            _issue_student_tokens(client)
            _run_checks(client)
            _run_test_file_checks(client)
            _run_output_file_checks(client)
            _run_test_graded_checks(client)

    print("\nALL SMOKE TESTS PASSED")


# Student calls that identify the student by their join token (X-Student-Token).
_STUDENT_PATHS = ("/api/submit", "/api/run", "/api/lecture/activity", "/api/lecture/attempts", "/api/lecture/recap")


def _issue_student_tokens(client):
    """Lets the checks below keep saying who's submitting as "student_name":
    a student call that has one is sent the way the student page sends it --
    with that student's join token for the task's lecture, and no name. The
    token comes from the student's real /api/lecture/join if the checks did
    one, else from store.join_student() directly (what that endpoint calls).
    The join rules themselves are checked in _run_lecture_dashboard_checks."""
    from backend import store

    tokens = {}  # (lecture_id, name) -> token
    raw_post, raw_get = client.post, client.get

    def token_for(name, question_id):
        question = store.get_question_row(question_id) if question_id else None
        lecture_id = (question or {}).get("lecture_id") or (store.current_lecture_row() or {}).get("id")
        key = (lecture_id, name.strip())
        if key not in tokens:
            tokens[key] = store.join_student(lecture_id, name.strip())["token"]
        return tokens[key]

    def as_student(path, body, kwargs):
        if path.startswith(_STUDENT_PATHS) and body and "student_name" in body:
            body = dict(body)
            name = body.pop("student_name")
            kwargs["headers"] = {**kwargs.get("headers", {}), "X-Student-Token": token_for(name, body.get("question_id"))}
        return body

    def post(path, *args, json=None, **kwargs):
        json = as_student(path, json, kwargs)
        r = raw_post(path, *args, json=json, **kwargs)
        if path == "/api/lecture/join" and r.status_code == 200:
            tokens[(r.json()["lecture_id"], r.json()["student_name"])] = r.json()["token"]
        return r

    def get(path, *args, params=None, **kwargs):
        return raw_get(path, *args, params=as_student(path, params, kwargs), **kwargs)

    client.post, client.get = post, get
    client.student_token = token_for


def _run_test_graded_checks(client):
    """A test-graded task end to end (task folder -> pytest in Judge0 -> students ->
    dashboard), with Judge0 answering from recorded real runs (see _fake_pytest_run)."""
    import io as io_lib

    from backend import store

    PYTEST_RUNS.update({code: name for name, code in _example_solutions().items()})
    buf = io_lib.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for root, _dirs, names in os.walk(EXAMPLE_TASK):
            for n in names:
                full = os.path.join(root, n)
                z.write(full, os.path.relpath(full, os.path.dirname(EXAMPLE_TASK)))
    upload = lambda: client.post("/api/lecturer/questions/import",
                                 files={"file": ("pandas-sales-summary (1).zip", buf.getvalue(), "application/zip")})

    r = upload()
    assert r.status_code == 200, r.text
    q = r.json()
    qid = q["id"]
    assert (q["grading_mode"], q["status"], q["replaced"], q["test_cases"]) == ("tests", "draft", False, [])
    r = upload()
    assert (r.json()["id"], r.json()["replaced"]) == (qid, True), r.json()
    print("Test-graded task: import a folder zip, import again replaces the draft   OK")

    r = client.post(f"/api/lecturer/questions/{qid}/validate")
    assert r.status_code == 200, r.text
    check = r.json()
    assert check["validated"] is True, check
    assert [x["test_name"] for x in check["results"]] == [
        "test_revenue_column", "test_keeps_every_row", "test_largest_region_first",
        "test_missing_units_count_as_zero", "test_uses_the_dataframe_it_is_given"]
    assert {c["name"]: c["ok"] for c in check["wrong_checks"]} == {
        "forgot_fillna": True, "reads_the_file_again": True, "sorted_ascending": True}
    assert len(store.get_question_row(qid)["task_meta"]["test_ids"]) == 5
    print("Test-graded task: Check solution (reference, starter, 3 wrong solutions)   OK")

    lecture = store.current_lecture_row()
    if not lecture or lecture["ended_at"]:
        lecture = store.create_lecture("Smoke: test-graded")
    if not lecture.get("lobby_opened_at"):
        store.open_lobby(lecture["id"])
    r = client.post(f"/api/lecturer/questions/{qid}/start")
    assert r.status_code == 200, r.text

    status = client.get("/api/lecture/status").json()
    assert status["question"]["grading_mode"] == "tests" and "build" in status
    ws = client.get(f"/api/lecture/questions/{qid}/workspace").json()["files"]
    assert [(f["path"], f["editable"]) for f in ws] == [
        ("solution.py", True), ("tests/test_load.py", False), ("tests/test_region.py", False),
        ("data/sales.csv", False)]
    for secret in ("hidden_tests/test_load_hidden.py", "reference/solution.py", "wrong/forgot_fillna/solution.py"):
        assert client.get(f"/api/lecture/questions/{qid}/workspace/{secret}").status_code == 404, secret
    print("Test-graded task: workspace has no hidden tests, reference or wrong solutions   OK")

    solutions = _example_solutions()
    r = client.post("/api/run", json={"student_name": "Tara", "question_id": qid, "source_code": "",
                                      "files": {"solution.py": solutions["starter"]}})
    assert r.status_code == 200, r.text
    # The example has two parts; before part B opens, Run shows part A's visible tests only.
    assert [(t["passed"], t["part"]) for t in r.json()["test_results"]] == [(False, "A"), (True, "A")], r.json()
    assert pytest_runs[-1] == "starter"
    print("Test-graded task: Run = the visible tests of open parts only   OK")

    plans = {"Tara": "all_pass", "Uma": "wrong_forgot_fillna", "Vic": "wrong_forgot_fillna",
             "Wim": "wrong_sorted_ascending", "Xan": "syntax_error"}
    replies = {}
    for name, scenario in plans.items():
        r = client.post("/api/submit", json={"student_name": name, "question_id": qid, "source_code": "",
                                             "files": {"solution.py": solutions[scenario]}})
        assert r.status_code == 200, r.text
        replies[name] = r.json()
    assert (replies["Tara"]["verdict"], replies["Tara"]["tests_passed"], replies["Tara"]["tests_total"]) == ("correct", 5, 5)
    uma = replies["Uma"]
    assert (uma["verdict"], uma["tests_passed"]) == ("partially_correct", 4), uma
    assert uma["hidden_tests"] == {"total": 2, "failed": 1, "hints": ["Checks the sale with no units recorded."]}
    # The default hint policy's free attempt: results, no hint yet (backend/hint_policy.py).
    # The example has parts: the pass count is part A's (where Uma's mistake is).
    assert uma["hint_tier"] == 0 and uma["feedback"].startswith("Part A: 2/3 tests passed"), uma
    assert uma["part"] == "A" and uma["parts"]["current"] == 0, uma
    assert uma["hint_state"]["level"] == 0 and uma["hint_state"]["counted_attempts"] == 1, uma["hint_state"]
    # A second, changed attempt (a renamed variable: not a duplicate, but the same code
    # shape, so Uma still groups with Vic) unlocks the task's own hint ladder.
    changed = re.sub(r"\bdf\b", "sales", solutions["wrong_forgot_fillna"])
    assert changed != solutions["wrong_forgot_fillna"]
    PYTEST_RUNS[changed] = "wrong_forgot_fillna"  # same mistake, so the same recorded run
    r = client.post("/api/submit", json={"student_name": "Uma", "question_id": qid, "source_code": "",
                                         "files": {"solution.py": changed}})
    assert r.status_code == 200 and r.json()["feedback"].startswith("Print df.head()"), r.json()
    assert r.json()["hint_state"]["level"] == 1
    assert replies["Xan"]["verdict"] == "error"
    for reply in replies.values():
        text = json_lib.dumps(reply)
        assert "test_missing_units_count_as_zero" not in text and "test_uses_the_dataframe" not in text, reply
    attempts = client.get("/api/lecture/attempts", params={"student_name": "Uma", "question_id": qid}).json()
    assert attempts[-1]["hidden_tests"]["failed"] == 1 and len(attempts[-1]["test_results"]) == 3
    print("Test-graded task: submits graded, hidden tests only as a count + the task's hint   OK")

    clusters = client.get("/api/lecturer/clusters", params={"question_id": qid}).json()
    wrong = {tuple(t["name"] for t in c["failing_tests"]): c for c in clusters if c["exec_verdict"] == "wrong_answer"}
    assert wrong[("test_missing_units_count_as_zero",)]["count"] == 2, wrong
    assert wrong[("test_missing_units_count_as_zero",)]["failing_tests"][0]["visibility"] == "hidden"
    # Wim's bug is in part B, but he submitted while on part A, which his code passes:
    # "Part A done", not a part-B wrong answer yet (backend/task_parts.py).
    assert ("test_largest_region_first", "test_uses_the_dataframe_it_is_given") not in wrong
    assert replies["Wim"]["part"] == "A" and replies["Wim"]["feedback"].startswith("Part A done"), replies["Wim"]
    assert any(c["exec_verdict"] == "syntax_error" for c in clusters)
    detail = client.get(f"/api/lecturer/submissions/{uma['submission_id']}").json()
    assert detail["files"] == {"solution.py": solutions["wrong_forgot_fillna"]}
    assert any(r["visibility"] == "hidden" for r in json_lib.loads(detail["raw_test_results"]))
    print("Test-graded task: clusters by failing tests, lecturer sees hidden tests   OK")

    exported = client.get(f"/api/lecturer/questions/{qid}/export")
    assert exported.status_code == 200 and exported.headers["content-type"] == "application/zip"
    assert client.get("/api/lecturer/example_task").status_code == 200
    print("Test-graded task: export + example download   OK")


def _run_lecturer_auth_checks(client):
    """LECTURER_PASSWORD set: /api/lecturer/* needs the login cookie or the
    X-Lecturer-Token header; student endpoints don't."""
    from backend import auth

    os.environ["LECTURER_PASSWORD"] = "correct horse"
    try:
        r = client.get("/api/lecturer/lectures/active")
        assert r.status_code == 401, r.text
        r = client.get("/api/lecturer/questions/sum-ints")  # has the reference solution
        assert r.status_code == 401, r.text
        assert client.get("/api/lecturer/session").json() == {"auth_required": True, "logged_in": False}
        assert client.get("/api/lecture/status").status_code == 200

        r = client.post("/api/lecturer/login", json={"password": "wrong"})
        assert r.status_code == 401, r.text
        r = client.post("/api/lecturer/login", json={"password": "correct horse"})
        assert r.status_code == 200 and auth.COOKIE_NAME in r.cookies, r.text
        assert client.get("/api/lecturer/lectures/active").status_code == 200
        assert client.get("/api/lecturer/session").json()["logged_in"] is True
        print("Lecturer login: 401 before, cookie session after   OK")

        client.cookies.clear()
        r = client.get("/api/lecturer/lectures/active", headers={auth.HEADER_NAME: "correct horse"})
        assert r.status_code == 200, r.text
        r = client.get("/api/lecturer/lectures/active", headers={auth.HEADER_NAME: "nope"})
        assert r.status_code == 401, r.text
        print("Lecturer token header for scripts   OK")

        import time as time_mod
        old = str(int(time_mod.time()) - auth.SESSION_SECONDS - 60)
        for cookie in (f"{old}.{auth._sign(old, 'correct horse')}", "123.forged", "garbage"):
            client.cookies.set(auth.COOKIE_NAME, cookie)
            assert client.get("/api/lecturer/lectures/active").status_code == 401, cookie
        client.cookies.clear()
        print("Expired/forged lecturer cookies refused   OK")
    finally:
        os.environ.pop("LECTURER_PASSWORD", None)
        client.cookies.clear()
    assert client.get("/api/lecturer/lectures/active").status_code == 200  # auth off again


def _run_checks(client):
        r = client.get("/api/questions")
        assert r.status_code == 200, r.text
        qs = r.json()
        assert any(q["id"] == "sum-ints" for q in qs), qs
        print("GET /api/questions            OK ->", qs)

        # A fresh checkout's seeded lecture must already have a join code AND
        # an already-open lobby -- otherwise the student page's join screen
        # (see student/App.tsx) would have nothing valid to accept until a
        # lecturer clicks "New lecture" then "Open lobby", breaking the
        # "just clone and run" out-of-box flow.
        r = client.get("/api/lecturer/lectures/active")
        assert r.status_code == 200, r.text
        seed_lecture = r.json()["lecture"]
        assert seed_lecture and seed_lecture["join_code"] and seed_lecture["lobby_opened_at"], seed_lecture
        r = client.post("/api/lecture/join", json={"code": seed_lecture["join_code"], "student_name": "Zoe"})
        assert r.status_code == 200, r.text
        print("Seeded lecture already has a working, open join code   OK ->", seed_lecture["join_code"])

        r = client.post(
            "/api/submit",
            json={
                "student_name": "Test Student",
                "question_id": "sum-ints",
                "source_code": "print(sum(int(x) for x in input().split()))",
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        print("POST /api/submit               OK ->", data)
        assert data["verdict"] == "correct"
        # 5 stored tests, but the first is the example students see and isn't graded.
        assert data["tests_passed"] == data["tests_total"] == 4

        r = client.get("/api/lecturer/submissions")
        assert r.status_code == 200, r.text
        subs = r.json()
        assert len(subs) == 1
        assert subs[0]["attempt_number"] == 1, subs[0]
        assert subs[0]["exec_verdict"] == "pass", subs[0]
        print("GET /api/lecturer/submissions  OK ->", len(subs), "row(s)")

        r = client.get(f"/api/lecturer/submissions/{data['submission_id']}")
        assert r.status_code == 200, r.text
        print("GET submission detail          OK")

        # The same code again (only spacing and a comment changed) is a duplicate: not
        # run, not stored, not counted -- the student gets attempt 1's result back.
        r = client.post(
            "/api/submit",
            json={
                "student_name": "Test Student",
                "question_id": "sum-ints",
                "source_code": "print( sum(int(x) for x in input().split()) )  # again",
            },
        )
        assert r.status_code == 200, r.text
        dup = r.json()
        assert dup["counted"] is False and dup["not_counted_reason"] == "duplicate", dup
        assert dup["duplicate_of"] == 1 and dup["verdict"] == "correct" and "didn't count" in dup["notice"], dup
        assert len(client.get("/api/lecturer/submissions").json()) == 1
        print("Duplicate resubmission not run or counted   OK")

        # A real change from the same student+question -- attempt_number increments.
        r = client.post(
            "/api/submit",
            json={
                "student_name": "Test Student",
                "question_id": "sum-ints",
                "source_code": "print(sum(map(int, input().split())))",
            },
        )
        assert r.status_code == 200, r.text
        subs = client.get("/api/lecturer/submissions").json()
        latest = subs[0]
        assert latest["attempt_number"] == 2, subs
        print("attempt_number increments      OK")

        # Rejected before ever reaching Judge0/Claude -- still a stored,
        # 200-status attempt, just tagged with a rejection_reason.
        r = client.post(
            "/api/submit",
            json={"student_name": "Test Student", "question_id": "sum-ints", "source_code": "   "},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["tests_passed"] == 0 and data["tests_total"] == 4, data
        rejected_row = client.get("/api/lecturer/submissions").json()[0]
        assert rejected_row["exec_verdict"] == "rejected", rejected_row
        assert rejected_row["rejection_reason"] == "whitespace_only", rejected_row
        print("Pre-execution rejection        OK ->", rejected_row["rejection_reason"])

        # Run (student page's "Run" button): executes once on the student's own
        # stdin and returns the output -- not graded, never stored.
        before = len(client.get("/api/lecturer/submissions").json())
        r = client.post(
            "/api/run",
            json={
                "student_name": "Test Student",
                "question_id": "sum-ints",
                "source_code": "print(sum(int(x) for x in input().split()))",
                "stdin": "4 5 6\n",
            },
        )
        assert r.status_code == 200, r.text
        run = r.json()
        assert run["rejected"] is None and run["accepted"] and run["stdout"].strip() == "15", run
        r = client.post(
            "/api/run",
            json={"student_name": "Test Student", "question_id": "sum-ints", "source_code": "   ", "stdin": ""},
        )
        assert r.status_code == 200 and r.json()["rejected"] == "whitespace_only", r.text
        assert len(client.get("/api/lecturer/submissions").json()) == before, "a run must not be stored"
        print("POST /api/run                  OK -> ran, not stored, rejects empty code")

        r = client.get("/api/lecturer/clusters")
        assert r.status_code == 200, r.text
        clusters = r.json()
        pass_cluster = next(c for c in clusters if c["exec_verdict"] == "pass")
        # Both correct submissions above are the same student resubmitting -- cluster
        # count is distinct students, not raw submission rows.
        assert pass_cluster["count"] == 1, clusters
        rejected_cluster = next(c for c in clusters if c["exec_verdict"] == "rejected")
        assert rejected_cluster["count"] == 1, clusters
        assert rejected_cluster["discussion_point"] is None, clusters  # below the threshold
        print("GET /api/lecturer/clusters     OK ->", clusters)

        # Same NameError-causing code from two different students, plus one of them
        # resubmitting it a second time unchanged. The cluster's distinct-student
        # count must stay at 2 (not 3), and its discussion point must be exactly the
        # curated feedback.py text -- no count prefix, no model-written lead-in, just
        # the one deterministic, actionable line. NameError isn't sub-clustered (that's
        # wrong_answer-only), so this exercises the plain deterministic path.
        for student in ("Alice", "Bob", "Alice"):
            r = client.post(
                "/api/submit",
                json={
                    "student_name": student,
                    "question_id": "sum-ints",
                    "source_code": NAME_ERROR_MARKER,
                },
            )
            assert r.status_code == 200, r.text
            assert r.json()["verdict"] == "error", r.json()

        clusters = client.get("/api/lecturer/clusters").json()
        name_error_cluster = next(
            c for c in clusters if c["exec_verdict"] == "runtime_error" and c["error_type"] == "NameError"
        )
        assert name_error_cluster["count"] == 2, clusters
        from backend import hints
        expected = hints.discussion_point_for_cluster("runtime_error", "NameError", 2)
        assert name_error_cluster["discussion_point"] == expected, clusters
        assert "students hit this" not in expected, "count prefix should be gone"
        print("Cluster dedup by student, curated text          OK ->", name_error_cluster)

        # Two structurally different wrong_answer bugs, two students each. This is the
        # actual point of sub-clustering: they must NOT be merged into one generic
        # wrong_answer bucket -- each shape gets its own cluster entry, each independently
        # clearing the discussion threshold and getting the mocked IDUN pattern
        # description (cached per sub-cluster, not per submission).
        for student in ("Carol", "Dave"):
            r = client.post(
                "/api/submit",
                json={"student_name": student, "question_id": "sum-ints", "source_code": BUG_A_CODE},
            )
            assert r.status_code == 200 and r.json()["verdict"] == "incorrect", r.json()
        for student in ("Kasper", "Vilde"):
            r = client.post(
                "/api/submit",
                json={"student_name": student, "question_id": "sum-ints", "source_code": BUG_B_CODE},
            )
            assert r.status_code == 200 and r.json()["verdict"] == "incorrect", r.json()

        clusters = client.get("/api/lecturer/clusters").json()
        wrong_answer_clusters = [c for c in clusters if c["exec_verdict"] == "wrong_answer"]
        assert len(wrong_answer_clusters) == 2, (
            f"expected the two different bugs to land in separate sub-clusters, got {wrong_answer_clusters}"
        )
        for c in wrong_answer_clusters:
            assert c["count"] == 2, clusters
            assert c["discussion_point"] == "All snippets share the same overall structure.", clusters
            assert c["title"] == "Same overall structure" and c["action"], clusters
        assert idun_headline_calls, "the dashboard's title/action call never ran"
        # It only ever sees the category and the existing note: no code, no names.
        sent = json_lib.dumps(idun_headline_calls)
        for leaked in ("Carol", "Dave", "Kasper", "Vilde", "input().split()", "bug_a_add_one"):
            assert leaked not in sent, (leaked, sent)
        print("wrong_answer sub-clustering separates two bug shapes  OK ->", wrong_answer_clusters)

        # The sub-cluster IDUN call sees the students' real code (since 2026-10-13 -- see
        # backend/aggregation.py's _call_llm_subcluster_pattern docstring) but never
        # student names and never comments (the marker comments here stand in for e.g.
        # the research corpora's "# forgot to lowercase" annotations). Exactly one call
        # per sub-cluster (cached).
        assert len(idun_chat_calls) == 2, idun_chat_calls
        sent = json_lib.dumps(idun_chat_calls)
        for leaked in ("Carol", "Dave", "Kasper", "Vilde", "bug_a_add_one", "bug_b_count_instead_of_sum", "VAR1"):
            assert leaked not in sent, (leaked, sent)
        assert "nums = input().split()" in sent, sent
        print("Sub-cluster IDUN call: real code, no names/comments  OK")

        # Fallback path, tested directly against _subcluster_discussion_point() rather
        # than through another full HTTP round trip: whether a third real submission
        # would land in its own sub-cluster or get folded into an existing one depends
        # on the clustering algorithm's behavior on that specific corpus (a known rough
        # edge of this MVP -- see module docstring), which isn't what this check is
        # about. This isolates the one thing that matters here: when IDUN is
        # unreachable, a sub-cluster must fall back to the generic curated line, not
        # error or go silent. Unlike the old Ollama path, IDUN has no cheap reachability
        # precheck (see _llm_available()'s docstring) -- "unreachable" only ever shows
        # up as the POST call itself failing, so that's what's simulated here.
        from backend import aggregation
        _idun_state["available"] = False
        synthetic_group = [
            {"id": 9001, "student_name": "Erik", "source_code": "print(1)"},
            {"id": 9002, "student_name": "Frida", "source_code": "print(2)"},
        ]
        fallback_point = aggregation._subcluster_discussion_point(
            synthetic_group, reference_solution="print(1 + 1)", student_count=2
        )
        assert fallback_point == hints.discussion_point_for_cluster("wrong_answer", None, 2), fallback_point
        assert len(idun_chat_calls) == 2, "IDUN should not have recorded a call while unreachable"
        print("wrong_answer sub-cluster falls back when IDUN down  OK ->", fallback_point)

        # Label cache churn (fixed 2026-11-18): the label is cached on what the model
        # is shown -- the group's first 3 students' code -- not on every submission
        # id in the group, so later students and resubmissions cost no new call. And a
        # failed call isn't cached as the answer, but isn't retried on every poll either.
        _idun_state["available"] = True
        assert aggregation._subcluster_discussion_point(
            synthetic_group, reference_solution="print(1 + 1)", student_count=2
        ) == fallback_point, "a failed Label call was retried before _LABEL_RETRY_SECONDS"
        assert len(idun_chat_calls) == 2
        churn_code = "total = 0\nfor x in input().split():\n    total += int(x) + {}\nprint(total)"
        churn_group = [
            {"id": 9100 + i, "student_name": name, "source_code": churn_code.format(i)}
            for i, name in enumerate(["Hedda", "Iver", "Jens"])
        ]
        churn_ref = "print(sum(int(x) for x in input().split()))"
        aggregation._subcluster_discussion_point(churn_group, reference_solution=churn_ref, student_count=3)
        assert len(idun_chat_calls) == 3, idun_chat_calls
        grown = churn_group + [
            {"id": 9200, "student_name": "Kari", "source_code": churn_code.format(7)},  # a 4th student
            {"id": 9201, "student_name": "Hedda", "source_code": churn_code.format(0)},  # a resubmission
        ]
        aggregation._subcluster_discussion_point(grown[::-1], reference_solution=churn_ref, student_count=4)
        assert len(idun_chat_calls) == 3, "a 4th student or a resubmission caused a new Label call"
        print("Sub-cluster label not regenerated for later students/resubmissions  OK")

        # Overlapping requests (fixed 2026-11-18): polls asking for the same uncached
        # label while its call is still running wait for that call, not make their own.
        import threading
        import time as time_mod
        from concurrent.futures import ThreadPoolExecutor
        overlap_calls = []

        def slow_label(snippets, reference=None):
            overlap_calls.append(threading.get_ident())
            time_mod.sleep(0.3)
            return "One shared label."

        overlap_group = [dict(row, source_code=row["source_code"] + "\nprint(0)") for row in churn_group]
        with patch.object(aggregation, "_call_llm_subcluster_pattern", slow_label):
            with ThreadPoolExecutor(6) as pool:
                overlap_labels = set(pool.map(
                    lambda _: aggregation._subcluster_discussion_point(overlap_group, churn_ref, 3), range(6)
                ))
        assert len(overlap_calls) == 1 and overlap_labels == {"One shared label."}, (overlap_calls, overlap_labels)
        print("Overlapping polls share one Label call  OK")

        # "Show on full screen": a one-student issue gets no discussion point by default
        # (MIN_STUDENTS_FOR_DISCUSSION), but once the lecturer raises it, it gets one
        # -- labeled from its single snippet -- sorts above bigger issues, and its
        # example (code without comments, no name) is queued for the students'
        # waiting screen. Unraising undoes all of it. See aggregation.raise_issue().
        _idun_state["available"] = True
        r = client.post(
            "/api/submit",
            json={"student_name": "Lise", "question_id": "sum-ints", "source_code": BUG_C_CODE},
        )
        assert r.status_code == 200 and r.json()["verdict"] == "incorrect", r.json()

        def lise_cluster(clusters):
            return next(c for c in clusters if r.json()["submission_id"] in c["submission_ids"])

        clusters = client.get("/api/lecturer/clusters", params={"question_id": "sum-ints"}).json()
        single = lise_cluster(clusters)
        assert single["count"] == 1 and single["discussion_point"] is None and not single["raised"], single

        calls_before_raise = len(idun_chat_calls)
        raise_body = {
            "question_id": "sum-ints",
            "exec_verdict": single["exec_verdict"],
            "error_type": single["error_type"],
            "submission_ids": single["submission_ids"],
        }
        clusters = client.post("/api/lecturer/clusters/raise", json=raise_body).json()
        single = lise_cluster(clusters)
        assert single["raised"] and single["discussion_point"] == "All snippets share the same overall structure.", single
        assert r.json()["submission_id"] in clusters[0]["submission_ids"], f"raised issue should sort first: {clusters}"
        assert len(idun_chat_calls) == calls_before_raise + 1, "one new single-snippet Label call"
        assert "Lise" not in json_lib.dumps(idun_chat_calls[-1]), idun_chat_calls[-1]
        from backend import aggregation as agg_mod
        # Stored in SQLite, not process memory: a backend restart (`--reload`) keeps it.
        from backend import store as store_mod
        assert [r["submission_id"] for r in store_mod.raised_issue_rows("sum-ints")] == [single["submission_ids"][0]]
        shown = agg_mod.shown_examples("sum-ints")
        assert len(shown) == 1 and shown[0]["source_code"].endswith("- 1)"), shown
        assert "Lise" not in json_lib.dumps(shown) and "bug_c" not in json_lib.dumps(shown), shown
        assert shown[0]["failing_test"]["expected_stdout"] != shown[0]["failing_test"]["stdout"].strip(), shown

        clusters = client.post("/api/lecturer/clusters/raise", json={**raise_body, "raised": False}).json()
        single = lise_cluster(clusters)
        assert not single["raised"] and single["discussion_point"] is None, single
        assert agg_mod.shown_examples("sum-ints") == [], "unraised example must leave the students' screen"

        r = client.post("/api/lecturer/clusters/raise", json={**raise_body, "submission_ids": [999999]})
        assert r.status_code == 404, r.text

        # Picking the snippet: the lecturer queues "this one" out of an issue's
        # code variants. Each pick is its own entry; re-picking doesn't
        # duplicate; unraising one pick leaves the others.
        multi = next(c for c in clusters if c["exec_verdict"] != "pass" and len(c["submission_ids"]) >= 2)
        first_id, second_id = multi["submission_ids"][:2]
        multi_body = {
            "question_id": "sum-ints",
            "exec_verdict": multi["exec_verdict"],
            "error_type": multi["error_type"],
            "submission_ids": multi["submission_ids"],
        }
        client.post("/api/lecturer/clusters/raise", json={**multi_body, "example_submission_id": second_id})
        client.post("/api/lecturer/clusters/raise", json={**multi_body, "example_submission_id": first_id})
        client.post("/api/lecturer/clusters/raise", json={**multi_body, "example_submission_id": second_id})
        assert [r["submission_id"] for r in store_mod.raised_issue_rows("sum-ints")] == [second_id, first_id]
        client.post("/api/lecturer/clusters/raise", json={**multi_body, "example_submission_id": second_id, "raised": False})
        assert [r["submission_id"] for r in store_mod.raised_issue_rows("sum-ints")] == [first_id]
        r = client.post("/api/lecturer/clusters/raise", json={**multi_body, "example_submission_id": 999999})
        assert r.status_code == 404, r.text
        client.post("/api/lecturer/clusters/raise", json={**multi_body, "raised": False})
        assert store_mod.raised_issue_rows("sum-ints") == []
        clusters = client.get("/api/lecturer/clusters", params={"question_id": "sum-ints"}).json()
        print("Show on full screen: singleton raised, example queued  OK")


        # "Show on screen" in a student's code drawer: any single attempt, a
        # correct one included. Reaches the students' examples, raises no
        # discussion point, and unshowing takes it back down.
        correct_sub = next(row for row in store_mod.all_submissions("sum-ints") if row["verdict"] == "correct")
        # Showing adds to the screen queue; the class sees one entry at a
        # time (the current one, first by default) and the lecturer steps
        # through, reorders and removes entries.
        client.post("/api/lecturer/clusters/raise", json=raise_body)
        assert len(agg_mod.shown_examples("sum-ints")) == 1
        r = client.post(f"/api/lecturer/submissions/{correct_sub['id']}/show", json={"shown": True})
        assert r.status_code == 200 and r.json() == [correct_sub["id"]], r.text
        assert client.get("/api/lecturer/questions/sum-ints/shown_submissions").json() == [correct_sub["id"]]
        queue = client.get("/api/lecturer/questions/sum-ints/screen_queue").json()
        assert [e["kind"] for e in queue["entries"]] == ["issue", "attempt"], queue
        issue_entry, attempt_entry = (e["id"] for e in queue["entries"])
        # sum-ints is still running, so the attempt only queued behind the issue.
        assert queue["current_entry_id"] == issue_entry, queue
        queue = client.post("/api/lecturer/questions/sum-ints/screen_queue/current", json={"step": 1}).json()
        assert queue["current_entry_id"] == attempt_entry, queue
        shown = agg_mod.shown_examples("sum-ints")
        assert len(shown) == 1 and shown[0]["correct"] is True and shown[0]["failing_test"] is None, shown
        assert correct_sub["student_name"] not in json_lib.dumps(shown), shown
        clusters = client.get("/api/lecturer/clusters", params={"question_id": "sum-ints"}).json()
        assert sum(c["raised"] for c in clusters) == 1, "a single shown submission must not raise a discussion point"
        assert agg_mod.screen_position("sum-ints") == {"index": 1, "total": 2}
        queue = client.post("/api/lecturer/questions/sum-ints/screen_queue/current", json={"step": -1}).json()
        assert queue["current_entry_id"] == issue_entry, queue
        assert agg_mod.shown_examples("sum-ints")[0]["correct"] is False
        queue = client.post("/api/lecturer/questions/sum-ints/screen_queue/current", json={"step": -5}).json()
        assert queue["current_entry_id"] == issue_entry, "stepping stops at the start of the queue"
        queue = client.post(f"/api/lecturer/screen_queue/{attempt_entry}/move", json={"index": 0}).json()
        assert [e["id"] for e in queue["entries"]] == [attempt_entry, issue_entry], queue
        assert queue["current_entry_id"] == issue_entry, "reordering keeps what's on screen"
        # Removing what's on screen shows the entry next to it.
        queue = client.delete(f"/api/lecturer/screen_queue/{issue_entry}").json()
        assert [e["id"] for e in queue["entries"]] == [attempt_entry] and queue["current_entry_id"] == attempt_entry, queue
        clusters = client.get("/api/lecturer/clusters", params={"question_id": "sum-ints"}).json()
        assert not any(c["raised"] for c in clusters), "removing an issue's entry unraises it"
        assert client.delete("/api/lecturer/screen_queue/999999").status_code == 404
        client.post(f"/api/lecturer/submissions/{correct_sub['id']}/show", json={"shown": True})
        assert len(client.get("/api/lecturer/questions/sum-ints/screen_queue").json()["entries"]) == 1, "no duplicate entries"
        r = client.post(f"/api/lecturer/submissions/{correct_sub['id']}/show", json={"shown": False})
        assert r.json() == [] and agg_mod.shown_examples("sum-ints") == [], r.text
        assert agg_mod.screen_position("sum-ints") is None
        assert client.post("/api/lecturer/submissions/999999/show", json={"shown": True}).status_code == 404
        print("Show single submission (correct code)            OK")

        # Hard-coded output: printing the visible example's answer used to pass
        # that test ("partially correct"). The example isn't graded any more, and
        # a program that never reads its input is its own issue type.
        r = client.post("/api/submit", json={"student_name": "Hardcoder", "question_id": "sum-ints", "source_code": "print(6)"})
        hard = r.json()
        # (This file's fake Judge0 prints the right sum for any unmarked code, so
        # print(6) "passes" every test here -- which shows the ignores_input check
        # catching even a fully passing hard-coded program.)
        assert hard["verdict"] == "incorrect", hard
        assert "never reads the input" in hard["feedback"], hard
        row = client.get(f"/api/lecturer/submissions/{hard['submission_id']}").json()
        assert row["exec_verdict"] == "ignores_input", row
        assert len(json_lib.loads(row["raw_test_results"])) == 5, "all tests still run and stored"
        issue = next(c for c in client.get("/api/lecturer/clusters", params={"question_id": "sum-ints"}).json()
                     if c["exec_verdict"] == "ignores_input")
        assert hard["submission_id"] in issue["submission_ids"], issue
        # Reading the input (even wrongly) is not flagged, and neither is open(0).
        for code in ("x = input()\nprint(6)", "print(sum(map(int, open(0).read().split())))"):
            r = client.post("/api/submit", json={"student_name": "Reader", "question_id": "sum-ints", "source_code": code})
            row = client.get(f"/api/lecturer/submissions/{r.json()['submission_id']}").json()
            assert row["exec_verdict"] != "ignores_input", (code, row)
        print("Hard-coded output: example ungraded, flagged as ignores_input   OK")

        # The student starter for file tasks points stdin at the task's file and
        # may define reading helpers -- neither counts as reading on its own.
        from backend.validation import reads_input
        redirect = 'import sys\nsys.stdin = open("numbers.txt")\n'
        helper = 'def read_numbers(name="numbers.txt"):\n    with open(name) as f:\n        return f.read().split()\n'
        assert not reads_input(redirect + "print(6)")
        assert not reads_input(helper + "print(6)")
        assert reads_input(redirect + "print(sum(int(x) for x in input().split()))")
        assert reads_input(helper + "print(sum(map(int, read_numbers())))")
        assert reads_input("import sys\nprint(sys.stdin.read())")
        assert reads_input("with open('numbers.txt') as f:\n    print(f.read())")
        assert reads_input("def go():\n    return input()\nprint(go())")
        print("reads_input: stdin redirect and unused helpers don't count   OK")

        # With the lecturer's starter known, its own top-level reading doesn't
        # count either -- but using what it read does.
        given = helper + "numbers = read_numbers()\n"
        assert not reads_input(given + "print(6)", "python", given)
        assert reads_input(given + "print(sum(map(int, numbers)))", "python", given)
        assert reads_input(given + "print(6)", "python", None), "unknown starter: never accuse"
        assert reads_input("print(6)\nx = input()\n", "python", "def unfinished(:\n"), "unparsable starter is ignored"
        # Opening a file only to write it isn't reading: a write_lines() helper
        # mustn't make a hard-coded answer look like it read the input.
        writer = 'def write_lines(name, lines):\n    with open(name, "w") as f:\n        f.write("\\n".join(lines))\n'
        assert not reads_input(writer + 'write_lines("out.txt", ["6"])')
        assert not reads_input('open("out.txt", mode="a").write("6")')
        assert reads_input('print(open("numbers.txt", "r").read())')
        assert reads_input('f = open("data.txt", "w+")\nprint(f.read())')
        assert reads_input('m = "w"\nprint(open("numbers.txt", m))'), "unknown mode: never accuse"
        print("reads_input: lecturer starter's own reading doesn't count, its results do   OK")

        # Output-signature grouping (aggregation.py's 2026-10-15 entry): two textually
        # different programs that print the same thing on every test case are one
        # sub-cluster, even though the diff signal alone would keep them apart -- and
        # the Label call is NOT shown their failing test (tried and reverted 2026-10-15,
        # see aggregation.py's module docstring).
        from backend import store as store_mod
        reference = store_mod.get_question_row("sum-ints")["reference_solution"]
        assert len(agg_mod._cluster_by_similarity(
            [{"id": 1, "source_code": BUG_D_INLINE_CODE}, {"id": 2, "source_code": BUG_D_LOOP_CODE}], reference
        )) == 2, "precondition: the diff signal alone must split these two shapes"
        calls_before = len(idun_chat_calls)
        d_ids = []
        for student, code in (("Mona", BUG_D_INLINE_CODE), ("Nils", BUG_D_LOOP_CODE)):
            r = client.post("/api/submit", json={"student_name": student, "question_id": "sum-ints", "source_code": code})
            assert r.status_code == 200 and r.json()["verdict"] == "incorrect", r.json()
            d_ids.append(r.json()["submission_id"])
        clusters = client.get("/api/lecturer/clusters", params={"question_id": "sum-ints"}).json()
        d_clusters = [c for c in clusters if set(d_ids) & set(c["submission_ids"])]
        assert len(d_clusters) == 1 and set(d_clusters[0]["submission_ids"]) == set(d_ids), d_clusters
        assert d_clusters[0]["count"] == 2, d_clusters
        assert len(idun_chat_calls) == calls_before + 1, "one Label call for the merged group"
        sent = json_lib.dumps(idun_chat_calls[-1])
        assert "what they all printed" not in sent, sent
        for leaked in ("Mona", "Nils", "bug_d_plus_ten"):
            assert leaked not in sent, (leaked, sent)
        print("Same output, different code -> one sub-cluster   OK ->", d_clusters[0]["submission_ids"])

        r = client.post(
            "/api/submit",
            json={"student_name": "X", "question_id": "does-not-exist", "source_code": "pass"},
        )
        assert r.status_code == 404, r.text
        print("Unknown question -> 404        OK")

        # These now serve the built React/TS bundle's HTML shell (see
        # frontend/README.md) -- content like "Submit" is rendered client-side,
        # not present in the served HTML, so this only checks the right shell
        # (via its <title>) and a bundled JS entrypoint come back.
        # Pages are served at clean paths (backend/main.py's _PAGES); the old
        # *.html URLs 301 to them, keeping the query string.
        r = client.get("/join")
        assert r.status_code == 200 and "Join a lecture" in r.text and 'id="root"' in r.text, r.status_code
        print("Static frontend (/join)        OK")

        r = client.get("/live")
        assert r.status_code == 200 and "Live dashboard" in r.text and 'id="root"' in r.text, r.status_code
        print("Static frontend (/live)        OK")

        r = client.get("/")
        assert r.status_code == 200 and 'id="root"' in r.text, r.status_code
        print("Static frontend (site root)    OK")

        r = client.get("/lecturer.html?question_id=sum-ints", follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == "/live?question_id=sum-ints", (r.status_code, r.headers)
        print("Old .html URL -> redirect      OK")

        r = client.get("/no-such-page")
        assert r.status_code == 404 and "Page not found" in r.text, r.status_code
        print("Unknown page -> 404 page       OK")

        _run_question_setup_checks(client)
        _run_lecture_dashboard_checks(client)


def _run_question_setup_checks(client):
    """Landing-page (question setup) flow: draft -> validate -> start -> live,
    plus the per-question config knobs (line_limit, extra_packages) and the
    lock-on-start rule -- see landing-page-scoping-decision.md."""
    r = client.post(
        "/api/lecturer/questions",
        json={
            "title": "Double It",
            "prompt": "Read one integer and print double it.",
            "language": "python",
            "test_cases": [
                {"stdin": "3\n", "expected_stdout": "6"},
                {"stdin": "10\n", "expected_stdout": "20"},
            ],
            "line_limit": 3,
            "extra_packages": [],
            "expected_students": 3,
        },
    )
    assert r.status_code == 200, r.text
    question = r.json()
    qid = question["id"]
    assert question["status"] == "draft" and question["validated"] is False, question
    print("POST /api/lecturer/questions   OK ->", qid)

    # Not yet live -- must not show up in the student-facing list, and a draft
    # question must reject submissions rather than silently grading them.
    assert qid not in [q["id"] for q in client.get("/api/questions").json()]
    r = client.post("/api/submit", json={"student_name": "X", "question_id": qid, "source_code": "pass"})
    assert r.status_code == 409, r.text
    print("Draft question hidden + rejects submissions   OK")

    # Validating without a reference solution is refused outright.
    r = client.post(f"/api/lecturer/questions/{qid}/validate")
    assert r.status_code == 400, r.text
    # Starting before validation is refused too.
    r = client.post(f"/api/lecturer/questions/{qid}/start")
    assert r.status_code == 400, r.text
    print("Validate/start blocked before a reference solution exists   OK")

    r = client.put(f"/api/lecturer/questions/{qid}", json={"reference_solution": DOUBLE_MARKER_CODE})
    assert r.status_code == 200, r.text
    assert r.json()["validated"] is False, r.json()  # editing config resets validation

    r = client.post(f"/api/lecturer/questions/{qid}/validate")
    assert r.status_code == 200, r.text
    assert r.json()["validated"] is True, r.json()
    print("Validation preview against reference solution   OK ->", r.json()["validated"])

    # Only edits that can change the check's outcome reset it: renaming the
    # question or changing its timing must not send the lecturer back to
    # "Check solution", while changing the tests (or re-sending them
    # unchanged, which isn't a change) is judged by content.
    question = client.get(f"/api/lecturer/questions/{qid}").json()
    r = client.put(f"/api/lecturer/questions/{qid}", json={"title": question["title"] + " (v2)", "duration_seconds": 900})
    assert r.json()["validated"] is True, r.json()
    r = client.put(f"/api/lecturer/questions/{qid}", json={"test_cases": question["test_cases"]})
    assert r.json()["validated"] is True, "same tests re-sent is not a change"
    changed = question["test_cases"] + [{"stdin": "21\n", "expected_stdout": "42"}]
    r = client.put(f"/api/lecturer/questions/{qid}", json={"test_cases": changed})
    assert r.json()["validated"] is False, "a changed test must reset the check"
    r = client.post(f"/api/lecturer/questions/{qid}/validate")
    assert r.json()["validated"] is True, r.json()
    print("Only validation-relevant edits reset the check   OK")

    # Starter code: what students find in their editor, written by the lecturer.
    # None means "the student page's default". It's part of the check: a starter
    # that already breaks a submission rule blocks the task, one that merely
    # doesn't run yet (a skeleton to complete) is only a heads-up.
    assert client.get(f"/api/lecturer/questions/{qid}").json()["starter_code"] is None
    r = client.put(f"/api/lecturer/questions/{qid}", json={"starter_code": "# a\n# b\n# c\n# d\n"})
    assert r.json()["validated"] is False, "a changed starter must reset the check"
    v = client.post(f"/api/lecturer/questions/{qid}/validate").json()
    assert all(t["passed"] for t in v["results"]), v
    assert v["validated"] is False and v["starter_problem"]["blocking"], v  # over line_limit=3
    assert "line limit" in v["starter_problem"]["message"], v

    client.put(f"/api/lecturer/questions/{qid}", json={"starter_code": "import numpy\n"})
    v = client.post(f"/api/lecturer/questions/{qid}/validate").json()
    assert v["validated"] is False and v["starter_problem"]["blocking"], v
    assert "package" in v["starter_problem"]["message"], v

    client.put(f"/api/lecturer/questions/{qid}", json={"starter_code": NAME_ERROR_MARKER + "\n"})
    v = client.post(f"/api/lecturer/questions/{qid}/validate").json()
    assert v["validated"] is True and v["starter_problem"]["blocking"] is False, v
    assert "NameError" in v["starter_problem"]["message"], v

    starter = "def double(n):\n    return n * 2\n"
    client.put(f"/api/lecturer/questions/{qid}", json={"starter_code": starter})
    v = client.post(f"/api/lecturer/questions/{qid}/validate").json()
    assert v["validated"] is True and v["starter_problem"] is None, v
    assert client.get(f"/api/lecturer/questions/{qid}").json()["starter_code"] == starter
    print("Starter code: stored, blocks on line limit / package, heads-up when it doesn't run   OK")

    r = client.post(f"/api/lecturer/questions/{qid}/start")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "live", r.json()
    print("POST .../start -> live   OK")

    # A live question is locked: no further config edits.
    r = client.put(f"/api/lecturer/questions/{qid}", json={"title": "Renamed"})
    assert r.status_code == 409, r.text
    print("Live question rejects further edits   OK")

    assert qid in [q["id"] for q in client.get("/api/questions").json()]

    r = client.post(
        "/api/submit", json={"student_name": "Grace", "question_id": qid, "source_code": DOUBLE_MARKER_CODE}
    )
    assert r.status_code == 200 and r.json()["verdict"] == "correct", r.text
    print("Submit against a newly-started question   OK")

    # line_limit=3 above: a 4-line submission is rejected before Judge0 ever
    # sees it, tagged with the specific reason so it's distinguishable from a
    # genuine wrong answer.
    r = client.post(
        "/api/submit",
        json={
            "student_name": "Grace",
            "question_id": qid,
            "source_code": "a = 1\nb = 2\nc = 3\nprint(a + b + c)",
        },
    )
    assert r.status_code == 200, r.text
    too_long_row = client.get(f"/api/lecturer/submissions?question_id={qid}").json()[0]
    assert too_long_row["rejection_reason"] == "too_long", too_long_row
    print("Per-question line_limit enforced   OK")

    # Default config is stdlib-only -- an import outside it is rejected the
    # same defensive-before-Judge0 way, distinct from a runtime ImportError.
    r = client.post(
        "/api/submit",
        json={"student_name": "Grace", "question_id": qid, "source_code": "import numpy\nprint(1)"},
    )
    assert r.status_code == 200, r.text
    pkg_row = client.get(f"/api/lecturer/submissions?question_id={qid}").json()[0]
    assert pkg_row["rejection_reason"] == "disallowed_package", pkg_row
    print("Package allow-list enforced   OK")

    # "End task now": time's up immediately, but the task stays live -- so it
    # still accepts the students' auto-submits and still serves the
    # "Show on full screen" examples -- rather than closing or advancing.
    r = client.post(f"/api/lecturer/questions/{qid}/end_now")
    assert r.status_code == 200 and r.json()["status"] == "live", r.text
    status = client.get("/api/lecture/status").json()
    assert status["question"]["id"] == qid and status["question"]["seconds_remaining"] == 0, status
    assert qid in [q["id"] for q in client.get("/api/questions").json()]  # still accepting submits
    assert client.post("/api/lecturer/questions/no-such-q/end_now").status_code == 404
    print("POST .../end_now -> time's up, still live   OK")

    # Even once time is up, queueing from the dashboard only appends: the
    # projector alone moves what's on screen (2026-11-18).
    from backend import store as store_mod
    grace_subs = [row for row in store_mod.all_submissions(qid) if row["student_name"] == "Grace"]
    for row in grace_subs[:2]:
        client.post(f"/api/lecturer/submissions/{row['id']}/show", json={"shown": True})
    queue = client.get(f"/api/lecturer/questions/{qid}/screen_queue").json()
    assert len(queue["entries"]) == 2 and queue["current_entry_id"] == queue["entries"][0]["id"], queue
    status = client.get("/api/lecture/status").json()
    assert status["shown_position"] == {"index": 0, "total": 2} and len(status["shown_examples"]) == 1, status
    for row in grace_subs[:2]:
        client.post(f"/api/lecturer/submissions/{row['id']}/show", json={"shown": False})
    print("Queueing after time's up doesn't move the screen   OK")

    # Live submission-progress counter (live-submission-progress-scoping-decision.md):
    # Grace's three submissions above (correct + two rejections) count as one
    # distinct student, not three.
    r = client.get(f"/api/lecturer/questions/{qid}/progress")
    assert r.status_code == 200, r.text
    progress = r.json()
    assert progress == {"submitted": 1, "expected": 3, "not_submitted": 2}, progress
    print("Progress counter dedups by student   OK ->", progress)

    r = client.post(
        "/api/submit", json={"student_name": "Henry", "question_id": qid, "source_code": DOUBLE_MARKER_CODE}
    )
    assert r.status_code == 200, r.text
    progress = client.get(f"/api/lecturer/questions/{qid}/progress").json()
    assert progress == {"submitted": 2, "expected": 3, "not_submitted": 1}, progress
    print("Progress counter updates on a new student   OK ->", progress)

    # sum-ints was seeded with no expected_students -- expected/not_submitted
    # must be None (not 0, which would misleadingly read as "everyone's in").
    progress = client.get("/api/lecturer/questions/sum-ints/progress").json()
    assert progress["expected"] is None and progress["not_submitted"] is None, progress
    print("Progress counter with no expected_students set   OK ->", progress)


def _run_lecture_dashboard_checks(client):
    """Home-dashboard flow: the seeded question's lecture is already active,
    so a second "New lecture" must be refused, "resume" info must be
    available, ending it must generalize the summary view to lecture_id, and
    archive/unarchive must hide/restore history without losing data."""
    r = client.get("/api/lecturer/lectures/active")
    assert r.status_code == 200, r.text
    active = r.json()
    assert active["lecture"] is not None, active
    assert isinstance(active["has_next_task"], bool), active
    seeded_lecture_id = active["lecture"]["id"]
    assert active["live_question_id"] is not None, active
    print("GET /api/lecturer/lectures/active     OK ->", active)

    # One active lecture already -- a second "New lecture" is refused.
    r = client.post("/api/lecturer/lectures", json={"label": None})
    assert r.status_code == 409, r.text
    print("POST /api/lecturer/lectures refused while one is active   OK")

    r = client.get("/api/lecturer/lectures")
    assert r.status_code == 200, r.text
    history = r.json()
    seeded_row = next(lec for lec in history if lec["id"] == seeded_lecture_id)
    assert seeded_row["task_count"] == 2, seeded_row  # sum-ints + double-it
    assert seeded_row["submitted_total"] > 0, seeded_row
    assert seeded_row["archived"] is False, seeded_row
    print("GET /api/lecturer/lectures (history)   OK ->", seeded_row)

    # A task authored for this lecture but never started -- ending the lecture
    # early must retire it, not leave it to resurface in the next lecture.
    r = client.post(
        "/api/lecturer/questions",
        json={"title": "Never Reached", "prompt": "p", "language": "python",
              "test_cases": [{"stdin": "", "expected_stdout": "x"}]},
    )
    assert r.status_code == 200, r.text
    leftover_qid = r.json()["id"]

    # "Next task" only moves the lecture on from its live task: from a finished
    # task's page (here, an earlier one) it must not start the next draft.
    from backend import store as store_mod
    done_qid = next(q["id"] for q in client.get("/api/lecturer/questions").json()
                    if q["status"] == "closed" and q.get("lecture_id") == seeded_lecture_id)
    r = client.post("/api/lecturer/lecture/next", json={"current_question_id": done_qid})
    assert r.status_code == 409, r.text
    assert store_mod.get_question_row(leftover_qid)["status"] == "draft"
    print("Next task from a finished task's page refused   OK")

    # Ending it generalizes straight to a lecture_id -- the home dashboard's
    # history-list link target, not just "whatever's most recent."
    r = client.post("/api/lecturer/lecture/finish", json={"current_question_id": None})
    assert r.status_code == 200, r.text
    finished = r.json()
    assert finished == {"finished": True, "lecture_id": seeded_lecture_id}, finished
    print("POST /api/lecturer/lecture/finish returns lecture_id   OK")

    # A past lecture's task page can't end (or advance) whatever lecture is active.
    r = client.post("/api/lecturer/lecture/finish", json={"current_question_id": done_qid})
    assert r.status_code == 409, r.text
    r = client.post("/api/lecturer/lecture/next", json={"current_question_id": done_qid})
    assert r.status_code == 409, r.text
    print("Past lecture's task can't finish/advance the lecture   OK")

    r = client.get(f"/api/lecturer/lecture/summary?lecture_id={seeded_lecture_id}")
    assert r.status_code == 200, r.text
    summary = r.json()
    assert summary["lecture_id"] == seeded_lecture_id, summary
    assert {t["question_id"] for t in summary["tasks"]} == {"sum-ints", "double-it"}, summary
    print("GET /api/lecturer/lecture/summary?lecture_id=   OK ->", summary["lecture_label"])

    # History page "Needs revisiting" (aggregation.lecture_review()): the lecture
    # just finished is in it, solved counts match the real submissions, every task
    # shares the lecture's participant count, and no student name is in the payload.
    r = client.get("/api/lecturer/lectures/review")
    assert r.status_code == 200, r.text  # not swallowed by /lectures/{lecture_id}
    reviews = r.json()
    seeded = next(rv for rv in reviews if rv["lecture_id"] == seeded_lecture_id)
    subs = client.get("/api/lecturer/submissions").json()
    names = {s["student_name"] for s in subs if s["question_id"] in ("sum-ints", "double-it")}
    assert seeded["students"] >= len(names), seeded
    for task in seeded["tasks"]:
        solved = {s["student_name"] for s in subs if s["question_id"] == task["question_id"] and s["verdict"] == "correct"}
        assert task["solved"] == len(solved) and task["students"] == seeded["students"], task
    rates = [t["solve_rate"] for t in seeded["tasks"]]
    assert rates == sorted(rates), "weakest task first"
    assert seeded["enough_data"] and abs(seeded["solve_rate"] - sum(rates) / len(rates)) < 1e-9, seeded
    sent = json_lib.dumps(reviews)
    assert not any(n in sent for n in names), "review must be aggregate only"
    ranked = [rv["solve_rate"] for rv in reviews if rv["enough_data"]]
    assert ranked == sorted(ranked), "worst lecture first"
    print("GET /api/lecturer/lectures/review (needs revisiting)   OK ->", round(seeded["solve_rate"], 2))

    # finish was called with current_question_id=None above, but the seeded
    # lecture's live task must still be closed rather than leak into the next.
    assert client.get("/api/lecture/status").json()["question"] is None
    leftover = client.get(f"/api/lecturer/questions/{leftover_qid}").json()
    assert leftover["status"] == "skipped" and leftover["lecture_id"] == seeded_lecture_id, leftover
    assert leftover_qid not in [q["id"] for q in client.get("/api/lecturer/questions").json()]
    print("Unstarted task retired as skipped when the lecture ends   OK")

    # No lecture active anymore -- "New lecture" now succeeds, and
    # start_question requires exactly this new one.
    r = client.get("/api/lecturer/lectures/active")
    assert r.json() == {"lecture": None, "live_question_id": None}, r.json()

    # Joining with nothing live gets a clear "no lecture" 404, not a
    # generic "wrong code" 403.
    r = client.post("/api/lecture/join", json={"code": "123456", "student_name": "Zoe"})
    assert r.status_code == 404, r.text
    print("POST /api/lecture/join with no active lecture   OK -> 404")

    r = client.post("/api/lecturer/lectures", json={"label": "Week 3 -- Recursion"})
    assert r.status_code == 200, r.text
    new_lecture = r.json()
    assert new_lecture["display_label"] == "Week 3 -- Recursion", new_lecture
    assert new_lecture["join_code"] and len(new_lecture["join_code"]) == 6, new_lecture
    assert new_lecture["lobby_opened_at"] is None, new_lecture  # not open yet -- just created
    print("POST /api/lecturer/lectures (New lecture)   OK ->", new_lecture)

    # Delete-while-not-started: a freshly created lecture with no question
    # ever tied to it (lobby not even opened yet) is safe to remove outright,
    # not just archive -- "created it, changed my mind before starting."
    r = client.delete(f"/api/lecturer/lectures/{new_lecture['id']}")
    assert r.status_code == 200 and r.json() == {"deleted": True}, r.text
    all_ids = {lec["id"] for lec in client.get("/api/lecturer/lectures?include_archived=true").json()}
    assert new_lecture["id"] not in all_ids, all_ids  # gone entirely, not just hidden
    assert client.get("/api/lecturer/lectures/active").json() == {"lecture": None, "live_question_id": None}
    print("DELETE not-yet-started lecture   OK -> gone entirely")

    r = client.post("/api/lecturer/lectures", json={"label": "Week 3 -- Recursion"})
    assert r.status_code == 200, r.text
    new_lecture = r.json()

    # A draft can be authored/validated before the lobby even opens (prep
    # ahead of class), but starting it is refused until the lobby is open --
    # and the right join code is refused too, for the same reason.
    r = client.post(
        "/api/lecturer/questions",
        json={
            "title": "Sum Again",
            "prompt": "Read space-separated integers and print their sum.",
            "language": "python",
            "test_cases": [{"stdin": "4 5\n", "expected_stdout": "9"}, {"stdin": "1 1\n", "expected_stdout": "2"}],
            # Matches fake_post's fallback branch (plain sum) -- see module docstring.
            "reference_solution": "print(sum(int(x) for x in input().split()))",
        },
    )
    assert r.status_code == 200, r.text
    qid = r.json()["id"]
    r = client.post(f"/api/lecturer/questions/{qid}/validate")
    assert r.status_code == 200 and r.json()["validated"] is True, r.text

    r = client.post("/api/lecture/join", json={"code": new_lecture["join_code"], "student_name": "Zoe"})
    assert r.status_code == 403, r.text
    print("POST /api/lecture/join refused before the lobby opens   OK -> 403")

    r = client.post(f"/api/lecturer/questions/{qid}/start")
    assert r.status_code == 400, r.text
    print("Starting a question before the lobby opens is refused   OK -> 400")

    # Delete-while-draft: add a throwaway draft, delete it, confirm it's
    # gone -- and confirm a *live* question can't be deleted the same way.
    r = client.post(
        "/api/lecturer/questions",
        json={
            "title": "Throwaway",
            "prompt": "p",
            "language": "python",
            "test_cases": [{"stdin": "1\n", "expected_stdout": "1"}],
        },
    )
    throwaway_id = r.json()["id"]
    r = client.delete(f"/api/lecturer/questions/{throwaway_id}")
    assert r.status_code == 200 and r.json() == {"deleted": True}, r.text
    assert client.get(f"/api/lecturer/questions/{throwaway_id}").status_code == 404
    print("DELETE draft question   OK")

    r = client.post(f"/api/lecturer/lectures/{new_lecture['id']}/open_lobby")
    assert r.status_code == 200, r.text
    opened = r.json()
    assert opened["lobby_opened_at"] is not None, opened
    print("POST .../open_lobby   OK ->", opened["lobby_opened_at"])

    # Opening it again is a no-op, not an error (see store.open_lobby's
    # idempotency docstring) -- the timestamp shouldn't move.
    r = client.post(f"/api/lecturer/lectures/{new_lecture['id']}/open_lobby")
    assert r.status_code == 200 and r.json()["lobby_opened_at"] == opened["lobby_opened_at"], r.text

    # A live question now can't be deleted.
    r = client.delete(f"/api/lecturer/questions/sum-ints")
    assert r.status_code == 409, r.text
    print("DELETE refused on a live question   OK -> 409")

    # Kahoot-style join gate, now that the lobby's open: right code lets a
    # student in and is counted, wrong code doesn't, and it's
    # case/whitespace-insensitive. A name can only be used once per lecture:
    # rejoining needs that name's token (same browser), and doesn't
    # double-count (see store.join_student's docstring).
    r = client.get(f"/api/lecturer/lectures/{new_lecture['id']}/joined_count")
    assert r.json() == {"joined": 0}, r.text

    r = client.post(
        "/api/lecture/join", json={"code": f"  {new_lecture['join_code']}  ", "student_name": "Grace"}
    )
    assert r.status_code == 200 and r.json()["lecture_id"] == new_lecture["id"], r.text
    grace_token = r.json()["token"]
    assert grace_token and r.json()["student_name"] == "Grace", r.text
    r = client.post("/api/lecture/join", json={"code": "000000", "student_name": "Grace"})
    assert r.status_code == 403, r.text
    r = client.post(
        "/api/lecture/join", json={"code": new_lecture["join_code"], "student_name": "Grace", "token": grace_token}
    )
    assert r.status_code == 200 and r.json()["token"] == grace_token, r.text  # same browser rejoining
    for name, token in (("Grace", None), ("grace ", None), ("Grace", "someone-elses-token")):
        r = client.post("/api/lecture/join", json={"code": new_lecture["join_code"], "student_name": name, "token": token})
        assert r.status_code == 409, (name, token, r.text)  # someone else taking Grace's name
    print("Join name taken (any case) refused; rejoin with own token gets the same identity   OK")
    r = client.post("/api/lecture/join", json={"code": new_lecture["join_code"], "student_name": "Henry"})
    assert r.status_code == 200, r.text

    r = client.get(f"/api/lecturer/lectures/{new_lecture['id']}/joined_count")
    assert r.json() == {"joined": 2}, r.text
    print("POST /api/lecture/join + joined_count   OK -> 2 distinct students, no double-count")

    r = client.post(f"/api/lecturer/questions/{qid}/start")
    assert r.status_code == 200, r.text
    assert r.json()["lecture_id"] == new_lecture["id"], r.json()
    print("Starting a question after the lobby opens   OK")

    # Student calls need a valid token for this lecture -- a name alone does nothing.
    body = {"question_id": qid, "source_code": "print(1)"}
    assert client.post("/api/submit", json=body).status_code == 401
    assert client.post("/api/submit", json=body, headers={"X-Student-Token": "made-up"}).status_code == 401
    other_lecture_token = client.student_token("Zoe", "sum-ints")  # joined the seeded lecture
    r = client.post("/api/submit", json=body, headers={"X-Student-Token": other_lecture_token})
    assert r.status_code == 403, r.text
    r = client.get("/api/lecture/attempts", params={"question_id": qid}, headers={"X-Student-Token": other_lecture_token})
    assert r.status_code == 403, r.text
    print("Student calls without a token, or with another lecture's, refused   OK")

    _run_activity_checks(client, qid)

    # Once a question's gone live, delete is refused -- there's real
    # history now, so archive is the only way to hide it.
    r = client.delete(f"/api/lecturer/lectures/{new_lecture['id']}")
    assert r.status_code == 409, r.text
    print("DELETE refused once a question has started   OK -> 409")

    # Archive hides a lecture from the default list without touching its
    # data, and can be undone.
    r = client.post(f"/api/lecturer/lectures/{seeded_lecture_id}/archive")
    assert r.status_code == 200 and r.json()["archived"] is True, r.text
    visible_ids = {lec["id"] for lec in client.get("/api/lecturer/lectures").json()}
    assert seeded_lecture_id not in visible_ids, visible_ids
    all_ids = {lec["id"] for lec in client.get("/api/lecturer/lectures?include_archived=true").json()}
    assert seeded_lecture_id in all_ids, all_ids
    r = client.get(f"/api/lecturer/lecture/summary?lecture_id={seeded_lecture_id}")
    assert r.status_code == 200 and len(r.json()["tasks"]) == 2, r.text  # data untouched
    print("Archive hides from default list, keeps data   OK")

    r = client.post(f"/api/lecturer/lectures/{seeded_lecture_id}/unarchive")
    assert r.status_code == 200 and r.json()["archived"] is False, r.text
    visible_ids = {lec["id"] for lec in client.get("/api/lecturer/lectures").json()}
    assert seeded_lecture_id in visible_ids, visible_ids
    print("Unarchive restores it to the default list   OK")

    r = client.get("/api/lecturer/stats/totals")
    assert r.status_code == 200, r.text
    totals = r.json()
    assert totals["lectures_run"] >= 2, totals
    assert totals["total_submissions"] >= 1, totals
    print("GET /api/lecturer/stats/totals   OK ->", totals)


def _run_activity_checks(client, qid):
    """Editor heartbeat -> lecturer active/idle/away status + automatic idle
    nudge (class-progress-visualization-decision.md). Grace and Henry joined
    this lecture above; idle time is simulated by backdating timestamps."""
    from backend import store

    def backdate(column, minutes, name="Grace"):
        conn = store._connect()
        conn.execute(
            f"UPDATE student_activity SET {column} = datetime('now', ?) WHERE question_id = ? AND student_name = ?",
            (f"-{minutes} minutes", qid, name),
        )
        conn.commit()
        conn.close()

    def beat(edited=False, name="Grace"):
        r = client.post("/api/lecture/activity", json={"student_name": name, "question_id": qid, "edited": edited})
        assert r.status_code == 200, r.text
        return r.json()["nudge"]

    def status_of(name):
        rows = client.get(f"/api/lecturer/questions/{qid}/activity").json()
        return next(r for r in rows if r["student_name"] == name)

    assert store.get_question_row(qid)["idle_nudge_seconds"] == 180

    assert beat() is None
    assert status_of("Grace")["status"] == "active", status_of("Grace")
    henry = status_of("Henry")  # joined, never opened the editor
    assert henry["status"] == "away" and henry["idle_seconds"] is None, henry
    print("Activity heartbeat + joined-but-silent student   OK")

    backdate("first_seen_at", 5)
    nudge = beat()
    assert nudge and "hand up" in nudge, nudge
    assert beat() is None  # once per idle stretch, not every heartbeat
    grace = status_of("Grace")
    assert grace["status"] == "idle" and grace["nudged"], grace
    print("Idle student nudged once   OK ->", grace)

    assert beat(edited=True) is None
    assert status_of("Grace")["status"] == "active"
    backdate("last_edit_at", 5)
    assert beat(), "typing should reset the nudge so a later idle stretch earns a new one"
    print("Typing resets the nudge   OK")

    backdate("last_seen_at", 2)
    assert status_of("Grace")["status"] == "away", status_of("Grace")
    print("Missed heartbeats -> away   OK")

    # No nudge, and nothing recorded, for a question that isn't live.
    r = client.post(
        "/api/lecture/activity", json={"student_name": "Grace", "question_id": "no-such-q", "edited": True}
    )
    assert r.status_code == 200 and r.json() == {"nudge": None}, r.text
    print("Heartbeat for a non-live question ignored   OK")



def _run_test_file_checks(client):
    """Test cases with attached data files (backend/test_files.py): sent to Judge0
    per test, size/name limits, and what students may see while the task runs
    versus once time is up. Also the student-only attempts endpoint and the
    traceback rule that keeps hidden tests' data out of the student's feedback."""
    active = client.get("/api/lecturer/lectures/active").json()["lecture"]
    if active:
        client.post("/api/lecturer/lecture/finish", json={})
    lecture = client.post("/api/lecturer/lectures", json={"label": "Files"}).json()
    lecture = client.post(f"/api/lecturer/lectures/{lecture['id']}/open_lobby").json()

    hidden_content = "10 20 30 40 SECRET-HIDDEN-DATA"
    hidden_numbers = "10 20 30 40\n"
    base = {
        "title": "Sum the file",
        "prompt": "Print the sum of the numbers in numbers.txt.",
        "language": "python",
        "reference_solution": FILE_SUM_CODE,
        "duration_seconds": 600,
    }

    def create(test_cases):
        return client.post("/api/lecturer/questions", json={**base, "test_cases": test_cases})

    def case(content, expected, name="numbers.txt"):
        return {"stdin": "", "expected_stdout": expected, "files": [{"name": name, "content": content}]}

    # Limits: bad names, the grader's own names, duplicates, > 1 MB.
    for bad_name in ["../etc/passwd", "/abs.txt", ".hidden", "a b.txt", "script.py", "data/run"]:
        r = create([case("1 2 3", "6", bad_name), case(hidden_numbers, "100")])
        assert r.status_code == 400, (bad_name, r.status_code, r.text)
    dup = {"stdin": "", "expected_stdout": "6", "files": [{"name": "a.txt", "content": "1"}, {"name": "a.txt", "content": "2"}]}
    assert create([dup, case(hidden_numbers, "100")]).status_code == 400
    assert create([case("1" * 1_000_001, "1"), case(hidden_numbers, "100")]).status_code == 400
    print("Test files: name and 1 MB limits enforced   OK")

    q = create([case("1 2 3\n", "6"), case(hidden_numbers, "100"), {"stdin": "", "expected_stdout": "15",
               "files": [{"name": "numbers.txt", "content": "5 5 5\n"}, {"name": "data/notes.txt", "content": "x"}]}])
    assert q.status_code == 200, q.text
    qid = q.json()["id"]
    file_runs.clear()
    v = client.post(f"/api/lecturer/questions/{qid}/validate").json()
    assert v["validated"], v
    assert file_runs == [["numbers.txt"], ["numbers.txt"], ["data/notes.txt", "numbers.txt"]], file_runs
    assert all("files" not in r for r in v["results"]), "file contents must not be copied into test results"
    print("Test files: each test's own files sent to Judge0   OK")

    detail = client.get(f"/api/lecturer/questions/{qid}").json()
    assert detail["test_cases"][1]["files"] == [{"name": "numbers.txt", "size": len(hidden_numbers)}], detail
    full = client.get(f"/api/lecturer/questions/{qid}", params={"include_files": True}).json()
    assert full["test_cases"][1]["files"][0]["content"] == hidden_numbers
    print("Test files: polled question detail sends names/sizes, include_files sends content   OK")

    assert client.post(f"/api/lecturer/questions/{qid}/start").status_code == 200
    client.post("/api/lecture/join", json={"code": lecture["join_code"], "student_name": "Fia"})
    client.post("/api/lecture/join", json={"code": lecture["join_code"], "student_name": "Gus"})

    status = client.get("/api/lecture/status").json()
    assert status["question"]["id"] == qid
    assert status["question"]["example"]["files"] == [{"name": "numbers.txt", "size": 6}], status
    assert status["question"]["files"] == [{"test": 0, "name": "numbers.txt", "size": 6}], status
    assert "SECRET" not in json_lib.dumps(status) and "10 20 30 40" not in json_lib.dumps(status)
    url = f"/api/lecture/questions/{qid}/tests/{{}}/files/{{}}"
    r = client.get(url.format(0, "numbers.txt"))
    assert r.status_code == 200 and r.text == "1 2 3\n", (r.status_code, r.text)
    assert client.get(url.format(1, "numbers.txt")).status_code == 403
    assert client.get(url.format(2, "data/notes.txt")).status_code == 403
    assert client.get(url.format(0, "nope.txt")).status_code == 404
    print("Test files: students see only the example's files while the task runs   OK")

    ok = client.post("/api/submit", json={"student_name": "Fia", "question_id": qid, "source_code": FILE_SUM_CODE}).json()
    assert ok["verdict"] == "correct", ok
    leak = client.post("/api/submit", json={"student_name": "Gus", "question_id": qid, "source_code": FILE_LEAK_CODE}).json()
    assert leak["verdict"] == "partially_correct", leak  # crashes on test 2 only; test 3 has 3 numbers
    assert leak["traceback"] is None and leak["hidden_crash"] and leak["hidden_error"] == "ValueError", leak
    assert "10 20 30 40" not in json_lib.dumps(leak), "hidden file content leaked into the student's feedback"
    print("Hidden-test crash: error type only, no traceback   OK ->", leak["hidden_error"])

    crash = client.post("/api/submit", json={"student_name": "Gus", "question_id": qid,
                                             "source_code": NAME_ERROR_MARKER + "\nprint(open('x'))"}).json()
    assert crash["traceback"] and "NameError" in crash["traceback"] and not crash["hidden_crash"], crash
    print("Example-test crash: full traceback still shown   OK")

    mine = client.get("/api/lecture/attempts", params={"question_id": qid, "student_name": "Gus"}).json()
    assert [a["attempt_number"] for a in mine] == [2, 1], mine
    assert set(mine[0]) == {"id", "attempt_number", "counted", "not_counted_reason", "verdict", "tests_passed",
                         "tests_total", "created_at", "feedback"}, mine[0]
    assert "SECRET" not in json_lib.dumps(mine)
    print("Student attempts endpoint: own attempts only, no test data   OK")

    assert client.post(f"/api/lecturer/questions/{qid}/end_now").status_code == 200
    status = client.get("/api/lecture/status").json()
    assert [(f["test"], f["name"]) for f in status["question"]["files"]] == [
        (0, "numbers.txt"), (1, "numbers.txt"), (2, "numbers.txt"), (2, "data/notes.txt")], status["question"]["files"]
    r = client.get(url.format(1, "numbers.txt"))
    assert r.status_code == 200 and r.text == hidden_numbers
    print("Test files: every test's files open once time is up   OK")

    # A plain stdin question (no files) is unchanged: no additional_files sent.
    file_runs.clear()
    plain = client.post("/api/lecturer/questions", json={**base, "reference_solution": FILE_SUM_CODE, "test_cases": [
        {"stdin": "", "expected_stdout": "0"}, {"stdin": "", "expected_stdout": "0"}]}).json()
    client.post(f"/api/lecturer/questions/{plain['id']}/validate")
    assert file_runs == [[], []], file_runs
    print("Questions without files: nothing attached   OK")



def _run_output_file_checks(client):
    """A question graded on a file the program writes (output_file) instead of
    what it prints: runs go through Judge0's multi-file mode with the program,
    the test's files and a run script; the file's content is what's graded."""
    writes = "s = sum(int(x) for x in open('numbers.txt').read().split())\nprint('debug')\nopen('result.txt', 'w').write(str(s))"
    prints = "print(sum(int(x) for x in open('numbers.txt').read().split()))"
    tests = [
        {"stdin": "", "expected_stdout": "6", "files": [{"name": "numbers.txt", "content": "1 2 3\n"}]},
        {"stdin": "", "expected_stdout": "100", "files": [{"name": "numbers.txt", "content": "10 20 30 40\n"}]},
    ]
    base = {"title": "Write the sum", "prompt": "Write the sum of numbers.txt to result.txt.", "language": "python",
            "reference_solution": writes, "duration_seconds": 600, "test_cases": tests}

    for bad in ["run", "../out.txt", "numbers.txt"]:
        r = client.post("/api/lecturer/questions", json={**base, "output_file": bad})
        assert r.status_code == 400, (bad, r.status_code, r.text)
    print("Output file: name rules (reserved, path, clash with a test file)   OK")

    q = client.post("/api/lecturer/questions", json={**base, "output_file": " result.txt "})
    assert q.status_code == 200 and q.json()["output_file"] == "result.txt", q.text
    qid = q.json()["id"]
    output_runs.clear()
    v = client.post(f"/api/lecturer/questions/{qid}/validate").json()
    assert v["validated"], v
    assert [r["stdout"] for r in v["results"]] == ["6\n", "100\n"], v["results"]
    assert all(r["printed_stdout"] == "debug\n" and not r["output_file_missing"] for r in v["results"]), v["results"]
    assert output_runs[0]["names"] == ["numbers.txt", "run", "script.py"], output_runs
    print("Output file: graded on result.txt, printed output kept apart   OK")

    assert client.post(f"/api/lecturer/questions/{qid}/start").status_code == 200
    status = client.get("/api/lecture/status").json()
    assert status["question"]["id"] == qid and status["question"]["output_file"] == "result.txt", status["question"]

    ok = client.post("/api/submit", json={"student_name": "Hal", "question_id": qid, "source_code": writes}).json()
    assert ok["verdict"] == "correct", ok
    missing = client.post("/api/submit", json={"student_name": "Ivy", "question_id": qid, "source_code": prints}).json()
    assert missing["verdict"] == "incorrect" and "didn't create result.txt" in missing["feedback"], missing
    rows = client.get("/api/lecturer/submissions", params={"question_id": qid}).json()
    assert {r["student_name"]: r["exec_verdict"] for r in rows} == {"Hal": "pass", "Ivy": "missing_output_file"}, rows
    clusters = client.get("/api/lecturer/clusters", params={"question_id": qid}).json()
    assert any(c["exec_verdict"] == "missing_output_file" for c in clusters), clusters
    print("Output file: program that only prints gets 'didn't create result.txt'   OK")

    # Plain questions are unchanged: no multi-file runs.
    output_runs.clear()
    plain = client.post("/api/lecturer/questions", json={**base, "title": "Plain", "reference_solution": prints,
                                                         "test_cases": tests}).json()
    assert plain["output_file"] is None
    client.post(f"/api/lecturer/questions/{plain['id']}/validate")
    assert output_runs == [], output_runs
    print("Questions without an output file: normal runs   OK")


if __name__ == "__main__":
    main()
