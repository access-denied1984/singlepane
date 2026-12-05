"""The skill sets, chosen by settings: `[skills] adapter` names one of `SKILL_SETS`, and `skills.<name>.<agent>` holds where it lives.

A skill set is a factory `Settings -> Skills` (the port of singlepane/engine/skill.py). Another set is one more entry here.
"""
from collections.abc import Callable

from .adapters import no_skills, superpowers_skills
from .skill import Skills

NONE = "none"
SKILL_SETS: dict[str, Callable[..., Skills]] = {
    "superpowers": superpowers_skills.connect,
    NONE: no_skills.connect,
}


def connect(loaded) -> Skills:
    """The skill set the settings choose."""
    from .settings import SettingsError
    name = loaded.value("skills.adapter", "superpowers")
    if name not in SKILL_SETS:       # settings.check already refuses it; a Settings built by hand is not checked
        raise SettingsError(f"{loaded.where('skills.adapter')}: skills.adapter must be one of {', '.join(SKILL_SETS)}, not {name!r}")
    return SKILL_SETS[name](loaded)
