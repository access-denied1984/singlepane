import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
HOOK = [sys.executable, "-m", "agent_harness", "hook", "question-first"]


def run(payload):
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return subprocess.run(HOOK, input=data, capture_output=True, text=True, timeout=10, cwd=ROOT)


class QuestionFirst(unittest.TestCase):

    def test_question_gets_the_reminder(self):
        for prompt in ("а почему тесты упали?", "Что дальше? Сделай отчёт.", "ок\nзачем это?"):
            with self.subTest(prompt=prompt):
                result = run({"hook_event_name": "UserPromptSubmit", "prompt": prompt})
                output = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "UserPromptSubmit")
                self.assertIn("Answer it in words first", output["additionalContext"])

    def test_no_question_adds_nothing(self):
        for prompt in ("сделай отчёт", "открой https://example.com/page?id=1", "запусти `ls ?*`",
                       "<task-notification>что дальше?</task-notification>", "[SYSTEM NOTIFICATION] done?",
                       "смотри:\n```\nif a?b:c\n```"):
            with self.subTest(prompt=prompt):
                result = run({"hook_event_name": "UserPromptSubmit", "prompt": prompt})
                self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_broken_input_adds_nothing(self):
        for payload in ("not json", "[]", {"prompt": None}):
            with self.subTest(payload=payload):
                self.assertEqual(run(payload).stdout, "")


if __name__ == "__main__":
    unittest.main()
