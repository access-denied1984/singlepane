"""Selection and acquisition of stands for a live-check role."""
from pathlib import Path

from . import journal, providers, rounds, settings_view, stands, surfaces, tools, walk
from .per import PER, recorded_value


def mask(ctx, role):
    from .command_node import _settings_secrets
    hidden = set(_settings_secrets(ctx.loaded))
    tables = [ctx.loaded.table('repository_defaults.live_check.env'),
              ctx.loaded.table(f'repositories.{ctx.engine.repository}.live_check.env')]
    tables += [surface.env for surface in surfaces.configured(ctx.loaded, ctx.engine.repository)]
    for table in tables:
        for reference in table.values():
            try:
                value = Path(reference[6:-1]).expanduser().read_text().removesuffix('\n')
                if value:
                    hidden.add(value)
            except (OSError, UnicodeDecodeError):
                pass
    def hide(value, output_keys=False):
        if isinstance(value, str):
            return settings_view.redact_all(value, list(hidden))
        if isinstance(value, list):
            return [hide(item) for item in value]
        if isinstance(value, dict):
            found = {}
            for key, item in value.items():
                masked_key = hide(key) if output_keys else key
                while masked_key in found:
                    masked_key += '_'
                found[masked_key] = hide(item, key == 'outputs')
            return found
        return value
    return hide


def mask_record(hide, entry):
    """Preserve the origin of a record when its source must be redacted."""
    masked = hide(entry)
    if entry.get("source") == "engine" and masked.get("source") != "engine":
        masked["origin"] = 1
    return masked


def validate_words(ctx, step, hide):
    from . import run
    if any(hide(word) != word for word in (step, getattr(ctx, 'token', ''), *run.ACTIONS["stands up"].results)):
        raise run.LiveCheckError(hide("Sensitive configuration collision"))


def finish(ctx, data, claims, hide):
    from . import run
    where = stands.folder(ctx.loaded)
    owner = (ctx.engine.repository, ctx.ref.text(), rounds.last_ended(ctx.entries) + 1)
    failed = []
    changed = False
    for claim in claims:
        if ctx.loaded.value(f"stands.{claim.stand}.up"):
            if not stands.update(where, claim.stand, claim.slot, owner=owner, states=('starting',), state='stopping'):
                changed = True
            failed.append({'stand': claim.stand, 'slot': claim.slot, 'exit': None, 'tail': ''})
            continue
        if not stands.update(where, claim.stand, claim.slot, owner=owner, states=('starting', 'held'), state="held"):
            changed = True
            continue
        outputs = ctx.loaded.table(f"stands.{claim.stand}.outputs")
        data["stands"].append({"stand": claim.stand, "slot": claim.slot, "outputs": outputs})
    if failed or changed:
        reason = 'stand claims changed during acquisition' if changed else 'stand commands arrive with #765'
        return run.Done('failed', hide({**data, 'failed': failed, 'reason': reason}))
    return run.Done("ok", hide(data))


