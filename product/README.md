# Product spec

The spec is the `.feature` files under this folder. `tests/product/test_features.py` runs every one of them with
pytest-bdd; a new file needs no registration. A step whose text matches no step definition fails the suite.
Scenario names are unique within a file, its rules included; a repeated name fails the collection.

## Tags

- `@target`: the behaviour is not built yet; the example is deselected. It must carry `@task-<n>` (the task that builds
  it), else the collection fails.
- `@live`: needs a real outside system; deselected from the normal run.
- `@doc`: documents a rule and is not executable; deselected.

A `Rule:` without examples is accepted.
