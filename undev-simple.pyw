"""Double-click to open undev's simple window (the same as: python undev.py simple)."""
import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
sys.argv = [os.path.join(here, "undev.py"), "simple"] + sys.argv[1:]
import undev  # noqa: E402

sys.exit(undev.main())
