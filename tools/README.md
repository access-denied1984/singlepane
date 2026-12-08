# Repository tools

## test-affected

Runs the tests of what changed: a table (`tools/test-affected.json`) says which suites a path selects, the suites run
in a fresh copy of the checked commit, and their results are reused for the same inputs.

    tools/test-affected --range master...HEAD    # the changes since the merge base
    tools/test-affected --dry-run --range A..B   # the plan only
    tools/test-affected --status                 # the last run of this working tree

Further options: `--all`, `--merge`, `--rerun`, `--retry-red`, `--config`. The module docstring at the top of
`tools/test-affected` is the reference for the options and the config format.

The suites and rules are in `tools/test-affected.json`. The suites run `python3` of the caller's `PATH`: it needs the
`test` extra of `pyproject.toml`.

- `tools/unittest-files <folder> [file ...]` runs the named test files of a folder (all `test_*.py` without names).
- `tools/coverage/python/` collects the per-file coverage map of Python suites, run by unittest or pytest
  (`--dist loadfile` with workers).
- A test file that another test imports, or loads by file name, is listed twice in its suite: in `partial.except` and
  in `partial.cmd`.
- A test that scans the tree or runs another test file (`test_public_surface.py`, `test_without_extras.py`,
  `engine/test_extracted.py`, `test_deny_terms_module.py`, `test_test_affected_config.py`) is not rerun for every file
  it reads: `--all --rerun` checks them all.
- A green `deny-terms` result is reused although the list of names on the machine, or
  `SINGLEPANE_DENY_TERMS_REQUIRED`, changed since: use `--rerun` after such a change.
- The tool has no TypeScript parser here (`tools/coverage/units.mjs`): a change of a TypeScript source runs every test
  file of its suite, and the two tests of that map are skipped.
- `--dry-run` prints limits for `tools/run-until`, which is not part of this repository.

The tool's own tests are a separate suite (Linux; a few minutes):

    python3 -m unittest discover -s tools/test-affected-tests
