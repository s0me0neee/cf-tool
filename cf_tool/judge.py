"""cf test: run the built code on each test, compare what it prints with the
answer, and report.

Outputs are compared the way Codeforces' usual checker compares them: word
by word, so spaces and line breaks don't matter. What the statement allows
widens that (cf get saved it, see check_for): numbers within an error, any
letter case. When it accepts any right answer, an output unlike the
sample's is marked as differing (?), not as wrong. --strict compares trimmed
lines instead, and a checker program (run as `checker input output answer`,
testlib's order) decides by itself.
An interactive problem runs against an interactor (`interactor input
output`), whose exit code is the verdict.

The results are kept by the code's hash, so cf submit can tell when this
exact code failed its tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from rich.text import Text

from cf_tool import paths, process, ui, views
from cf_tool.build import Program
from cf_tool.errors import CFError
from cf_tool.workspace import ProblemInfo, Test

DEFAULT_TIMEOUT = 10.0  # seconds a test may run when the time limit is unknown
CHECKER_TIMEOUT = 60.0  # seconds
RESULTS_KEPT = 200  # code versions whose results are remembered
DIFFERS = "differs"  # a verdict: unlike the sample's answer, where any right one is accepted
SLOW = "slow"  # a verdict: the right output, but over the time or memory limit


def timeout_for(time_limit: float | None) -> float:
    """Seconds a test may run before it is stopped: a few times the limit."""
    if time_limit is None:
        return DEFAULT_TIMEOUT
    return max(3 * time_limit, time_limit + 2)  # NOTE: a slower machine than the judge's passes


# ┌──────────────────────────────────────────────────────────┐
# │                       Comparison                         │
# └──────────────────────────────────────────────────────────┘


@dataclass(frozen=True)
class Check:
    """How a test's output is compared with its answer."""

    epsilon: float | None = None  # numbers within this, absolute or relative
    ignore_case: bool = False
    strict: bool = False  # trimmed lines, not words
    checker: Program | None = None  # a built checker that decides instead
    any_answer: bool = False  # the answer is one of the right ones: another isn't wrong

    def describe(self) -> str:
        """What this check accepts beyond the exact words of the answer; ""
        when nothing."""
        if self.checker is not None:
            return f"Judging with {self.checker.label}"
        allowed = []
        if self.strict:
            allowed.append("only the answer's exact lines")
        if self.epsilon is not None:
            allowed.append(f"numbers within {self.epsilon:g}")
        if self.ignore_case:
            allowed.append("any letter case")
        text = "Accepting " + " and ".join(allowed) if allowed else ""
        if self.any_answer:
            note = "Any right answer is accepted, so an output unlike the sample's is marked ?"
            text = f"{text}. {note}" if text else note
        return text


def check_for(
    info: ProblemInfo | None,
    *,
    epsilon: float | None = None,
    ignore_case: bool = False,
    strict: bool = False,
    exact: bool = False,
    checker: Program | None = None,
) -> Check:
    """How to compare: the options given win; unless exact, what the
    statement allows (saved by cf get) fills in the rest."""
    if checker is not None:
        return Check(checker=checker)
    any_answer = False
    if not exact and info is not None:
        epsilon = info.epsilon if epsilon is None else epsilon
        ignore_case = ignore_case or info.ignore_case
        any_answer = info.any_answer
    return Check(epsilon=epsilon, ignore_case=ignore_case, strict=strict, any_answer=any_answer)


def trimmed(text: str) -> str:
    """Each line without its surrounding spaces, and no blank lines at the end."""
    return "".join(line.strip() + "\n" for line in text.rstrip().splitlines())


_NUMBER_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _words_match(got: str, want: str, epsilon: float) -> bool:
    """An output word against the answer's: numbers within epsilon, absolute
    or relative (as testlib checks them), anything else exactly."""
    if _NUMBER_RE.fullmatch(got) and _NUMBER_RE.fullmatch(want):
        return abs(float(got) - float(want)) <= epsilon * max(1.0, abs(float(want))) + 1e-15
    return got == want


