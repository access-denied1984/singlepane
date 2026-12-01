"""`python -m singlepane <command>`: the same entry point as the `harness` command."""
import sys

from .cli import main

sys.exit(main())
