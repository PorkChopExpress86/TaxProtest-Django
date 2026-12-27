"""Celery's own lines reach the container log of a worker and of beat, once each (#462).

Logging setup is global, so it runs in a process of its own.
"""

import os
import subprocess
import sys
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[2]

# What a worker does as it starts, then one task that works and one that fails.
AS_A_WORKER = """
import logging

import django

django.setup()

from taxprotest.celery import app


@app.task(name="works")
def works():
    print("a line that the task prints")
    logging.getLogger("counties.example").info("a line of the county code")


@app.task(name="fails")
def fails():
    raise ValueError("the reason")


app.log.setup(loglevel="INFO", redirect_stdouts=True)
works.apply()
fails.apply()
logging.getLogger("celery.beat").info("a line of beat")
"""


class CeleryLoggingTests(TestCase):
    def test_each_line_reaches_the_log_once_after_a_worker_set_logging_up(self):
        process = subprocess.run(
            [sys.executable, "-c", AS_A_WORKER],
            cwd=ROOT,
            env=os.environ | {"DJANGO_SETTINGS_MODULE": "taxprotest.settings", "LOG_LEVEL": "INFO"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
        )

        self.assertEqual(process.returncode, 0, process.stdout)
        for line in (
            "Task works[",
            "succeeded in",
            "a line that the task prints",
            "Task fails[",
            "raised unexpected: ValueError('the reason')",
            "Traceback (most recent call last):",
            "\nValueError: the reason",
            "a line of beat",
            "a line of the county code",
        ):
            with self.subTest(line):
                self.assertEqual(process.stdout.count(line), 1, process.stdout)
