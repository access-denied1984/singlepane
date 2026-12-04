"""Languages of the harness's texts: one setting per audience (`docs/items.md` §9).

`[language]` names the language of what the owner reads (`owner`), of tracker cards and comments (`tracker`), of code
and commits (`code`) and of texts for colleagues (`colleagues`). The harness's own owner messages are `Text` values:
a `str` that is the default (Russian) wording and also remembers its catalog key and fields, so a project with another
`owner` language gets the same message from `CATALOG` when it is sent (`localized`, `render`). A language without a
catalog entry is refused when the settings load.
"""
DEFAULTS = {"owner": "ru", "tracker": "en", "code": "en", "colleagues": "en"}
DEFAULT_OWNER = DEFAULTS["owner"]


class Text(str):
    """A message in the default language that can be rendered in another one."""
    key: str
    fields: dict
    localized: bool
    project = None      # the project it was sent for (a name or a settings object), set where it is sent

    def render(self, language):
        return render(self, language)


def say(key, **fields):
    """The message `key` in the default language, remembering what it was made from."""
    text = Text(_format(DEFAULT_OWNER, key, fields))
    text.key, text.fields = key, fields
    return text


def _format(language, key, fields):
    return CATALOG[language][key].format(**{name: render(value, language) for name, value in fields.items()})


def render(value, language):
    """`value` in `language` when it is a `Text`; any other value is returned as it is."""
    if isinstance(value, Text):
        result = Text(_format(language, value.key, value.fields))
        result.__dict__.update(value.__dict__)
        return result
    return value


def audience(text, project):
    if not isinstance(text, Text):
        return "owner"
    overrides = getattr(project, "messages", {}) if project is not None else {}
    if text.key == "ask_hermes":
        return "owner"
    return overrides.get(text.key, AUDIENCE[text.key])


NAMES = {"ru": "Russian", "en": "English"}


def name_of(code):
    """How a brief names a language: its English name when the harness knows it, else the code as configured."""
    return NAMES.get(code, code)


def settings_of(project):
    """The `[language]` settings of a project (the defaults for one that has none)."""
    settings = getattr(project, "language", None)
    return {**DEFAULTS, **(settings if isinstance(settings, dict) else {})}


def localized(notify, language, project=None):
    """`notify` that writes every `Text` it gets in `language` and stamps it with `project`."""
    def send(text, *args, **kwargs):
        text = render(text, language)
        if isinstance(text, Text):
            text.localized = True
            if project is not None:
                text.project = project
        return notify(text, *args, **kwargs)
    return send


def run_notifier(notify, project, run, wake_stopped):
    def send(text):
        if not isinstance(text, Text) or AUDIENCE.get(text.key) != "orchestrator":
            return notify(text)
        where = audience(text, project)
        if where == "info":
            return notify(text)
        rendered = render(text, settings_of(project)["owner"])
        error = ""
        if where == "orchestrator":
            try:
                if not run.get("tasks"):
                    raise ValueError("no board task")
                if wake_stopped is None:
                    raise ValueError("orchestrator webhook unavailable")
                wake_stopped(run, str(rendered))
                return
            except (OSError, ValueError, KeyError, IndexError) as failure:
                error = f"\n{failure}"
        return notify(say("ask_hermes", text=rendered, error=error, id=run["id"]))
    return send


def check(language):
    if language not in CATALOG:
        raise ValueError(f"no texts for language {language!r}; the harness speaks {', '.join(sorted(CATALOG))}")
    return language


