"""cf stress: random tests until the solution and a brute force disagree.

A generator prints one test for the seed it gets as its argument, and the
brute force's output is that test's answer. The first test the solution
fails is saved among the problem's tests (tests/stress-<seed>), so cf test
keeps checking it; each cf stress first brings those answers up to date with
the brute force. All three are built and run like any code file, in any
language cf-tool knows.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from cf_tool import judge, process, ui, views, workspace
from cf_tool.build import Program
from cf_tool.errors import CFError
from cf_tool.judge import Check, same_output
from cf_tool.workspace import ProblemInfo

GENERATOR_TIMEOUT = 10.0  # seconds
BRUTE_TIMEOUT = 60.0  # seconds: a brute force may be slow, just not stuck


def _failed_on(test: bytes, what: str, result: process.Result) -> CFError:
    """The error for a generator or brute force that didn't produce a test or
    its answer, with the test it was given (if any) shown first."""
    if test:
        ui.console.print(views.program_output(test.decode(errors="replace"), "Input"))
    said = (result.stderr or result.stdout).decode(errors="replace").strip()
    return CFError(
        f"The {what} failed ({result.reason()})" + (f": {said.splitlines()[-1]}" if said else "")
    )


def _accepted(test: bytes, got: bytes, want: bytes, check: Check) -> tuple[str, str]:
    """Whether the solution's output counts as the brute force's: (its
    verdict, "" when right; what a checker said)."""
    if check.checker is None:
        out, ans = (data.decode(errors="replace") for data in (got, want))
        return "" if same_output(out, ans, check) else "wrong answer", ""
    # NOTE: not in the problem's folder: two cf stress there would overwrite each other's
    with tempfile.TemporaryDirectory(prefix="cf-stress-") as scratch:
        test_in, answer = Path(scratch, "input.txt"), Path(scratch, "answer.txt")
        test_in.write_bytes(test)
        answer.write_bytes(want)
        return judge.run_checker(check.checker, workspace.Test("stress", test_in, answer), got)


def stress(
    folder: Path,
    generator: Program,
    brute: Program,
    solution: Program,
    *,
    tests: int = 1000,
    seed: int = 1,
    check: Check = Check(),
    info: ProblemInfo | None = None,
) -> workspace.Test | None:
    """Run up to `tests` random tests (all three programs built already);
    returns the test saved for the first one the solution fails (wrong
    answer, crash or time limit), or None when it passed them all; the
    seeds of right runs over the time or memory limit are named at the end.
    Per test:
    - the generator prints it, from its seed
    - the brute force answers it
    - the solution runs on it, and its output is compared with that answer"""
    timeout = judge.timeout_for(info.time_limit if info else None)
    slow: list[tuple[int, process.Result]] = []
    refresh(folder, brute)
    with ui.status("Stress testing...") as show:
        for test_seed in range(seed, seed + tests):
            show(f"Test {test_seed - seed + 1} of {tests} (seed {test_seed})...")
            made = process.run(
                [*generator.argv(), str(test_seed)],
                cwd=generator.source.parent,
                timeout=GENERATOR_TIMEOUT,
            )
            if not made.ok:
                raise _failed_on(b"", f"generator (seed {test_seed})", made)
            answer = brute.run(stdin=made.stdout, timeout=BRUTE_TIMEOUT)
            if not answer.ok:
                raise _failed_on(made.stdout, f"brute force (seed {test_seed})", answer)
            result = solution.run(stdin=made.stdout, timeout=timeout)
            verdict, said = "", ""
            if result.ok:
                verdict, said = _accepted(made.stdout, result.stdout, answer.stdout, check)
                if not verdict:
                    if any(judge.over_limits(result, info)):
                        slow.append((test_seed, result))
                    continue
            return _report(
                folder, test_seed, made.stdout, result, answer.stdout, said, check, verdict
            )
    ui.green(f"All {tests} tests passed (seeds {seed} to {seed + tests - 1})")
    if slow:
        seed_of, worst = max(slow, key=lambda run: run[1].cpu)
        seeds = " ".join(str(s) for s, _ in slow[:10]) + (" ..." if len(slow) > 10 else "")
        ui.yellow(
            f"but {len(slow)} ran over the time or memory limit (seeds {seeds}); the slowest, "
            f"seed {seed_of}: {worst.cpu:.3f}s, {judge.format_memory(worst.memory)}. "
            f"cf stress --seed {seed_of} -n 1 runs it again"
        )
    return None


def refresh(folder: Path, brute: Program) -> None:
    """Bring the answers of tests saved by an earlier cf stress (stress-*) up
    to date with the brute force as it is now, and say which changed: one
    saved while the brute force was wrong fails cf test for nothing.
    - an answer the brute force still gives: left alone
    - another answer: replaced, and named in a note
    - a brute force that fails on the input (an older generator's?): left,
      with a note"""
    changed, failing = [], []
    for test in workspace.tests_of(folder):
        if not test.name.startswith("stress-") or test.answer is None:
            continue
        answer = brute.run(stdin=test.input, timeout=BRUTE_TIMEOUT)
        if not answer.ok:
            failing.append(test.name)
            continue
        now = answer.stdout.decode(errors="replace")
        if same_output(now, test.answer.read_text(encoding="utf-8", errors="replace"), Check()):
            continue
        test.answer.write_text(now, encoding="utf-8", newline="")
        changed.append(test.name)
    if changed:
        ui.cyan(
            f"Updated the answers of {', '.join(changed)} (saved by an earlier cf stress) "
            f"to what {brute.name} prints now"
        )
    if failing:
        ui.yellow(
            f"{brute.name} fails on {', '.join(failing)} (saved by an earlier cf stress): "
            "if they came from an older generator, delete them from tests/"
        )


def _report(
    folder: Path,
    test_seed: int,
    test: bytes,
    result: process.Result,
    want: bytes,
    said: str,
    check: Check,
    verdict: str = "",
) -> workspace.Test:
    """Save the failing test among the problem's tests and show what went
    wrong; returns the saved test."""
    test_text, want_text = test.decode(errors="replace"), want.decode(errors="replace")
    saved = workspace.add_test(folder, test_text, want_text, name=f"stress-{test_seed}")
    if result.ok:
        verdict = verdict or "wrong answer"  # NOTE: a checker's own verdict
        verdict = verdict[0].upper() + verdict[1:]
    else:
        verdict = {
            process.TIMEOUT: "Time limit exceeded",
            process.OUTPUT: "Output limit exceeded",
        }.get(result.status, "Runtime error")
    detail = "" if result.ok else f" ({result.reason()})"
    ui.red(f"{verdict}{detail} on the test from seed {test_seed}")
    ui.green(f"Saved it as the test {saved.name}: cf test {saved.name} runs it again")
    if said:
        ui.line(("checker: ", "red"), (said, ""))
    if result.ok:
        output = result.stdout.decode(errors="replace")
        ui.console.print(
            views.failed_sample(
                test_text,
                output.strip().splitlines(),
                want_text.strip().splitlines(),
                same=lambda o, a: same_output(o, a, check),
            )
        )
    else:
        ui.console.print(views.program_output(test_text, "Input"))
        message = result.stderr.decode(errors="replace").strip()
        if message:
            ui.line(("stderr: ", "red"), (message.splitlines()[-1], ""))
    return saved
