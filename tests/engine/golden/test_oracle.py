"""The frozen old decider (golden/oracle) gives the answers of the retired old-decider test module and holds no live decider."""
import ast
import hashlib
from pathlib import Path

import pytest

from tests.engine.golden import cases, oracle

GOLDEN = Path(__file__).parent
ORACLE = GOLDEN / "oracle"
LIVE = ("decide", "vocabulary", "run", "settings")


def recorded():
    lines = (ORACLE / "SOURCE").read_text().splitlines()
    return {line.split(maxsplit=2)[2]: line.split()[1] for line in lines if line.startswith("sha256 ")}


def test_frozen_files_match_their_recorded_hashes():
    found = recorded()
    assert found, "SOURCE records no file"
    for name, digest in found.items():
        assert hashlib.sha256((GOLDEN / name).read_bytes()).hexdigest() == digest, name


@pytest.mark.parametrize("name", cases.CASES)
def test_the_oracle_gives_the_cases_of_the_old_decider_tests(name):
    given, journal, expected = cases.CASES[name]
    decision = oracle.as_tuple(oracle.decide(oracle.workflow("task"), given, journal))
    assert isinstance(decision, tuple)
    assert decision == oracle.as_tuple(expected)


def test_the_oracle_holds_no_import_of_the_live_decider():
    files = [*ORACLE.glob("*.py"), GOLDEN / "cases.py"]
    assert len(files) > 2
    for file in files:
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [f"{'.' * node.level}{node.module or ''}"] + [f"{'.' * node.level}{node.module or ''}.{a.name}" for a in node.names]
            else:
                continue
            for name in names:
                parts = name.replace("singlepane.engine", "").strip(".").split(".")
                assert not (name.startswith("singlepane.engine") and parts[0] in LIVE), (file.name, name)