RU = {
    "item_gate_question": "❓ {ref} «{title}»: пункты ждут твоего ответа ({names}); работа стоит. "
                          "Что сделать: singlepane item list --waiting, ответ: singlepane item answer …",
    "ask_hermes": "{text}{error}\nЧто сделать: скажи Hermes в чате «разберись с {id}».",
    "cycle": "⚠️ Эпик «{epic}»: связи «блокирует» образуют цикл, эти карточки не стартуют: {cards}.\n"
             "Что сделать: скажи architect, какую связь убрать.",
    "start_failed": "⚠️ {ref} «{title}» не запустилась сама: {error}\n"
                    "Что сделать: скажи Hermes, как её запустить (например, только на части PR).",
    "started": "▶️ {ref} «{title}» запущена{on}.",
    "started_on": ", стопкой на PR {prs}",
    "stack_sync": "ℹ️ PR #{number} «{title}»: подтянут {base}.",
    "sync_started": "ℹ️ PR #{number} «{title}»: {base} не вливается сам ({why}), отдал worker.",
    "sync_conflict": "конфликт",
    "sync_check_fails": "проверка падает",
    "sync_done": "ℹ️ PR #{number} «{title}»: подтянут {target}, конфликт разрешён.",
    "doctor_fixed": "✅ harness: исправлено: {name}",
    "item_waiting": "ждёт тебя: {subject} {item}: {question} — ответ: singlepane item answer …",
    "fix_started": "ℹ️ PR #{number}: новые комментарии, запущена правка; {worker} пишет, {reviewer} проверяет.",
    "health_stop": "проверка нашла поломку: {names}",
    "waiter_ready": "ℹ️ {ref} ждала {waits}; у неё открыт PR {prs}. Перезапуск: singlepane kanban start {project} "
                    "{number} --on-pr {pr_list} (сначала убрать старый run)",
    "approval_message": "{head}\nОтвет: /corkboard answer {pin} yes  или  no",
    "split_ready": "{ref}: черновик разбиения готов — скажи «ок», чтобы записать в трекер",
    "split_failed": "{ref}: architect не написал разбиение, см. {folder}/architect.out",
    "review_unreadable": "⛔ Ревью PR #{pr} ({author}): черновик не читается ({error}); не отправлено.",
    "review_refused": "⛔ Ревью PR #{pr} ({author}) GitHub не принял ({error}); черновик: {file}.",
    "review_sent": "✅ Ревью PR #{pr} ({author}) отправлено.",
    "review_stale": "⛔ Ревью PR #{pr} ({author}) не отправлено: head ушёл ({stored} → {found}); черновик остался в истории.",
    "task_done": "{client}: задача сделана",
    "retro_conflict": "⛔ retro: git rebase conflict — событие осталось в outbox.",
    # kanban_run
    "publish_title": "PR #{number} «{name}»: отправить правки и ответы ревьюеру?",
    "yes_no_publish": "Yes — отправить правки и ответы в PR, ревьюер проверит снова. No — ничего не отправлять.",
    "q_head": "Ревьюер оставил {total} {remarks} к этому PR. Агент исправил {fixed}.",
    "remarks_one": "замечание", "remarks_few": "замечания", "remarks_many": "замечаний",
    "q_disputed": "Остальные {count}: агент не согласен с ними или не может решить сам, ответы ниже.",
    "q_none_disputed": "Спорных замечаний нет.",
    "q_no_file": "файл не указан",
    "q_reviewer_says": "Ревьюер пишет: «{body}».",
    "q_remark": "Замечание {n} ({where}): {asks} Ответ агента: {did}",
    "q_owner_decides": " Тут решить тебе.",
    "action_ask": "Выполнить действие {name} с параметрами {params}? Ответ: yes или no.",
    "action_invalid": "Агент запросил действие, которое нельзя выполнить ({why}): {request}. Что сделать: ответь, как поступить.",
    "action_failed": "Действие {name} не выполнено {count} раз подряд: {error}. Что сделать: ответь, пробовать ли снова.",
    "action_off": "действие {name} выключено для проекта",
    "action_declined": "владелец отказался от действия {name}",
    "action_outcome": "выполнено: {done}; не выполнено: {off}",
    "pr_replies": "повторное review не нужно",
    "pr_asked_again": "попросили {reviewers} посмотреть снова",
    "pr_published": "ℹ️ PR #{number} «{title}»: исправлено замечаний: {fixed}, не согласились и ответили: "
                    "{declined}; {again}.",
    "no_commit": "❓ {ref} «{title}»: задача на доске закрыта, но commit нет. Что сделать: спроси Hermes в чате, "
                 "что случилось (доска {board}).",
    "declined": "⏹ {ref} «{title}»: PR не открыт, ты ответил «нет». Ветка {branch} осталась локально.",
    "old_base": "⛔ {ref} «{title}»: карточка начата от {target}, а новый релиз {base} его не содержит; "
                "PR не открыт. Что сделать: скажи Hermes, от какой ветки делать.",
    "pr_open": "✅ {ref} «{title}»: PR открыт {url}\nОт тебя ничего не нужно; merge — только по твоей команде.",
    "verify_stuck": "❓ {ref} «{title}»: проверка проекта падает и после {fixes} исправлений, работа стоит.\n"
                    "Что сделать: спроси Hermes в чате, он покажет ошибку.",
    "pr_moved": "ℹ️ {ref} «{title}»: PR #{number} перенесён с {base} на {latest}.",
    "pr_not_moved": "⛔ {ref} «{title}»: PR #{number} стоит на {base}, а новый релиз {latest} его не "
                    "содержит; не мержу и не переношу. Что сделать: скажи Hermes, как перебазировать.",
    "pr_merged": "✅ {ref} «{title}»: PR #{number} смержен в {base}.",
    "clone_left": "ℹ️ {ref} «{title}»: клон проекта не обновлён после слияния в {base}: {why}. Что сделать: обнови его сам "
                  "(`git pull --ff-only`).",
    "no_release": "⛔ {project}: не найден релиз ({error}); PR не открываю и не мержу.",
    "event_given_up": "⛔ {project}: событие {id} ({kind}) не обработано после {attempts} попыток ({error}). \n"
                      "Что сделать: singlepane events show {id}, исправить причину и запустить singlepane events run.",
    "event_item": "Событие {id} ({kind}) не обработано после {attempts} попыток: {error}. Что сделать: singlepane events show {id}, "
                  "исправить причину и запустить singlepane events run; событие будет обработано, а этот пункт закроется сам.",
    "role_owner_item": "{ref} «{title}»: роль {role} закончила вердиктом {verdict} и передала решение владельцу. Итог роли: {summary}.{findings} "
                       "Реши, как продолжить; закрой пункт, когда решение есть.",
    "stand_item_status": "Прогон {ref} «{title}»: стенд не может сказать, жива ли его аренда после перезапуска, поэтому она не использована \
повторно и не заменена: {evidence}. Что сделать: проверь аренду на стенде и закрой пункт; прогон продолжит, когда стенд ответит.",
    "stand_item_release": "Прогон {ref} «{title}»: стенд не подтвердил освобождение аренды: {evidence}. Аренда остаётся записанной и не \
считается освобождённой; освобождение повторяется на каждом проходе. Что сделать: освободи её на стенде вручную, если оно не пройдёт само.",
    "stand_item_closed": "Стенд подтвердил освобождение: {evidence}.",
    "merge_reset_item": "PR #{number} {ref} «{title}»: головной коммит сменился на {head} после одобрения на {approved}, условие слияния "
                        "больше не выполнено. Нужна новая проверка (или решение оркестратора принять этот коммит); закрой пункт, когда она есть.",
    "status_item_stop": "Карточку {ref} «{title}» перевели в «{status}» во время прогона. Остановить прогон? Он сам не остановится "
                        "и не пишет статус, пока пункт открыт: закрой пункт, чтобы прогон продолжил.",
    "status_item_no_intent": "Прогон {ref} «{title}» закончился без слияния, но начат до журнала статусов: исходный статус "
                             "карточки неизвестен, статус не тронут. Верни статус карточки вручную.",
    "merge_failed": "⛔ {ref} «{title}»: merge или перенос PR не прошёл ({error}).",
    "checkpoint_failed": "⛔ {ref} «{title}»: проверка до удаления не подтверждена ({error}).",
    "deliver_failed": "⛔ {ref} «{title}»: не получилось {what} ({error}). Что сделать: "
                      "скажи Hermes в чате «разберись с {id}».",
    "what_local": "влить в локальный master",
    "what_pr": "открыть PR или запушить",
    # local_delivery
    "ld_stop": "⛔ {ref} «{title}»: {text}",
    "ld_wait": "⏸ {ref} «{title}»: вливание ждёт: {why}. Пройдёт само, когда это уйдёт.",
    "ld_held": "карточку держит {holder}, а не {executor}; не вливаю.",
    "ld_nobody": "никто",
    "ld_dirty": "в основном дереве есть незакоммиченное (оно должно быть чистым)",
    "ld_wrong_branch": "основное дерево на {branch}, а не на {target}",
    "ld_detached": "отсоединённой голове",
    "ld_live_failed": "живая проверка после вливания не прошла: {evidence}. Карточка влита и осталась у исполнителя; "
                      "решает оркестратор.",
    "ld_lease_expired": "аренда стенда для проверки истекла, результат не принят: {error}",
    "ld_step_unconfirmed": "стенд не подтвердил шаг check: {error}; повторю проверку сам",
    "ld_step_broken": "шаг check не работает: {error}.",
    "ld_check_running": "проверка {stage} вливания идёт: тестировщик проходит сценарий на голове {head}",
    "ld_before": "до", "ld_after": "после",
    "ld_declined": "⏹ {ref} «{title}»: не влито, ты ответил «нет» на голове {head}. Ветка {branch} осталась.",
    "ld_owner_word": "слово владельца на вливание {branch} в {target} (голова {head}): ответь Yes или No на "
                     "вопросе в corkboard",
    "ld_lock_busy": "integration.lock занят другим вливанием",
    "ld_git_refused": "git отказал во вливании в {target} (hook или состояние репозитория): {detail}",
    "ld_status_not_written": "⛔ {ref} «{title}»: влито в {target} ({merged}), а статус карточки не записан: "
                             "{error}. Повторю сам; второго вливания не будет.",
    "ld_merged_live": "✅ {ref} «{title}»: влито в локальный {target} ({merged}), живая проверка пройдена на "
                      "голове {head}, статус merged записан. Remote не тронут.",
    "ld_merged": "✅ {ref} «{title}»: влито в локальный {target} ({merged}), статус записан. "
                 "Remote не тронут; master отправляешь ты.",
    "ld_no_allocation": "pre-retirement QA: проекту не настроена Allocation",
    "ld_dirty_tree": "pre-retirement QA: рабочее дерево не чистое на {head}",
    "ld_qa_running": "pre-retirement QA: проверка головы {head} ещё идёт",
    "ld_qa_no_result": "pre-retirement QA: результат без Allocation, задачи QA или действующего сценария",
    "ld_merge_failed": "⛔ {ref} «{title}»: {error}. Повторю сам; второго вливания не будет.",
    "ld_live_failed_batch": "живая проверка после вливания не прошла: {evidence}. Карточки влиты и остались у "
                            "исполнителя; решает оркестратор.",
    "ld_cleanup_unconfirmed": "⛔ {ref} «{title}»: уборка QA не подтверждена: {error}. "
                              "Нужна сверка Allocation на сервере; повторного вливания не будет.",
    "ld_delete_unconfirmed": "стенд не подтвердил закрытие Allocation шага check: {error}; повторю DELETE сам",
    "ld_batch_refuses": "партия не принимает карточку: {error}.",
    "ld_owner_word_batch": "слово владельца на вливание партии {branch} в {target} (голова {head}): ответь Yes или "
                           "No на вопросе в corkboard",
    "ld_batch_check": "проверка перед вливанием идёт: тестировщик проходит сценарий на голове {head} партии {branch}",
    "ld_in_batch": "✅ {ref} «{title}»: влито в партию {branch} ({merge}); карточка у прогона, пока партия не влита.",
    "ld_batch_merged_waits": "партия влита в {target} ({merge}); проверка после вливания идёт на голове {head}",
    "ld_batch_done": "✅ {ref} «{title}»: партия {branch} влита в локальный {target} ({merge}). {live}"
                     "Remote не тронут; master отправляешь ты.",
    "ld_batch_live": "Живая проверка пройдена на голове партии, карточки merged. ",
    # modes
    "mode_pause": "пауза: новые карточки не берутся",
    "mode_busy": "в работе {active} из {max}",
    "mode_outside": "вне окна {start}–{end}",
    "mode_next": "следующий старт не раньше {at}",
    "mode_nonstop": "без остановок",
    "mode_window": "окно {start}–{end}, раз в {every} мин",
    "mode_until": " (до полуночи)",
    "mode_running": "; в работе {active} из {max}",
    "mode_why": "; {why}",
}

