"""`python -m ue_remote_exec` — thin wrapper so the CLI works without the console script."""

import sys

from . import main

if __name__ == "__main__":
    sys.exit(main())
