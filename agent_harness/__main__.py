"""`python -m agent_harness <command>`: the old name of `python -m singlepane`, kept for wrappers that call it."""
import sys

from singlepane.cli import main

sys.exit(main())