def same_output(out: str, ans: str, check: Check) -> bool:
    """Whether out counts as ans:
    - strict: the same trimmed lines
    - with an epsilon: word by word, numbers within it
    - otherwise: the same words
    each in any letter case when allowed"""
    if check.ignore_case:
        out, ans = out.lower(), ans.lower()
    if check.strict:
        return trimmed(out) == trimmed(ans)
    got, want = out.split(), ans.split()
    if check.epsilon is None:
        return got == want
    return len(got) == len(want) and all(
        _words_match(g, w, check.epsilon) for g, w in zip(got, want)
    )


def testlib_verdict(result: process.Result, role: str) -> str:
    """What a testlib checker's or interactor's way of ending says about the
    output: "" (right), "wrong answer", "the checker failed" (its own bug), ..."""
    if result.ok:
        return ""
    if result.status == process.TIMEOUT:
        return f"the {role} ran over {result.timeout:g}s"
    if result.status == process.EXIT and result.code in (1, 2):
        return "wrong answer" if result.code == 1 else "presentation error"
    if result.status == process.EXIT and result.code == 3:
        return f"the {role} failed"
    return f"the {role}'s {result.reason()}"


def run_checker(checker: Program, test: Test, output: bytes) -> tuple[str, str]:
    """The checker's verdict on output ("" when right; testlib's exit codes)
    and what it said. A test without an answer gets an empty one."""
    fd, out_name = tempfile.mkstemp(prefix="cf-output-", suffix=".txt")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(output)
        answer = str(test.answer) if test.answer is not None else os.devnull
        result = process.run(
            [*checker.argv(), str(test.input), out_name, answer],
            cwd=checker.source.parent,
            timeout=CHECKER_TIMEOUT,
        )
    finally:
        try:
            os.unlink(out_name)
        except OSError:
            pass
    said = (result.stderr or result.stdout).decode(errors="replace").strip()
    return testlib_verdict(result, "checker"), said


# ┌──────────────────────────────────────────────────────────┐
# │                         Reports                          │
# └──────────────────────────────────────────────────────────┘


def format_memory(num_bytes: float) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / 1024 / 1024:.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{int(num_bytes)} B"


def over_limits(result: process.Result, info: ProblemInfo | None) -> tuple[bool, bool]:
    """Whether the run went over (the time limit, the memory limit)."""
    time_limit = info.time_limit if info else None
    memory_limit = info.memory_limit if info else None
    return (
        time_limit is not None and result.cpu > time_limit,
        memory_limit is not None and result.memory > memory_limit * 1024 * 1024,
    )


def _usage(result: process.Result, info: ProblemInfo | None) -> list[tuple[str, str]]:
    """Styled "  0.012s  3.1 MB" for a verdict line, flagged over a limit."""
    time_limit = info.time_limit if info else None
    memory_limit = info.memory_limit if info else None
    over_time, over_memory = over_limits(result, info)
    parts = [("  ", ""), (f"{result.cpu:.3f}s", "yellow" if over_time else "dim")]
    if result.memory:
        memory = format_memory(result.memory).rjust(8)  # NOTE: lines up across tests
        parts += [("  ", ""), (memory, "yellow" if over_memory else "dim")]
    if over_time:
        parts.append((f"  over the {time_limit:g}s limit", "yellow"))
    if over_memory:
        parts.append((f"  over the {memory_limit} MB limit", "yellow"))
    return parts


def _verdict(width: int, mark: str, style: str, test: Test, *rest: tuple[str, str]) -> None:
    """A test's verdict line; width: the longest test name, so columns line up."""
    ui.line((f"{mark} ", style), (test.name.ljust(width), "bold"), *rest)


def _detail(renderable) -> None:
    """Something about the test just above, behind a │ bar under its verdict."""
    ui.console.print(views.Gutter(renderable))


def _detail_line(label: str, message: str) -> None:
    _detail(Text.assemble((label, ui.ERROR), message))


def _show_stderr(result: process.Result) -> None:
    """What a program wrote to stderr, if anything (debug prints, a crash's message)."""
    message = result.stderr.decode(errors="replace")
    if message.strip():
        _detail(views.program_stderr(message))


