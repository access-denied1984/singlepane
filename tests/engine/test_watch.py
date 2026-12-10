"""The event log and the journal watcher: events of every process, in order, durable, never twice, never lost."""
from vataga import shipped
import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga.engine import api, events, settings, watch
from vataga.engine.journal import Journal

ROOT = Path(__file__).resolve().parents[2]


def journal(state, repository="acme/app", task=1):
    return Journal(repository, task, state)


def python(code, *args):
    return subprocess.run([sys.executable, "-c", code, *map(str, args)], cwd=ROOT, check=True,
                          env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin"}, capture_output=True)


def lines(state):
    return [json.loads(line) for line in (Path(state) / "events.jsonl").read_text().splitlines()]


def test_append_from_another_process_is_seen(tmp_path):
    watcher = watch.Watcher(tmp_path)
    python("import sys; from vataga.engine.journal import Journal; "
           "Journal('acme/app', 7, sys.argv[1]).append({'step': 'worker', 'result': 'done'})", tmp_path)
    [(ref, index, entry)] = watcher.changes()
    assert (ref, index, entry["step"], entry["result"]) == ("acme/app#7", 0, "worker", "done")


def test_torn_line_waits_for_completion(tmp_path):
    watcher = watch.Watcher(tmp_path)
    path = journal(tmp_path).path
    path.parent.mkdir(parents=True)
    path.write_text('{"step": "a"}\n{"step": "b", "res')
    assert [(i, e["step"]) for _, i, e in watcher.changes()] == [(0, "a")]
    path.write_text('{"step": "a"}\n{"step": "b", "result": "ok"}\n')
    assert [(i, e["step"]) for _, i, e in watcher.changes()] == [(0, "a"), (1, "b")]


def test_changes_do_not_repeat_once_published(tmp_path):
    log, watcher = events.Log(tmp_path, 100), watch.Watcher(tmp_path)
    journal(tmp_path).append({"step": "a"})
    assert len(watcher.publish(log)) == 1
    assert watcher.changes() == []
    journal(tmp_path).append({"step": "b"})
    assert [index for _, index, _ in watcher.publish(log)] == [1]
    assert [(e["kind"], e["ref"], e["index"]) for e in lines(tmp_path)] == [("journal", "acme/app#1", 0), ("journal", "acme/app#1", 1)]


def test_journals_that_exist_before_the_first_start_are_not_events(tmp_path):
    journal(tmp_path).append({"step": "old"})
    watcher = watch.Watcher(tmp_path)
    assert watcher.changes() == []
    journal(tmp_path).append({"step": "new"})
    assert [index for _, index, _ in watcher.changes()] == [1]


def test_reconnect_replays_interleaved_tasks_and_queue(tmp_path):
    log, watcher = events.Log(tmp_path, 100), watch.Watcher(tmp_path)
    journal(tmp_path, task=1).append({"step": "a1"})
    journal(tmp_path, "other/repo", 2).append({"step": "b1"})
    watcher.publish(log)
    seen = log.last()
    log.append("queue", {"queue": {"mode": "pause"}})
    journal(tmp_path, task=1).append({"step": "a2"})
    journal(tmp_path, "other/repo", 2).append({"step": "b2"})
    watcher.publish(log)
    missed = log.after(seen)
    assert [event["kind"] for event in missed] == ["queue", "journal", "journal"]
    assert sorted(event["entry"]["step"] for event in missed[1:]) == ["a2", "b2"]
    assert [event["seq"] for event in missed] == list(range(seen + 1, seen + 4))


def test_seq_survives_daemon_restart(tmp_path):
    log = events.Log(tmp_path, 100)
    assert [log.append("queue", {"queue": {}}) for _ in range(3)] == [1, 2, 3]
    again = events.Log(tmp_path, 100)
    assert again.last() == 3 and again.append("queue", {"queue": {}}) == 4


def test_crash_after_log_before_position_no_duplicate(tmp_path):
    log, watcher = events.Log(tmp_path, 100), watch.Watcher(tmp_path)
    journal(tmp_path).append({"step": "a"})
    [(ref, index, entry)] = watcher.changes()
    assert log.append("journal", {"ref": ref, "index": index, "entry": entry}, key=(ref, index)) == 1
    restarted = watch.Watcher(tmp_path)         # the checkpoint was never written
    assert restarted.changes() == []
    assert log.append("journal", {"ref": ref, "index": index, "entry": entry}, key=(ref, index)) is None
    assert len(lines(tmp_path)) == 1


def test_crash_before_log_replays_line(tmp_path):
    log, watcher = events.Log(tmp_path, 100), watch.Watcher(tmp_path)
    journal(tmp_path).append({"step": "a"})
    watcher.publish(log)
    journal(tmp_path).append({"step": "b"})
    assert len(watcher.changes()) == 1          # read, then the process dies before the log append
    restarted = watch.Watcher(tmp_path)
    assert [(index, entry["step"]) for _, index, entry in restarted.publish(log)] == [(1, "b")]
    assert [event["index"] for event in lines(tmp_path)] == [0, 1]


def test_quiet_journal_after_compaction_not_replayed(tmp_path):
    log, watcher = events.Log(tmp_path, 100), watch.Watcher(tmp_path)
    journal(tmp_path).append({"step": "quiet"})
    watcher.publish(log)
    for number in range(150):
        log.append("queue", {"queue": {"n": number}})
    assert all(event["kind"] == "queue" for event in lines(tmp_path))      # the journal event was evicted
    assert watch.Watcher(tmp_path).changes() == []
    assert watch.Watcher(tmp_path).publish(log) == []


def test_crash_mid_batch_larger_than_keep(tmp_path):
    log, watcher = events.Log(tmp_path, 100), watch.Watcher(tmp_path)
    for number in range(250):
        journal(tmp_path).append({"step": f"s{number}"})
    batch = watcher.changes()
    assert len(batch) == 250
    for ref, index, entry in batch[:180]:       # a batch over `events_keep`; the process dies before the checkpoint
        log.append("journal", {"ref": ref, "index": index, "entry": entry}, key=(ref, index))
    assert [event["index"] for event in lines(tmp_path)] == list(range(180))      # none of them evicted
    restarted = watch.Watcher(tmp_path)
    assert [index for _, index, _ in restarted.publish(events.Log(tmp_path, 100))] == list(range(180, 250))
    assert [event["index"] for event in lines(tmp_path)] == list(range(250))
    for number in range(150):                   # now checkpointed: compaction may evict them
        log.append("queue", {"queue": {}})
    assert not any(event["kind"] == "journal" for event in lines(tmp_path))


def test_concurrent_appenders_distinct_seq(tmp_path):
    code = ("import sys; from vataga.engine.events import Log; log = Log(sys.argv[1], 100000)\n"
            "for n in range(60): log.append('queue', {'who': sys.argv[2], 'n': n})")
    first = subprocess.Popen([sys.executable, "-c", code, str(tmp_path), "a"], cwd=ROOT, env={"PYTHONPATH": str(ROOT)})
    second = subprocess.Popen([sys.executable, "-c", code, str(tmp_path), "b"], cwd=ROOT, env={"PYTHONPATH": str(ROOT)})
    assert first.wait() == 0 and second.wait() == 0
    assert [event["seq"] for event in lines(tmp_path)] == list(range(1, 121))
    for who in "ab":
        assert [e["n"] for e in lines(tmp_path) if e["who"] == who] == list(range(60))


def test_old_id_gets_reset(tmp_path):
    log = events.Log(tmp_path, 100)
    for number in range(150):
        log.append("queue", {"queue": {"n": number}})
    assert log.after(1) == events.RESET
    assert log.after(log.last()) == []
    assert log.after(log.last() + 5) == events.RESET            # an id from another log
    assert [event["seq"] for event in log.after(log.last() - 3)] == [log.last() - 2, log.last() - 1, log.last()]
    assert len(lines(tmp_path)) <= 110


def test_keepalive_comment(tmp_path):
    log, now = events.Log(tmp_path, 100), [0.0]

    def sleep(ticks, seconds):
        now[0] += seconds

    chunks = events.stream(log, None, keepalive=15, interval=1, clock=lambda: now[0], closing=lambda: False, wait=sleep)
    assert next(chunks) == b": keepalive\n\n" and now[0] == 15
    log.append("queue", {"queue": {}})
    assert next(chunks).startswith(b"id: 1\nevent: queue\ndata: ")
    assert next(chunks) == b": keepalive\n\n" and now[0] == 31      # the event came at 16 s


def test_stream_replays_from_last_event_id_and_resets_old_ids(tmp_path):
    log = events.Log(tmp_path, 100)
    for number in range(3):
        log.append("queue", {"queue": {"n": number}})
    quiet = lambda ticks, seconds: pytest.fail("nothing to wait for")
    chunks = events.stream(log, 1, keepalive=15, interval=1, clock=lambda: 0.0, closing=lambda: False, wait=quiet)
    assert [next(chunks).split(b"\n")[0] for _ in range(2)] == [b"id: 2", b"id: 3"]
    for number in range(150):
        log.append("queue", {"queue": {}})
    chunks = events.stream(log, 1, keepalive=15, interval=1, clock=lambda: 0.0, closing=lambda: False, wait=quiet)
    assert next(chunks) == f"id: {log.last()}\nevent: reset\ndata: {{}}\n\n".encode()


def test_event_stream_over_http_shows_a_cli_write_within_two_seconds(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[api]\ntoken_file = "{tmp_path / "api.token"}"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    state = tmp_path / "state"
    log = events.Log(state, 100)
    server = api.Server(SimpleNamespace(state=state), loaded, ports=(0, 0), log=log)
    server.start()
    import threading
    stop = threading.Event()
    publisher = threading.Thread(target=watch.run, args=(watch.Watcher(state), log, stop, 1), daemon=True)
    publisher.start()
    try:
        url = f"http://127.0.0.1:{server.local_port}/api/events?auth={api.token(loaded)}"
        with urllib.request.urlopen(url, timeout=5) as answer:
            assert answer.headers["Content-Type"] == "text/event-stream"
            python("import sys; from vataga.engine.journal import Journal; "
                   "Journal('acme/app', 3, sys.argv[1]).append({'step': 'answer'})", state)
            frame = []
            while (line := answer.readline().decode()) != "\n":
                frame.append(line)
        assert frame[0] == "id: 1\n" and frame[1] == "event: journal\n"
        assert json.loads(frame[2][len("data: "):])["entry"]["step"] == "answer"
    finally:
        stop.set()
        server.stop()
        publisher.join()
