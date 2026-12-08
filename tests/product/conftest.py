"""The spec's features run under pytest-bdd; the tags `@target`, `@live` and `@doc` keep an example out of the normal run."""
SKIPPED_TAGS = ("target", "live", "doc")


def pytest_configure(config):
    for tag in SKIPPED_TAGS:
        config.addinivalue_line("markers", f"{tag}: a feature example the normal run deselects (product/README.md)")
    if not config.option.markexpr:
        config.option.markexpr = " and ".join(f"not {tag}" for tag in SKIPPED_TAGS)
