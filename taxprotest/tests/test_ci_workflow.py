"""The jobs of ci.yml: a merge waits for every one of them.

Branch protection knows two jobs by name. GitHub counts a required job that was skipped as passed,
so the last job has to run after a failure too, and to name every job that it answers for.
scripts/tests/test_ci_result.sh runs its command.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

#: As the settings of the repository on GitHub name them.
REQUIRED = {"Quality gates & test suite", "Rust checks (hcad_fast)"}
LOOKUP = "passed-run"
RESULT = "quality-gates"


class CiWorkflowTests(SimpleTestCase):
    def setUp(self):
        self.jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def test_the_required_jobs_exist(self):
        self.assertLessEqual(REQUIRED, {job["name"] for job in self.jobs.values()})

    def test_every_other_job_is_one_that_the_last_job_waits_for(self):
        others = {key for key, job in self.jobs.items() if job["name"] not in REQUIRED}

        self.assertEqual(set(self.jobs[RESULT]["needs"]), others)
        self.assertIn(LOOKUP, others)

    def test_the_last_job_is_skipped_only_when_these_files_passed_before(self):
        self.assertEqual(self.jobs[RESULT]["if"], "${{ always() && !needs.passed-run.outputs.id }}")

    def test_no_failure_is_hidden_from_the_last_job(self):
        for key, job in self.jobs.items():
            if key == LOOKUP:
                continue
            with self.subTest(job=key):
                self.assertNotIn("continue-on-error", job)
                for step in job["steps"]:
                    self.assertNotIn("continue-on-error", step)

    def test_each_shard_gets_its_number_and_their_count_from_github(self):
        [step] = [step for step in self.jobs["tests"]["steps"] if "pytest" in step.get("run", "")]

        # Written by hand, a number could be missing, and its tests would never run.
        self.assertEqual(
            step["env"]["SHARD"], "${{ strategy.job-index }}/${{ strategy.job-total }}"
        )
        self.assertIn('--shard "$SHARD"', step["run"])