EN = {
    "item_gate_question": "❓ {ref} “{title}”: items await your answer ({names}); work is stopped. "
                          "What to do: singlepane item list --waiting, answer: singlepane item answer …",
    "ask_hermes": "{text}{error}\nWhat to do: tell Hermes in the chat “sort out {id}”.",
    "cycle": "⚠️ Epic “{epic}”: the “blocks” relations form a cycle, these cards will not start: {cards}.\n"
             "What to do: tell the architect which relation to remove.",
    "start_failed": "⚠️ {ref} “{title}” did not start by itself: {error}\n"
                    "What to do: tell Hermes how to start it (for example on part of the PRs only).",
    "started": "▶️ {ref} “{title}” started{on}.",
    "started_on": ", stacked on PR {prs}",
    "stack_sync": "ℹ️ PR #{number} “{title}”: {base} pulled in.",
    "sync_started": "ℹ️ PR #{number} “{title}”: {base} does not merge by itself ({why}), handed to a worker.",
    "sync_conflict": "conflict",
    "sync_check_fails": "the check fails",
    "sync_done": "ℹ️ PR #{number} “{title}”: {target} pulled in, the conflict is resolved.",
    "doctor_fixed": "✅ harness: fixed: {name}",
    "item_waiting": "waiting for you: {subject} {item}: {question} — answer: singlepane item answer …",
    "fix_started": "ℹ️ PR #{number}: new comments, a fix is started; {worker} writes, {reviewer} reviews.",
    "health_stop": "the check found a fault: {names}",
    "waiter_ready": "ℹ️ {ref} was waiting for {waits}; its PR {prs} is open. Restart: singlepane kanban start "
                    "{project} {number} --on-pr {pr_list} (remove the old run first)",
    "approval_message": "{head}\nAnswer: /corkboard answer {pin} yes  or  no",
    "split_ready": "{ref}: the split draft is ready — say “ok” to write it to the tracker",
    "split_failed": "{ref}: the architect wrote no split, see {folder}/architect.out",
    "review_unreadable": "⛔ Review of PR #{pr} ({author}): the draft cannot be read ({error}); not sent.",
    "review_refused": "⛔ Review of PR #{pr} ({author}) was refused by GitHub ({error}); draft: {file}.",
    "review_sent": "✅ Review of PR #{pr} ({author}) sent.",
    "review_stale": "⛔ Review of PR #{pr} ({author}) not sent: the head moved ({stored} → {found}); the draft stays in the history.",
    "task_done": "{client}: the task is done",
    "retro_conflict": "⛔ retro: git rebase conflict — event left in outbox.",
    "publish_title": "PR #{number} “{name}”: send the fixes and replies to the reviewer?",
    "yes_no_publish": "Yes — send the fixes and replies to the PR, the reviewer checks again. No — send nothing.",
    "q_head": "The reviewer left {total} {remarks} on this PR. The agent fixed {fixed}.",
    "remarks_one": "remark", "remarks_few": "remarks", "remarks_many": "remarks",
    "q_disputed": "The other {count}: the agent disagrees with them or cannot decide alone, the answers are below.",
    "q_none_disputed": "No remark is disputed.",
    "q_no_file": "no file given",
    "q_reviewer_says": "The reviewer writes: “{body}”.",
    "q_remark": "Remark {n} ({where}): {asks} The agent's answer: {did}",
    "q_owner_decides": " This one is for you to decide.",
    "action_ask": "Perform the action {name} with parameters {params}? Answer yes or no.",
    "action_invalid": "The agent requested an action that cannot be performed ({why}): {request}. What to do: answer how to proceed.",
    "action_failed": "The action {name} failed {count} times in a row: {error}. What to do: answer whether to try again.",
    "action_off": "action {name} is off for this project",
    "action_declined": "the owner declined the action {name}",
    "action_outcome": "performed: {done}; not performed: {off}",
    "pr_replies": "no new review is needed",
    "pr_asked_again": "asked {reviewers} to look again",
    "pr_published": "ℹ️ PR #{number} “{title}”: remarks fixed: {fixed}, disagreed and answered: "
                    "{declined}; {again}.",
    "no_commit": "❓ {ref} “{title}”: the board task is closed but there is no commit. What to do: ask Hermes in "
                 "the chat what happened (board {board}).",
    "declined": "⏹ {ref} “{title}”: PR not opened, you answered no. The branch {branch} stays local.",
    "old_base": "⛔ {ref} “{title}”: the card was started from {target}, and the new release {base} does not "
                "contain it; PR not opened. What to do: tell Hermes which branch to build from.",
    "pr_open": "✅ {ref} “{title}”: PR opened {url}\nNothing is needed from you; merge only on your command.",
    "verify_stuck": "❓ {ref} “{title}”: the project check still fails after {fixes} fixes, the work stands.\n"
                    "What to do: ask Hermes in the chat, it will show the error.",
    "pr_moved": "ℹ️ {ref} “{title}”: PR #{number} moved from {base} to {latest}.",
    "pr_not_moved": "⛔ {ref} “{title}”: PR #{number} is on {base}, and the new release {latest} does not "
                    "contain it; not merging and not moving it. What to do: tell Hermes how to rebase.",
    "pr_merged": "✅ {ref} “{title}”: PR #{number} merged into {base}.",
    "clone_left": "ℹ️ {ref} “{title}”: the project clone was not updated after the merge into {base}: {why}. What to do: "
                  "update it yourself (`git pull --ff-only`).",
    "no_release": "⛔ {project}: no release found ({error}); not opening or merging PRs.",
    "event_given_up": "⛔ {project}: event {id} ({kind}) was not handled after {attempts} tries ({error}). \n"
                      "What to do: singlepane events show {id}, fix the cause, run singlepane events run.",
    "event_item": "Event {id} ({kind}) was not handled after {attempts} tries: {error}. What to do: singlepane events show {id}, "
                  "fix the cause, run singlepane events run; the event is then handled and this item closes by itself.",
    "role_owner_item": "{ref} “{title}”: the role {role} ended with the verdict {verdict} and handed the decision to the owner. Its summary: {summary}.{findings} "
                       "Decide how to go on; close the item when you have.",
    "stand_item_status": "Run {ref} “{title}”: the stand cannot say whether its lease is alive after a restart, so it is neither reused \
nor replaced: {evidence}. What to do: check the lease on the stand and close the item; the run goes on once the stand answers.",
    "stand_item_release": "Run {ref} “{title}”: the stand did not confirm the release of the lease: {evidence}. The lease stays recorded \
and is not counted as released; the release is repeated on every pass. What to do: release it on the stand by hand if it does not clear by itself.",
    "stand_item_closed": "The stand confirmed the release: {evidence}.",
    "merge_reset_item": "PR #{number} {ref} “{title}”: the head moved to {head} after the approval at {approved}, so the merge condition "
                        "no longer holds. It needs a new review (or the orchestrator's decision to accept this head); close the item when it has one.",
    "status_item_stop": "Card {ref} “{title}” was moved to “{status}” during the run. Stop the run? It does not stop by itself and "
                        "writes no status while this item is open: close the item to let the run go on.",
    "status_item_no_intent": "Run {ref} “{title}” ended without a merge but started before the status journal: the card's "
                             "status at the claim is unknown and was left as it is. Put the card's status back by hand.",
    "merge_failed": "⛔ {ref} “{title}”: the merge or the PR move failed ({error}).",
    "checkpoint_failed": "⛔ {ref} “{title}”: the check before removal is not confirmed ({error}).",
    "deliver_failed": "⛔ {ref} “{title}”: could not {what} ({error}). What to do: "
                      "tell Hermes in the chat “sort out {id}”.",
    "what_local": "merge into the local master",
    "what_pr": "open the PR or push",
    "ld_stop": "⛔ {ref} “{title}”: {text}",
    "ld_wait": "⏸ {ref} “{title}”: the merge waits: {why}. It passes by itself when that goes away.",
    "ld_held": "the card is held by {holder}, not by {executor}; not merging.",
    "ld_nobody": "nobody",
    "ld_dirty": "the main tree has uncommitted changes (it must be clean)",
    "ld_wrong_branch": "the main tree is on {branch}, not on {target}",
    "ld_detached": "a detached head",
    "ld_live_failed": "the live check after the merge failed: {evidence}. The card is merged and stays with the "
                      "executor; the orchestrator decides.",
    "ld_lease_expired": "the test bench lease expired, the result is not accepted: {error}",
    "ld_step_unconfirmed": "the bench did not confirm the step check: {error}; I will repeat the check myself",
    "ld_step_broken": "the step check does not work: {error}.",
    "ld_check_running": "the check {stage} the merge is running: the tester walks the scenario on head {head}",
    "ld_before": "before", "ld_after": "after",
    "ld_declined": "⏹ {ref} “{title}”: not merged, you answered no on head {head}. The branch {branch} stays.",
    "ld_owner_word": "the owner's word on merging {branch} into {target} (head {head}): answer Yes or No on the "
                     "question in corkboard",
    "ld_lock_busy": "integration.lock is held by another merge",
    "ld_git_refused": "git refused the merge into {target} (a hook or the repository state): {detail}",
    "ld_status_not_written": "⛔ {ref} “{title}”: merged into {target} ({merged}), but the card status is not "
                             "written: {error}. I will retry; there will be no second merge.",
    "ld_merged_live": "✅ {ref} “{title}”: merged into the local {target} ({merged}), the live check passed on "
                      "head {head}, status merged written. The remote is untouched.",
    "ld_merged": "✅ {ref} “{title}”: merged into the local {target} ({merged}), status written. "
                 "The remote is untouched; you push master.",
    "ld_no_allocation": "pre-retirement QA: the project has no Allocation configured",
    "ld_dirty_tree": "pre-retirement QA: the working tree is not clean at {head}",
    "ld_qa_running": "pre-retirement QA: the check of head {head} is still running",
    "ld_qa_no_result": "pre-retirement QA: the result has no Allocation, QA task or valid scenario",
    "ld_merge_failed": "⛔ {ref} “{title}”: {error}. I will retry; there will be no second merge.",
    "ld_live_failed_batch": "the live check after the merge failed: {evidence}. The cards are merged and stay with "
                            "the executor; the orchestrator decides.",
    "ld_cleanup_unconfirmed": "⛔ {ref} “{title}”: the QA cleanup is not confirmed: {error}. "
                              "The Allocation must be reconciled on the server; there will be no second merge.",
    "ld_delete_unconfirmed": "the bench did not confirm closing the Allocation of the step check: {error}; "
                             "I will repeat the DELETE myself",
    "ld_batch_refuses": "the batch does not accept the card: {error}.",
    "ld_owner_word_batch": "the owner's word on merging batch {branch} into {target} (head {head}): answer Yes or "
                           "No on the question in corkboard",
    "ld_batch_check": "the check before the merge is running: the tester walks the scenario on head {head} of "
                      "batch {branch}",
    "ld_in_batch": "✅ {ref} “{title}”: merged into batch {branch} ({merge}); the card stays with the run until "
                   "the batch is merged.",
    "ld_batch_merged_waits": "the batch is merged into {target} ({merge}); the check after the merge is running "
                             "on head {head}",
    "ld_batch_done": "✅ {ref} “{title}”: batch {branch} merged into the local {target} ({merge}). {live}"
                     "The remote is untouched; you push master.",
    "ld_batch_live": "The live check passed on the batch head, the cards are merged. ",
    "mode_pause": "paused: no new cards are taken",
    "mode_busy": "{active} of {max} running",
    "mode_outside": "outside the window {start}–{end}",
    "mode_next": "next start not before {at}",
    "mode_nonstop": "non-stop",
    "mode_window": "window {start}–{end}, every {every} min",
    "mode_until": " (until midnight)",
    "mode_running": "; {active} of {max} running",
    "mode_why": "; {why}",
}

