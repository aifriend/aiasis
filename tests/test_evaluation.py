"""Tests for the deterministic replay evaluator."""

import unittest
from pathlib import Path

from config import DEFAULT_PROMPT_BY_MODE
from evaluation import ReplayCase, evaluate_cases, load_cases, replay_config


class ReplayEvaluationTests(unittest.IsolatedAsyncioTestCase):
    async def test_repository_fixtures_execute_and_report_fields(self) -> None:
        cases = load_cases(Path("config/evaluations/practice_cases.json"))
        self.assertGreaterEqual(len(cases), 6)

        report = await evaluate_cases(cases[:2], replay_config())

        self.assertEqual(report["total_cases"], 2)
        self.assertIn("pass_rate", report)
        self.assertIn("correct_first_failures", report)
        self.assertEqual(
            [result["id"] for result in report["results"]],
            ["correct_first_attempt", "incorrect_first_attempt"],
        )
        for result in report["results"]:
            self.assertIn("expected", result)
            self.assertIn("actual", result)

    async def test_incorrect_attempt_fixture_is_a_valid_control(self) -> None:
        case = ReplayCase(
            id="incorrect",
            practice_step="feedback",
            current_challenge="Say this: I go to work by bus.",
            transcript="go to work by bus.",
            llm_response="RETRY: Say: I go to work by bus. Again.",
            expected_outcome="spoken",
            expected_step="assessment",
            expected_advance=False,
            expected_retry_count=0,
        )

        report = await evaluate_cases([case], replay_config())

        self.assertEqual(report["passed_cases"], 1)
        self.assertEqual(report["results"][0]["actual"]["practice_advance"], False)


if __name__ == "__main__":
    unittest.main()
