"""The `Skills` port on the superpowers skill set: a skill is a folder `<name>/SKILL.md` in one of the places the agent keeps its skills.

Where each agent keeps them (`dirs`, globs, `~` allowed) and how the set is installed for it (`install`) are the settings
`skills.superpowers.<agent>`, recorded from this machine.
"""
import glob
import os

PROMPT = ("Working practices: before you start, load each skill below with your agent's skill mechanism and follow it "
          "for the whole task:\n{lines}\n")


class Superpowers:
    def __init__(self, dirs_of, install_of=lambda agent: ""):
        self.dirs_of, self.install_of = dirs_of, install_of

    def installed(self, agent, name):
        return any(glob.glob(os.path.join(os.path.expanduser(folder), glob.escape(name), "SKILL.md"))
                   for folder in self.dirs_of(agent))

    def ready(self, agent_adapter, names):
        return [name for name in names if not self.installed(agent_adapter, name)]

    def prompt(self, names):
        return PROMPT.format(lines="\n".join(f"- `{name}`" for name in names)) if names else ""

    def install(self, agent_adapter):
        return self.install_of(agent_adapter)


def connect(loaded):
    return Superpowers(lambda agent: loaded.value(f"skills.superpowers.{agent}.dirs", []),
                       lambda agent: loaded.value(f"skills.superpowers.{agent}.install", ""))
