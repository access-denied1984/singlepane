"""A project's areas turn the changed paths of a pull request into labels and reviewers.

Project configuration (machine.toml): `[[projects.x.areas]]` with `name`, `paths` (a directory prefix or a glob)
and `reviewers`; `[[projects.x.labels]]` with `label`, `requires` (areas that must all be touched) and
`forbids` (areas that must not be). A path may belong to several areas.
"""
from fnmatch import fnmatchcase


def in_area(path, patterns):
    return any(path == p or path.startswith(p.rstrip("/") + "/") or fnmatchcase(path, p) for p in patterns)


def touched(paths, areas):
    return {area["name"] for area in areas if any(in_area(path, area["paths"]) for path in paths)}


def labels(touched_areas, rules):
    return [rule["label"] for rule in rules
            if set(rule.get("requires", ())) <= touched_areas and not set(rule.get("forbids", ())) & touched_areas]


def reviewers(touched_areas, areas, author):
    found = []
    for area in areas:
        if area["name"] in touched_areas:
            found += [login for login in area.get("reviewers", ()) if login != author and login not in found]
    return found