def _passed(width: int, test: Test, result: process.Result, info, said: str) -> bool | str:
    """The verdict line of a right output; SLOW when the run was over a limit
    (the judge would stop it there), else True."""
    note = [(f"  {said.splitlines()[0]}", "dim")] if said else []
    slow = any(over_limits(result, info))
    mark = ("!", "yellow") if slow else ("✓", "green")
    _verdict(width, *mark, test, *_usage(result, info), *note)
    _show_stderr(result)
    return SLOW if slow else True


def _keep_answer(test: Test, output: str) -> None:
    """--accept: the output becomes the test's answer."""
    answer = test.input.with_suffix(".ans")
    if test.input.name.startswith("in") and test.input.suffix == ".txt":
        answer = test.input.with_name(f"ans{test.name}.txt")  # NOTE: cf-tool 0.3's names
    answer.write_text(output, encoding="utf-8", newline="")
    ui.green(f"Kept the output as the answer: {answer.name}")


def _show_failure(result: process.Result) -> None:
    """What a program printed before it failed: its output and its stderr."""
    output = result.stdout.decode(errors="replace")
    if output.strip():
        _detail(views.program_output(output))
    _show_stderr(result)


# ┌──────────────────────────────────────────────────────────┐
# │                         Running                          │
# └──────────────────────────────────────────────────────────┘


def run_test(
    program: Program,
    test: Test,
    *,
    info: ProblemInfo | None = None,
    check: Check = Check(),
    accept: bool = False,
    width: int = 0,
) -> bool | str | None:
    """Run one test and print its verdict; returns whether it passed, None
    when it has no answer to pass (and no checker), SLOW when it passed over
    a limit, DIFFERS when it may well be right:
    - output that counts as the answer: passed, with time and memory
    - running past its timeout: time limit exceeded
    - printing past the output limit: output limit exceeded
    - a crash or an exit code other than 0: runtime error, with what it printed
    - no answer: its output is shown (and kept as the answer with accept)
    - other output where any right answer is accepted: differs (?), shown
      beside the answer
    - other output: wrong answer, with output and answer side by side"""
    timeout = timeout_for(info.time_limit if info else None)
    result = program.run(stdin=test.input, timeout=timeout)
    if result.status == process.TIMEOUT:
        _verdict(
            width, "✗", "red", test, ("  time limit exceeded", "red"), (f" ({result.reason()})", "")
        )
        _show_stderr(result)
        return False
    if result.status == process.OUTPUT:
        _verdict(
            width,
            "✗",
            "red",
            test,
            ("  output limit exceeded", "red"),
            (f" ({result.reason()})", ""),
        )
        _show_stderr(result)
        return False
    usage = _usage(result, info)
    if not result.ok:
        _verdict(
            width,
            "✗",
            "red",
            test,
            *usage,
            ("  runtime error", "red"),
            (f" ({result.reason()})", ""),
        )
        _show_failure(result)
        return False
    output = result.stdout.decode(errors="replace")
    if test.answer is None and check.checker is None:
        _verdict(width, "•", "cyan", test, *usage, ("  no answer to compare with", "dim"))
        _detail(views.program_output(output))
        _show_stderr(result)
        if accept:
            _keep_answer(test, output)
        return None
    answer_text = test.answer.read_text(encoding="utf-8", errors="replace") if test.answer else ""
    if check.checker is not None:
        # NOTE: also without an answer: a checker may judge the output alone
        verdict, said = run_checker(check.checker, test, result.stdout)
    else:
        verdict, said = "" if same_output(output, answer_text, check) else "wrong answer", ""
    if not verdict:
        passed = _passed(width, test, result, info, said)
        if accept and test.answer is None:
            _keep_answer(test, output)
        return passed
    differs = check.any_answer and check.checker is None
    if differs:
        _verdict(
            width, "?", "yellow", test, *usage, ("  differs from the sample's answer", "yellow")
        )
    else:
        _verdict(width, "✗", "red", test, *usage, (f"  {verdict}", "red"))
    if said:
        _detail_line("checker: ", said)
    _show_stderr(result)
    if test.answer is None:
        _detail(views.program_output(output))
        return False
    sample_input = test.input.read_text(encoding="utf-8", errors="replace")
    cases = info.sample_cases(test.name) if info else None
    if check.strict or check.checker is not None:
        out_lines, ans_lines = trimmed(output).splitlines(), trimmed(answer_text).splitlines()
    else:
        out_lines, ans_lines = output.strip().splitlines(), answer_text.strip().splitlines()
    _detail(
        views.failed_sample(
            sample_input,
            out_lines,
            ans_lines,
            cases,
            lambda o, a: (
                same_output(o, a, check) if check.checker is None else o.strip() == a.strip()
            ),
        )
    )
    return DIFFERS if differs else False


