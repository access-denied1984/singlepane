"""The languages an engine text may be written in: the tags and their English names, shipped (`vataga/shipped/language_names.toml`)."""
import tomllib

from .. import shipped


def names():
    """`{tag: English name}` of every language a role or the engine may write in; the values of `repository_defaults.languages.*`."""
    with (shipped.DIR / "language_names.toml").open("rb") as handle:
        return tomllib.load(handle)