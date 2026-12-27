"""``ENABLE_SECURE_SETTINGS=1`` sends every page to HTTPS, but not the deploy's own check (#475).

``scripts/deploy.sh`` asks for ``/readiness/`` over plain HTTP inside the container, where
nothing speaks HTTPS. Django reads the settings once, so each case loads the real ones in a
process of its own.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[2]

# The middleware reads the settings once for each client. A page that fails, because it has no
# database or static files here, still shows that it did not redirect.
ASK = """
import json
import sys

import django

django.setup()

from django.test import Client

answers = {}
for path, protocol in json.loads(sys.argv[1]):
    headers = {"host": "127.0.0.1:8000"}
    if protocol:
        headers["x-forwarded-proto"] = protocol
    answer = Client(raise_request_exception=False).get(path, headers=headers)
    answers[f"{path} {protocol}"] = [
        answer.headers.get("Location"),
        answer.headers.get("Strict-Transport-Security"),
    ]
print(json.dumps(answers))
"""


class SecureSettingsTests(TestCase):
    def ask(self, *requests: tuple[str, str], **environment: str) -> dict[str, list[str | None]]:
        """The redirect and the HSTS header that each path and forwarded protocol gets."""
        process = subprocess.run(
            [sys.executable, "-c", ASK, json.dumps(requests)],
            cwd=ROOT,
            env={
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "taxprotest.settings",
                "ALLOWED_HOSTS": "127.0.0.1",
                # Nothing listens there, so the readiness check fails at once.
                "DATABASE_URL": "postgresql://nobody@127.0.0.1:1/none",
                "CELERY_BROKER_URL": "redis://127.0.0.1:1/0",
                "ENABLE_SECURE_SETTINGS": "1",
                "ENABLE_SECURE_PROXY_SSL_HEADER": "0",
                **environment,
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout.splitlines()[-1])

    def test_only_the_readiness_check_answers_over_plain_http(self):
        answers = self.ask(("/readiness/", ""), ("/about/", ""), ("/about/readiness/", ""))

        self.assertEqual(
            answers,
            {
                "/readiness/ ": [None, None],
                "/about/ ": ["https://127.0.0.1:8000/about/", None],
                "/about/readiness/ ": ["https://127.0.0.1:8000/about/readiness/", None],
            },
        )

    def test_a_proxy_that_ends_https_needs_the_setting_that_believes_its_header(self):
        """Without it, the answer to a request over HTTPS is a redirect to the same address."""
        request = ("/about/", "https")

        self.assertEqual(
            self.ask(request), {"/about/ https": ["https://127.0.0.1:8000/about/", None]}
        )
        self.assertEqual(
            self.ask(request, ENABLE_SECURE_PROXY_SSL_HEADER="1"),
            {"/about/ https": [None, "max-age=604800"]},
        )

    def test_nothing_redirects_while_the_setting_is_off(self):
        answers = self.ask(("/readiness/", ""), ("/about/", ""), ENABLE_SECURE_SETTINGS="0")

        self.assertEqual(answers, {"/readiness/ ": [None, None], "/about/ ": [None, None]})
