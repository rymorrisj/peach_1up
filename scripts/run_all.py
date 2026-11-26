"""Run static checks then all test suites via run_checks.py and run_tests.py. A script for local verification"""

import sys

from run_tests import ROOT, VENV_PYTHON, run


def main():
    checks = run("Static checks", [str(VENV_PYTHON), str(ROOT / "scripts" / "run_checks.py")], ROOT)
    tests = run("Test suites", [str(VENV_PYTHON), str(ROOT / "scripts" / "run_tests.py")], ROOT)

    print(f"\nchecks: {'PASSED' if checks == 0 else 'FAILED'}")
    print(f"tests:  {'PASSED' if tests == 0 else 'FAILED'}\n")
    sys.exit(1 if checks or tests else 0)


if __name__ == "__main__":
    main()