def run_interactive(
    program: Program,
    interactor: Program,
    test: Test,
    *,
    info: ProblemInfo | None = None,
    width: int = 0,
) -> bool | str:
    """Run one test of an interactive problem against the interactor and
    print the verdict; returns whether it passed (SLOW: over a limit). The interactor gets the
    test's input and answer files, and its exit code is the verdict."""
    timeout = timeout_for(info.time_limit if info else None)
    fd, out_name = tempfile.mkstemp(prefix="cf-interactor-", suffix=".txt")
    os.close(fd)
    try:
        extra = [str(test.input), out_name] + ([str(test.answer)] if test.answer else [])
        solution, judge = process.interact(
            program.argv(),
            [*interactor.argv(), *extra],
            cwd=interactor.source.parent,
            solution_cwd=program.source.parent,
            timeout=timeout,
            big_stack=program.setup.big_stack,
        )
    finally:
        try:
            os.unlink(out_name)
        except OSError:
            pass
    said = judge.stderr.decode(errors="replace").strip()
    usage = _usage(solution, info)
    if judge.status == process.TIMEOUT and solution.status == process.TIMEOUT:
        _verdict(
            width,
            "✗",
            "red",
            test,
            ("  time limit exceeded", "red"),
            (f" ({solution.reason()})", ""),
        )
        _show_stderr(solution)
        return False
    if judge.status == process.TIMEOUT:
        _verdict(width, "✗", "red", test, *usage, ("  the interactor waited for more", "red"))
        _show_stderr(solution)
        return False
    if not judge.ok:  # NOTE: its verdict comes first: it may be why the solution failed
        verdict = testlib_verdict(judge, "interactor")
        _verdict(width, "✗", "red", test, *usage, (f"  {verdict}", "red"))
        if said:
            _detail_line("interactor: ", said)
        _show_stderr(solution)
        return False
    if solution.status == process.TIMEOUT:
        _verdict(width, "✗", "red", test, ("  didn't end after the interactor finished", "red"))
        _show_stderr(solution)
        return False
    if not solution.ok:
        _verdict(
            width,
            "✗",
            "red",
            test,
            *usage,
            ("  runtime error", "red"),
            (f" ({solution.reason()})", ""),
        )
        _show_failure(solution)
        return False
    return _passed(width, test, solution, info, said)


@dataclass
class Summary:
    passed: list[str]
    failed: list[str]
    ran: list[str]  # tests without an answer
    differs: list[str] = field(default_factory=list)  # unlike the answer, maybe right
    slow: list[str] = field(default_factory=list)  # right, but over the time or memory limit


