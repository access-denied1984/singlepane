"""The journal: append-only JSON lines of one task, one file per repository and task."""
import json
import threading

from singlepane.engine.journal import Journal


def test_the_file_lives_under_the_state_folder_by_repository_and_task(tmp_path):
    journal = Journal("singlepane", "SP-1", root=tmp_path)
    assert journal.path == tmp_path / "journal" / "singlepane" / "SP-1.jsonl"


def test_the_default_root_is_the_users_state_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Journal("r", "t").path == tmp_path / ".local/state/singlepane/journal/r/t.jsonl"


def test_an_unwritten_journal_reads_empty(tmp_path):
    assert Journal("r", "t", root=tmp_path).read() == []


def test_append_then_read_keeps_the_order_and_stamps_the_time(tmp_path):
    journal = Journal("r", "t", root=tmp_path)
    journal.append({"step": "worker", "result": "done", "head": "h1"})
    journal.append({"step": "reviewer", "result": "go", "head": "h1", "source": "owner"})
    entries = journal.read()
    assert [(x["step"], x["result"]) for x in entries] == [("worker", "done"), ("reviewer", "go")]
    assert all("at" in x for x in entries)
    assert entries[1]["source"] == "owner"


def test_every_entry_is_one_line(tmp_path):
    journal = Journal("r", "t", root=tmp_path)
    journal.append({"step": "a", "result": "ok", "text": "two\nlines"})
    lines = journal.path.read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["text"] == "two\nlines"


def test_a_torn_last_line_is_ignored(tmp_path):
    journal = Journal("r", "t", root=tmp_path)
    journal.append({"step": "a", "result": "ok"})
    with journal.path.open("a") as handle:
        handle.write('{"step": "b", "res')
    assert [x["step"] for x in journal.read()] == ["a"]


def test_parallel_appends_lose_nothing(tmp_path):
    journal = Journal("r", "t", root=tmp_path)
    threads = [threading.Thread(target=journal.append, args=({"step": "s", "result": str(i)},)) for i in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(int(x["result"]) for x in journal.read()) == list(range(40))


def test_an_append_after_a_torn_line_leaves_no_corrupt_line(tmp_path):
    journal = Journal("r", "t", root=tmp_path)
    journal.append({"step": "a", "result": "ok"})
    with journal.path.open("a") as handle:
        handle.write('{"step": "b", "res')
    journal.append({"step": "c", "result": "ok"})
    assert [x["step"] for x in journal.read()] == ["a", "c"]
    assert all(json.loads(line) for line in journal.path.read_text().splitlines())


def test_a_corrupt_middle_line_is_an_error(tmp_path):
    journal = Journal("r", "t", root=tmp_path)
    journal.path.parent.mkdir(parents=True)
    journal.path.write_text('{"step": "a"}\nnot json\n{"step": "c"}\n')
    try:
        journal.read()
    except ValueError:
        return
    raise AssertionError("a corrupt middle line was read")


def test_all_lists_names_of_any_workflow_and_the_notices_apart(tmp_path):
    for name in ("12", "x-3", "0", "9"):
        Journal("o/r", name, root=tmp_path).append({"step": "s", "result": "ok"})
    assert Journal.all(tmp_path) == [("o/r", "9"), ("o/r", "12"), ("o/r", "x-3")]
    assert Journal.all(tmp_path, notices=True)[0] == ("o/r", "0")
    assert Journal("o/r", 12, root=tmp_path).path == Journal("o/r", "12", root=tmp_path).path
