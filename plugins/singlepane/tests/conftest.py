import sys
from pathlib import Path

PLUGINS = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PLUGINS / "singlepane" / "dashboard"))