def run_tests(
    program: Program,
    tests: Sequence[Test],
    *,
    info: ProblemInfo | None = None,
    check: Check = Check(),
    accept: bool = False,
    interactor: Program | None = None,
) -> Summary:
    """Run the tests one by one, then print how many passed; returns which
    passed, which didn't, which differ where any right answer goes, and
    which passed over a limit."""
    summary = Summary([], [], [])
    if check.describe():
        ui.line((check.describe(), "dim"))
    width = max((len(t.name) for t in tests), default=0)
    for test in tests:
        try:
            if interactor is not None:
                verdict: bool | str | None = run_interactive(
                    program, interactor, test, info=info, width=width
                )
            else:
                verdict = run_test(
                    program, test, info=info, check=check, accept=accept, width=width
                )
        except CFError as e:
            ui.red(f"{test.name}: {e}")
            verdict = False
        verdicts = {
            True: summary.passed,
            False: summary.failed,
            None: summary.ran,
            DIFFERS: summary.differs,
            SLOW: summary.slow,
        }
        verdicts[verdict].append(test.name)
    passed = len(summary.passed) + len(summary.slow)
    judged = passed + len(summary.failed) + len(summary.differs)
    if judged:
        if summary.failed or summary.differs:
            text = f"{passed} of {judged} passed"
        else:
            text = f"All {judged} passed"
        parts = [(text, "bold")]
        if summary.failed:
            parts.append((f" · failed: {_names(summary.failed)}", "red"))
        if summary.slow:
            parts.append((f" · over the limits: {_names(summary.slow)}", "yellow"))
        if summary.differs:
            # NOTE: not wrong for sure: any right answer is accepted
            parts.append(
                (f" · differ from the samples (check them): {_names(summary.differs)}", "yellow")
            )
        if summary.ran:
            parts.append((f" · no answer: {_names(summary.ran)}", "dim"))
        if summary.failed:
            mark = ("✗ ", "red bold")
        elif summary.differs:
            mark = ("? ", "yellow bold")
        else:
            mark = ("! ", "yellow bold") if summary.slow else ("✓ ", "green bold")
        ui.console.print()
        ui.line(mark, *parts)
    return summary


def _names(tests: list[str], shown: int = 10) -> str:
    """Test names for the summary: the first few, then how many more."""
    more = f" and {len(tests) - shown} more" if len(tests) > shown else ""
    return " ".join(tests[:shown]) + more


# ┌──────────────────────────────────────────────────────────┐
# │                Remembered results, watching              │
# └──────────────────────────────────────────────────────────┘


def _code_key(source: Path) -> str:
    return hashlib.sha256(source.read_bytes()).hexdigest()[:32]


def remember(source: Path, summary: Summary) -> None:
    """Keep how this exact code did on its tests (for cf submit's warning)."""
    path = paths.STATE_DIR / "results.json"
    try:
        results = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(results, dict):
            results = {}
    except (OSError, ValueError):
        results = {}
    try:
        key = _code_key(source)
    except OSError:
        return
    results.pop(key, None)
    results[key] = {
        "failed": summary.failed,
        "passed": summary.passed,
        "differs": summary.differs,
        "slow": summary.slow,
        "when": time.time(),
    }
    kept = dict(list(results.items())[-RESULTS_KEPT:])
    try:
        paths.write_atomic(path, json.dumps(kept) + "\n")
    except OSError:
        pass


def failed_tests(source: Path) -> list[str]:
    """The tests this exact code failed when last tested; [] when it passed
    them or wasn't tested."""
    return _remembered(source, "failed")


def slow_tests(source: Path) -> list[str]:
    """The tests this exact code passed over the time or memory limit when last tested."""
    return _remembered(source, "slow")


def _remembered(source: Path, kind: str) -> list[str]:
    try:
        results = json.loads((paths.STATE_DIR / "results.json").read_text(encoding="utf-8"))
        entry = results.get(_code_key(source)) or {}
        return [str(name) for name in entry.get(kind, [])]
    except (OSError, ValueError, AttributeError):
        return []


def watch(
    files: Callable[[], list[Path]], run_once: Callable[[], None], interval: float = 0.3
) -> None:
    """Run run_once now, and again each time one of files() changes, until
    Ctrl-C."""

    def stamps() -> list[tuple[str, int]]:
        found = []
        for path in files():
            try:
                found.append((str(path), path.stat().st_mtime_ns))
            except OSError:
                pass
        return found

    last = None
    try:
        while True:
            current = stamps()  # NOTE: taken before the run, so a save during it counts
            if current != last:
                if last is not None:
                    ui.line(("── changed: testing again ──", "dim"))
                last = current
                try:
                    run_once()
                except CFError as e:
                    ui.red(str(e))
                ui.line(("Watching for changes (Ctrl-C ends it)", "dim"))
            time.sleep(interval)
    except KeyboardInterrupt:
        print()
