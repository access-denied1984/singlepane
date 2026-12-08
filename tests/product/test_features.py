"""Every `product/**/*.feature` is a test; a new file is found without a registration. An unbound step fails."""
from collections import Counter
from pathlib import Path

import pytest
from pytest_bdd import scenarios
from pytest_bdd.exceptions import NoScenariosFound
from pytest_bdd.gherkin_parser import get_gherkin_document

PRODUCT = Path(__file__).resolve().parents[2] / "product"

pytestmark = pytest.mark.feature_example


def refuse_repeated_names():
    """pytest-bdd keeps one scenario per name in a file (its rules included), so a repeated name drops an example."""
    for path in sorted(PRODUCT.rglob("*.feature")):
        children = get_gherkin_document(str(path)).feature.children
        in_rules = [inner for child in children if child.rule for inner in child.rule.children]
        names = Counter(child.scenario.name for child in children + in_rules if child.scenario)
        repeated = [name for name, count in names.items() if count > 1]
        if repeated:
            pytest.fail(f"{path}: repeated scenario name: {', '.join(repeated)}", pytrace=False)


refuse_repeated_names()
try:
    scenarios(str(PRODUCT), features_base_dir=str(Path(__file__).parent))
except NoScenariosFound:     # no feature written yet: nothing to run
    pass
