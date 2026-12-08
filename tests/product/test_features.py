"""Every `product/**/*.feature` is a test; a new file is found without a registration. An unbound step fails."""
from pathlib import Path

from pytest_bdd import scenarios
from pytest_bdd.exceptions import NoScenariosFound

try:
    scenarios(str(Path(__file__).resolve().parents[2] / "product"), features_base_dir=str(Path(__file__).parent))
except NoScenariosFound:     # no feature written yet: nothing to run
    pass
