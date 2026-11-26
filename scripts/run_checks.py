"""Run static checks: ruff lint and format (via .venv) and frontend full-checks. A script for local checking"""

import sys

from run_tests import FRONTEND_DIR, ROOT, VENV_PYTHON, run

STEPS = [
    ("ruff check", [str(VENV_PYTHON), "-m", "ruff", "check", "backend"], ROOT),
    ("ruff format --check", [str(VENV_PYTHON), "-m", "ruff", "format", "--check", "backend"], ROOT),
    ("frontend full-checks", ["npm.cmd", "run", "full-checks"], FRONTEND_DIR),
]


def main():
    results = {label: run(label, cmd, cwd) for label, cmd, cwd in STEPS}

    print(f"\n{'=' * 60}")
    print("  Summary")
    print(f"{'=' * 60}")
    for label, code in results.items():
        print(f"  {label:22} {'PASSED' if code == 0 else 'FAILED'}")

    print()
    sys.exit(1 if any(results.values()) else 0)


if __name__ == "__main__":
    main()
