"""`python -m tests.engine.golden.generate <workflow>`: write `journals/<workflow>/<scenario>.jsonl` from the old engine.

Run only while the old engine is live for that workflow (before its move, tasks 32-36); afterwards the committed journals are the record and are not
regenerated (a directory that holds journals is refused). `journals/SOURCE` gets the line `<workflow> <git rev-parse HEAD>`."""
import json
import subprocess
import sys

from tests.engine.golden import corpus, scenarios, scenarios_epic, scenarios_local, scenarios_pr, scenarios_task

WORKFLOWS = {"task": scenarios_task, "task local": scenarios_local, "epic local": scenarios_epic, "epic": scenarios_epic, "pr review": scenarios_pr, "pr comments": scenarios_pr, "mention": scenarios_pr}


def write(workflow):
    folder = corpus.JOURNALS / workflow
    if any(folder.glob("*.jsonl")):
        raise SystemExit(f"{folder} holds journals already: they are the record of the old engine and are not regenerated")
    folder.mkdir(parents=True, exist_ok=True)
    for scenario in (s for s in WORKFLOWS[workflow].SCENARIOS if s.workflow == workflow):
        entries = scenarios.normalise(scenarios.play(scenario))
        (folder / f"{scenario.name}.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), encoding="utf-8")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=corpus.JOURNALS, capture_output=True, text=True, check=True).stdout.strip()
    source = corpus.JOURNALS / "SOURCE"
    kept = [line for line in (source.read_text().splitlines() if source.exists() else []) if line.rsplit(" ", 1)[0] != workflow]
    source.write_text("\n".join(sorted(kept + [f"{workflow} {head}"])) + "\n")


def main(argv):
    if len(argv) != 1 or argv[0] not in WORKFLOWS:
        raise SystemExit(f"usage: python -m tests.engine.golden.generate <workflow> (one of: {', '.join(WORKFLOWS)})")
    write(argv[0])


if __name__ == "__main__":
    main(sys.argv[1:])
