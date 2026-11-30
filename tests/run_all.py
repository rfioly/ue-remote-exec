"""Zero-dependency test runner, same shape as the one in ue5-agent.

    python tests/run_all.py
"""

import importlib
import pathlib
import sys
import traceback

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    passed = 0
    failed = 0
    for path in sorted(HERE.glob("test_*.py")):
        module_name = f"tests.{path.stem}"
        print(f"\n--- {path.name} ---")
        try:
            module = importlib.import_module(module_name)
        except Exception:
            failed += 1
            print(f"  FAIL  could not import {module_name}")
            traceback.print_exc()
            continue
        for name in sorted(dir(module)):
            if not name.startswith("test_"):
                continue
            func = getattr(module, name)
            if not callable(func):
                continue
            try:
                func()
            except Exception as exc:
                failed += 1
                print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
                traceback.print_exc()
            else:
                passed += 1
                print(f"  ok    {name}")

    print()
    print("=" * 70)
    print(f"passed {passed} / failed {failed}")
    print("=" * 70)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
