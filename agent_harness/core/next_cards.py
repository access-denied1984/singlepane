"""Which cards `harness tick` starts by themselves: the owner's queue (controls.py), epics and single cards.

The order is the queue's; inside an epic every card comes after the cards that block it (ties by number), from the
tracker's planning port (planning.py), which also tells why a card waits. A cycle in an epic's relations leaves its
cards out and is reported. The planner decides which cards are ready, with the project's delivery (delivery.py): a
pull-request delivery admits a card whose open blockers have open PRs that form one stack (`--on-pr`). This module
only starts what was planned. Nothing waits for a review. At most `limit` runs are active at a time.
"""

class StartFailed(Exception):
    """A ready card could not be started (for example its blockers' branches do not merge)."""


def report_cycles(cycles, told, notify, ref=lambda number: f"ACME-{number}"):
    """Tells the owner once about each epic whose relations form a cycle (its cards cannot start); `told` is the
    caller's memory between ticks, `{epic: [cards]}`, and drops a cycle that is gone."""
    for name in list(told):
        if name not in cycles:
            del told[name]
    for name, cards in cycles.items():
        if told.get(name) == cards:
            continue
        told[name] = cards
        listed = ", ".join(ref(n) for n in cards)
        notify(f"⚠️ Эпик «{name}»: связи «блокирует» образуют цикл, эти карточки не стартуют: {listed}.\n"
               "Что сделать: скажи architect, какую связь убрать.")


def run(ready, title_of, active, limit, start, notify, skipped, ref=lambda number: f"ACME-{number}"):
    """Starts the planned cards while there is capacity: `ready` is `[(number, on_prs)]` from the planner (planning.py
    plus the project's delivery). `start(number, on_prs)` makes the run; `ref(number)` names the card to the owner (the project's key); a `StartFailed` is told to the owner once
    and the card goes into `skipped` (the caller keeps that set between calls)."""
    free = limit - active
    for number, stack in ready:
        if free <= 0:
            break
        title = title_of(number)
        try:
            start(number, stack)
        except StartFailed as error:
            skipped.add(number)
            notify(f"⚠️ {ref(number)} «{title}» не запустилась сама: {error}\n"
                   f"Что сделать: скажи Hermes, как её запустить (например, только на части PR).")
            continue
        free -= 1
        on = f", стопкой на PR {', '.join('#' + str(n) for n in stack)}" if stack else ""
        notify(f"▶️ {ref(number)} «{title}» запущена{on}.")