CATALOG = {"ru": RU, "en": EN}

AUDIENCE = {
    "cycle": "owner", "start_failed": "owner", "started": "info", "started_on": "info",
    "stack_sync": "info", "sync_started": "info", "sync_conflict": "info", "sync_check_fails": "info",
    "sync_done": "info", "doctor_fixed": "info", "item_waiting": "owner", "fix_started": "info",
    "health_stop": "orchestrator", "waiter_ready": "owner", "approval_message": "owner",
    "split_ready": "owner", "split_failed": "owner", "review_unreadable": "owner", "review_refused": "owner", "review_stale": "owner",
    "review_sent": "info", "task_done": "info", "retro_conflict": "owner", "publish_title": "owner", "yes_no_publish": "owner",
    "q_head": "owner", "remarks_one": "owner", "remarks_few": "owner", "remarks_many": "owner",
    "q_disputed": "owner", "q_none_disputed": "owner", "q_no_file": "owner", "q_reviewer_says": "owner",
    "q_remark": "owner", "q_owner_decides": "owner", "pr_replies": "info", "pr_asked_again": "info",
    "pr_published": "info", "no_commit": "owner", "declined": "info", "old_base": "owner", "pr_open": "info",
    "verify_stuck": "owner", "pr_moved": "info", "pr_not_moved": "owner", "pr_merged": "info", "clone_left": "owner",
    "no_release": "owner", "event_given_up": "owner", "event_item": "owner", "stand_item_status": "owner", "stand_item_release": "owner", "stand_item_closed": "owner", "merge_reset_item": "owner", "role_owner_item": "owner", "status_item_stop": "owner", "status_item_no_intent": "owner", "merge_failed": "owner", "checkpoint_failed": "owner", "deliver_failed": "owner",
    "what_local": "info", "what_pr": "info", "ld_stop": "orchestrator", "ld_wait": "info",
    "ld_held": "orchestrator", "ld_nobody": "info", "ld_dirty": "orchestrator", "ld_wrong_branch": "orchestrator",
    "ld_detached": "info", "ld_live_failed": "orchestrator", "ld_lease_expired": "orchestrator",
    "ld_step_unconfirmed": "info", "ld_step_broken": "orchestrator", "ld_check_running": "info",
    "ld_before": "info", "ld_after": "info", "ld_declined": "info", "ld_owner_word": "owner",
    "ld_lock_busy": "info", "ld_git_refused": "orchestrator", "ld_status_not_written": "info",
    "ld_merged_live": "info", "ld_merged": "info", "ld_no_allocation": "orchestrator",
    "ld_dirty_tree": "orchestrator", "ld_qa_running": "info", "ld_qa_no_result": "orchestrator",
    "ld_merge_failed": "info", "ld_live_failed_batch": "orchestrator", "ld_cleanup_unconfirmed": "orchestrator",
    "ld_delete_unconfirmed": "info", "ld_batch_refuses": "orchestrator", "ld_owner_word_batch": "owner",
    "ld_batch_check": "info", "ld_in_batch": "info", "ld_batch_merged_waits": "info", "ld_batch_done": "info",
    "ld_batch_live": "info", "mode_pause": "info", "mode_busy": "info", "mode_outside": "info",
    "mode_next": "info", "mode_nonstop": "info", "mode_window": "info", "mode_until": "info",
    "mode_running": "info", "mode_why": "info", "item_gate_question": "owner", "ask_hermes": "owner",
    "action_ask": "owner", "action_invalid": "owner", "action_failed": "owner", "action_off": "info",
    "action_declined": "info", "action_outcome": "info",
}