def up_run(ctx, step):
    from . import run
    role = ctx.args['role']
    repository = ctx.engine.repository
    if role not in run.live_check_roles(ctx) or not surfaces.configured(ctx.loaded, repository):
        return run.Done('none', {'surfaces': [], 'stands': [], 'unavailable': []})
    hide = mask(ctx, role)
    validate_words(ctx, step, hide)
    def done(result, data):
        return run.Done(result, hide(data))

    if ctx.args.get('without'):
        previous = run.stands_of_round(ctx, role, result='failed') or {}
        owner = (repository, ctx.ref.text(), rounds.last_ended(ctx.entries) + 1)
        selected = {surface.stand for surface in run.chosen_surfaces(ctx, previous) if surface.stand}
        held = [claim for claim in stands.claims_of(stands.folder(ctx.loaded), owner)
                if claim.state == 'held' and claim.stand in selected]
        old = {item['stand']: item for item in previous.get('stands', [])}
        kept = [old.get(claim.stand, {'stand': claim.stand, 'slot': claim.slot,
                 'outputs': {k: hide(v) for k, v in ctx.loaded.table(f'stands.{claim.stand}.outputs').items()}})
                for claim in held]
        return done('ok', {'surfaces': previous.get('surfaces', []), 'check': previous.get('check'),
                               'stands': kept, 'unavailable': sorted({item['stand'] for item in previous.get('failed', [])})})
    folder = run.workspace(ctx)
    selection = walk.select(ctx, role, folder)
    errors = walk.refusal(ctx, selection)
    if errors:
        return done('no scenario', {'errors': [hide(e) for e in errors]})
    check = walk.record(selection, hide, mask_keywords=True)
    chosen, reasons = surfaces.choose(ctx, selection)
    names_chosen = [s.name for s in chosen]
    if any(hide(name) != name for surface in chosen for name in (surface.name, surface.stand) if name):
        raise run.LiveCheckError(hide('Sensitive configuration collision'))
    data = {'surfaces': names_chosen, 'check': check, 'stands': [], 'unavailable': []}
    if not chosen:
        return done('none', {**data, **({'reasons': [hide(r) for r in reasons]} if reasons else {})})
    general = {**ctx.loaded.table('repository_defaults.live_check.env'),
               **ctx.loaded.table(f'repositories.{repository}.live_check.env')}
    conflicts = surfaces.env_conflicts(chosen, general)
    if conflicts:
        return done('failed', {**data, 'failed': [], 'reason': 'conflicting live-check variables: ' + ', '.join(conflicts)})
    needed = tools.needed(ctx.loaded, role, names_chosen, repository)
    now = ctx.engine.now()
    stamp = now.timestamp() if hasattr(now, "timestamp") else now
    choice = tools.pick(ctx.engine, role, needed, stamp)
    if choice == 'no tool':
        how = sorted({tools.install(ctx.loaded, adapter, tool) for adapter, tool in tools.configured(ctx.loaded) if tool in needed} - {''})
        return done('no tool', {'tools': needed, 'install': [hide(h) for h in how]})
    if choice == 'closed':
        if hasattr(ctx.engine, 'choose'):
            state = Path(ctx.engine.state) if ctx.engine.state is not None else journal.state_root()
            picked = ctx.engine.choose(role, ctx.loaded, ctx.engine.now(), lacks=tools.lacking(ctx.loaded, needed, stamp, state))
            if isinstance(picked, providers.Wait):
                until = f'; reopens {providers.when(picked.until)}' if picked.until else ''
                return run.Pending(hide('no model is open: ' + '; '.join(picked.reasons) + until))
        return run.Pending('no model is open')
    names = sorted({s.stand for s in chosen if s.stand})
    wanted = {name: ctx.loaded.value(f'stands.{name}.slots', ctx.loaded.value('stand_defaults.slots')) for name in names}
    ref = ctx.ref.text()
    owner = (repository, ref, rounds.last_ended(ctx.entries) + 1)
    context = {name: {'folder': str(folder), 'head': ctx.facts.head, 'branch': ctx.branch, 'ref': ref,
                      'checkout': ctx.loaded.repository_value(repository, 'path'),
                      'down': ctx.loaded.value(f'stands.{name}.down')} for name in names}
    if wanted and (hide(list(owner)) != list(owner) or hide(context) != context):
        raise run.LiveCheckError(hide('Sensitive configuration collision'))
    where = stands.folder(ctx.loaded)
    claims = stands.take(where, wanted, owner, context, stamp) if wanted else []
    if claims is None:
        # Register before retrying: a release on either side of registration
        # then either wakes this reference or is observed by the second take.
        for name in names:
            stands.add_waiter(where, name, repository, ref)
        claims = stands.take(where, wanted, owner, context, stamp)
        if claims is None:
            existing = stands.read(where)
            for name in names:
                occupying = [claim for claim in existing if claim.stand == name]
                own_blocked = any((c.repository, c.ref, c.round) == owner and c.state in ('stopping', 'dirty') for c in occupying)
                if own_blocked or len(occupying) >= wanted[name]:
                    holder = next((c.ref for c in occupying), None)
                    note = f'waiting for stand {name}' + (f' (held by {holder})' if holder else '')
                    return run.Pending(hide(note))
            return run.Pending('waiting for stand')
    bound = {fact: recorded_value(fact, ctx.facts, ctx.round) for fact in ctx.flow.per_of(step)
             if fact != 'head' and not PER[fact].at_end and PER[fact].applies(ctx.facts)}
    ctx.journal.append(mask_record(hide, {'started': step, 'handle': None, 'runs': 'command',
                        'stands': [{'stand': c.stand, 'slot': c.slot} for c in claims],
                        'surfaces': data['surfaces'], 'check': check, 'folder': str(folder),
                        'head': ctx.facts.head, 'source': 'engine', **run.marks(ctx, step),
                        **({'per': bound} if bound else {})}))
    return finish(ctx, data, claims, hide)


def up_recover(ctx, step, started):
    from . import run
    record = next((entry for entry in reversed(started) if "check" in entry and "surfaces" in entry), None)
    if record is None:
        return None
    hide = mask(ctx, ctx.args["role"])
    validate_words(ctx, step, hide)
    owner = (ctx.engine.repository, ctx.ref.text(), rounds.last_ended(ctx.entries) + 1)
    expected = record.get("stands")
    wanted = {(item["stand"], item["slot"]) for item in expected} if expected is not None else set()
    claims = [claim for claim in stands.claims_of(stands.folder(ctx.loaded), owner)
              if (claim.stand, claim.slot) in wanted]
    if any(hide(name) != name for name in [*record["surfaces"], *(c.stand for c in claims)]):
        raise run.LiveCheckError(hide("Sensitive configuration collision"))
    data = {"surfaces": record["surfaces"], "check": record["check"], "stands": [], "unavailable": []}
    actual = sorted((c.stand, c.slot) for c in claims)
    if expected is None or actual != sorted((item["stand"], item["slot"]) for item in expected):
        return run.Done("failed", mask(ctx, ctx.args["role"])({**data, "failed": [], "reason": "stand claims changed during recovery"}))
    return finish(ctx, data, claims, mask(ctx, ctx.args["role"]))
