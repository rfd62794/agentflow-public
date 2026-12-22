"""A fake agent CLI. Behavior is chosen by argv so tests can reach every path."""

import sys
import time


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
    if mode == "ok":
        print("fake: done")
        return 0
    if mode == "fail":
        print("fake: exploded")
        return 3
    if mode == "hang":
        time.sleep(60)
        return 0
    if mode == "echo-env":
        import os

        print(os.environ.get("PATH", ""))
        return 0
    print(f"fake: unknown mode {mode}")
    return 9


if __name__ == "__main__":
    sys.exit(main())
