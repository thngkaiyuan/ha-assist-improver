"""tools/check.sh's report on CI, run for real on a made-up checkout whose journeys run under pytest-xdist, the other
suites stood in: each failed test with the first lines of why, and on a pass each suite's result only."""

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

POPEN = subprocess.Popen  # Before the effect guards: check.sh runs for real here.
ROOT = Path(__file__).resolve().parent.parent
FAILING = r'''
import pytest

@pytest.mark.parametrize("prompt", [f"{n}{' and so on' * 25}" for n in range(21)])  # Some of ours are as long.
def test_a_journey_whose_name_alone_fills_the_80_columns_pytest_has_for_it(prompt):
    raise AssertionError("Locator expected to have count '1'\nActual value: 0\n================\nCall log:\n"
                         "  - Expect\n  - the sixth line")
'''


def check(checkout, image="", **journeys):
    """check.sh, with CI set, on a checkout with these journeys (image: as on the bench, its container stood in, which
    passes only when told CI is set): (exit status, output without its times)."""
    stand_in = '#!/bin/sh\n[ "$1" = -c ] || echo "1 passed in 0.01s"\n'  # Nothing for check.sh's look for xdist.
    for name, text in {
            "tools/check.sh": (ROOT / "tools/check.sh").read_text(),
            "pytest_sigterm.py": (ROOT / "pytest_sigterm.py").read_text(),
            **{f"tools/e2e/{name}.py": text for name, text in journeys.items()},
            ".venv/bin/python": stand_in,
            "tools/e2e/.venv/bin/python":
                f'#!/bin/sh\ncase "$*" in *tools/e2e*) exec "{sys.executable}" "$@" ;; esac\n{stand_in}',
            "tools/bench/ha.sh": '#!/bin/sh\ncase "$*" in *"-e CI=true "*) echo "1 passed in 0.01s" ;; esac\n',
            "bin/git": '#!/bin/sh\n[ "$1" = status ] || echo abc1234\n',
            "bin/getconf": "#!/bin/sh\necho 4\n"}.items():  # The processors: as few workers as a CI runner has.
        (checkout / name).parent.mkdir(parents=True, exist_ok=True)
        (checkout / name).write_text(text)
        (checkout / name).chmod(0o755)
    env = {"PATH": f"{checkout / 'bin'}{os.pathsep}{os.environ['PATH']}", "CI": "true", "BENCH_IMAGE": image,
           "CHECK_LOGS": str(checkout / "logs"), "PLAYWRIGHT_BROWSERS_PATH": "none",
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_PLUGINS": "xdist.plugin"}
    with POPEN(["bash", str(checkout / "tools/check.sh")], env=env, stdout=subprocess.PIPE,
               text=True) as process:
        out = process.communicate(timeout=60)[0]
    return process.returncode, re.sub(r"[\d.]+ ?s\b", "N s", out).splitlines()


def test_a_failed_journey_says_why_in_a_few_lines(tmp_path):
    """Up to 5 lines each, past 20 failures one; a file that doesn't import, the error its traceback ends with."""
    status, lines = check(tmp_path, test_failing=FAILING, test_unimportable="import gone_in_this_release\n")
    assert status == 1 and lines[-1].startswith("== FAILED: e2e ("), lines
    failed = [n for n, line in enumerate(lines) if line.startswith("   FAILED ")]
    assert len(failed) == 21, lines
    assert all(lines[n].endswith("] - AssertionError: Locator expected to have count '1'") for n in failed), lines
    assert all(lines[n + 1:n + 5] == ["   Actual value: 0", "   ================", "   Call log:", "     - Expect"]
               and lines[n + 5].startswith("   FAILED ") for n in failed[:20]), lines
    assert lines[failed[20] + 1].startswith("   ERROR tools/e2e/test_unimportable.py - ImportError"), lines
    assert "   E   ModuleNotFoundError: No module named 'gone_in_this_release'" in lines, lines


@pytest.mark.parametrize("image", ["", "home-assistant"])
def test_a_pass_prints_each_suites_result_only(tmp_path, image):
    assert check(tmp_path, image, test_passing="def test_passing():\n    pass\n") == (0, [
        "== tree abc1234, clean", *(f"== {suite}: 1 passed in N s" for suite in ("offline", "panel", "e2e", "graph")),
        "== tree after abc1234, clean", "== passed on abc1234 in N s"])
