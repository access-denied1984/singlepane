"""`parse_claude_usage` against the texts Claude Code's `/usage` prints (subscription windows)."""
from datetime import datetime, timezone

import pytest

from vataga.accounts.usage import UsageError, parse_claude_usage

NOW = datetime(2026, 12, 11, 19, 45, tzinfo=timezone.utc)

# Recorded from `claude -p /usage --output-format json` (the `result` field), 2026-12-11.
CURRENT = """You are currently using your subscription to power your Claude Code usage

Current session: 0% used · 11m of 5h · resets Dec 12, 12:30am (UTC)
Current week (all models): 91% used · day 6 of 7 · resets Dec 13, 3pm (UTC)
Current week (Fable): 0% used · resets Dec 13, 3pm (UTC)

What's contributing to your usage?
Approximate · sessions on this machine only · shares overlap
"""

EARLIER = """You are currently using your subscription to power your Claude Code usage

Current session: 12% used · resets Dec 12, 12:30am (UTC)
Current week (all models): 40% used · resets Dec 13, 3pm (UTC)
"""


def test_current_format_with_elapsed_parts():
    session, week = parse_claude_usage(CURRENT, NOW)
    assert (session.used_pct, session.resets_at) == (0, datetime(2026, 12, 12, 0, 30, tzinfo=timezone.utc))
    assert (week.used_pct, week.resets_at) == (91, datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc))


def test_earlier_format_still_read():
    session, week = parse_claude_usage(EARLIER, NOW)
    assert (session.used_pct, week.used_pct) == (12, 40)
    assert week.resets_at == datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)


def test_a_window_without_a_reset():
    session, week = parse_claude_usage(EARLIER.replace(" · resets Dec 12, 12:30am (UTC)", ""), NOW)
    assert (session.used_pct, session.resets_at) == (12, None)


def test_a_model_week_is_not_the_all_models_week():
    text = CURRENT.replace("Current week (all models): 91% used · day 6 of 7 · resets Dec 13, 3pm (UTC)\n", "")
    with pytest.raises(UsageError, match="no session or weekly line"):
        parse_claude_usage(text, NOW)


def test_not_on_the_subscription():
    with pytest.raises(UsageError, match="not on the subscription"):
        parse_claude_usage("Estimated cost:        $0.0000\n", NOW)
