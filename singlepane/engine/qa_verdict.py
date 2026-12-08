"""The check of a walk's report (C6): whether the data of a role in `qa.roles` covers the scenarios it was given.

A step is matched by its text, whatever its whitespace, with the keyword `Then`; without it only when no step of another
kind has the same text. Scenarios that share a name (rows of
one outline, the body and a feature file) are reported under it once, with a result for each of their `Then` steps.
"""
from collections import Counter

from .qa_scenarios import Scenario

INVALID = "invalid verdict"
PASS = "pass"
UNMET = ("fail", "not run")
_RESULTS = (PASS, *UNMET)
_THEN = "Then"
_PREFIX = _THEN + " "
_FINDING = ("title", "body", "scenario", "step")


def problems(verdict: str, data: dict, selected: list[Scenario]) -> list[str]:
    """What makes `data` of a role that answered `verdict` invalid for the `selected` scenarios; [] when it is valid."""
    reported = data.get("scenarios") if isinstance(data, dict) else None
    findings = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(reported, list) or not isinstance(findings, list):
        return ['the data needs the lists "scenarios" and "findings"']
    out = []
    thens: dict[str, Counter] = {}
    others: dict[str, set] = {}
    for scenario in selected:
        thens.setdefault(scenario.name, Counter()).update(_flat(s.text) for s in scenario.steps if s.keyword == _THEN)
        others.setdefault(scenario.name, set()).update(_flat(s.text) for s in scenario.steps if s.keyword != _THEN)
    found = set()
    for i, finding in enumerate(findings):
        if isinstance(finding, dict) and all(isinstance(finding.get(k), str) for k in _FINDING):
            found.add((finding["scenario"], _flat(finding["step"]).removeprefix(_PREFIX)))
        else:
            out.append(f"finding {i + 1}: needs the texts {', '.join(_FINDING)}")
    seen = Counter()
    for entry in reported:
        name, steps = (entry.get("scenario"), entry.get("steps")) if isinstance(entry, dict) else (None, None)
        if not isinstance(name, str) or not isinstance(steps, list):
            out.append('an entry of "scenarios" needs the text "scenario" and the list "steps"')
            continue
        seen[name] += 1
        if name not in thens:
            out.append(f"scenario '{name}' is not one of the scenarios to walk")
            continue
        out += _steps(verdict, name, steps, thens[name], others[name], found)
    for name in thens:
        if seen[name] != 1:
            out.append(f"scenario '{name}' is reported {seen[name]} times, not once")
    return out


def _steps(verdict: str, name: str, steps: list, thens: Counter, others: set, found: set) -> list[str]:
    out, left = [], Counter(thens)
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("step"), str):
            out.append(f"scenario '{name}': a step needs the text \"step\"")
            continue
        text, result = step["step"], step.get("result")
        where = f"scenario '{name}', step '{text}'"
        flat = _flat(text)
        key = flat.removeprefix(_PREFIX)
        if result not in _RESULTS:
            out.append(f"{where}: the result is none of {', '.join(_RESULTS)}")
        elif verdict == PASS and result in UNMET:
            out.append(f"{where}: the verdict {PASS} allows no step with {result}")
        if key not in thens or (key == flat and key in others):
            continue
        left[key] -= 1
        evidence = step.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            out.append(f"{where}: no evidence")
        if result in UNMET and (name, key) not in found:
            out.append(f"{where}: {result} without a finding for it")
    out += [f"scenario '{name}': no result for '{_PREFIX}{key}'" for key, count in left.items() if count > 0]
    return out


def _flat(text: str) -> str:
    return " ".join(text.split())
