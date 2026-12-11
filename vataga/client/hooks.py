"""The client hooks behind `vataga hook <name>`: name -> callable(args) -> exit code.

Each reads the hook's JSON on stdin and writes its answer to stdout. `args` are the words after the name
(`command-gate git-add wait`, `output-gate claude`). No hook needs a machine configuration to run, so a guard works in
a session that has none.
"""
from . import command_gate, output_gate, question_first


def _then_ok(main):
    def run(args):
        main()
        return 0
    return run


HOOKS = {
    "command-gate": command_gate.main,
    "output-gate": output_gate.main,
    "question-first": _then_ok(question_first.main),
}
