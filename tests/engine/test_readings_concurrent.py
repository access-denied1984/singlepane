"""Readings of several providers recorded at the same moment: none fails, none is lost."""
import threading
from datetime import datetime, timedelta, timezone

from vataga.accounts.usage import Window, Windows
from vataga.engine import providers

NOW = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc)


def test_concurrent_readings_all_kept(tmp_path):
    names = [f"p{n}" for n in range(16)]
    errors, start = [], threading.Barrier(len(names))

    def record(name):
        start.wait()
        try:
            for step in range(20):
                reading = Windows(Window(step, NOW + timedelta(hours=1)), Window(step, NOW + timedelta(days=2)))
                providers.record_reading(tmp_path, f"{name}-{step}", reading, NOW)
        except Exception as error:      # what the test is about: no writer may fail
            errors.append(error)

    threads = [threading.Thread(target=record, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert {line["provider"] for line in providers.readings(tmp_path)} == {f"{n}-{s}" for n in names for s in range(20)}
    assert not list(tmp_path.glob("*.tmp"))
