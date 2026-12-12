"""The languages an engine text may be written in: the tags and their English names, shipped (`vataga/shipped/language_names.toml`)."""
import tomllib

from .. import shipped


def names():
    """`{tag: English name}` of every language a role or the engine may write in; the values of `repository_defaults.languages.*`."""
    with (shipped.DIR / "language_names.toml").open("rb") as handle:
        return tomllib.load(handle)


def prompt_line(loaded, repository):
    """Describe the configured languages for a role's prompt."""
    labels = names()
    parts = (
        ("code", "code, code comments and repository documentation"),
        ("commits", "commit messages"),
        ("tracker", "tracker text (tasks, their comments, tasks you create)"),
        ("pull_requests", "pull request titles, bodies and review replies"),
        ("owner", "questions and answers to the owner"),
    )
    clauses = []
    for key, description in parts:
        value = (loaded.value(f"repository_defaults.languages.{key}") if repository is None
                 else loaded.repository_value(repository, f"languages.{key}"))
        if value:
            clauses.append(f"{description} in {labels[value]}")
    return "Write " + "; ".join(clauses) + ".\n" if clauses else ""
