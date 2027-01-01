"""Regressions for the 2027-01 audit re-check: listen address, .env values,
request size, world IDs, password-change throttling and review attribution."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_auth_api import ADMIN_TOKEN, ApiTestCase, OPERATOR_PASSWORD

from pns.interfaces.body_limit import MAX_BODY_BYTES
from pns.interfaces.security import LOGIN_MAX_FAILURES, DeploymentSettings
from pns.runtime.persistence.naming import WorldIdError, validate_world_id
from scripts import oobe

NEW_PASSWORD = "self-new-password-01"


class ListenAddressTests(unittest.TestCase):
    def test_development_listens_on_loopback_only(self):
        settings = DeploymentSettings(mode="development", admin_token=None)
        self.assertEqual(settings.default_host, "127.0.0.1")

    def test_production_listens_on_all_interfaces_for_the_port_mapping(self):
        settings = DeploymentSettings(mode="production", admin_token=ADMIN_TOKEN)
        self.assertEqual(settings.default_host, "0.0.0.0")


class WorldIdTests(unittest.TestCase):
    def test_trailing_newline_is_rejected(self):
        self.assertEqual(validate_world_id("abc"), "abc")
        for bad in ("abc\n", "abc\r\n", "a\nbc", "\nabc"):
            with self.subTest(bad=bad), self.assertRaises(WorldIdError):
                validate_world_id(bad)


class EnvValueTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env_file = Path(directory.name) / ".env"
        self.env_file.write_text("KEEP=1\n", encoding="utf-8")

    def test_write_env_rejects_line_breaks_before_touching_the_file(self):
        good = {"model": "m", "api_key": "k", "generator_model": "g", "evaluator_model": "e"}
        for field in good:
            for sep in ("\n", "\r", "\x00", "\u2028"):
                values = {**good, field: f"secret{sep}PNS_ENV=x"}
                with self.subTest(field=field, sep=sep), \
                        patch.object(oobe, "ENV_FILE", self.env_file):
                    with self.assertRaises(ValueError) as error:
                        oobe.write_env(oobe.PROVIDERS["1"], **values)
                    self.assertNotIn("secret", str(error.exception))
                self.assertEqual(self.env_file.read_text(encoding="utf-8"), "KEEP=1\n")

    def test_the_api_answers_400_without_writing_or_echoing(self):
        with patch("pns.interfaces.config.write_and_reload") as write:
            response = self.client.post(
                "/api/config",
                headers=self.bearer,
                json={"provider_key": "1", "model": "m", "api_key": "secret\nPNS_ENV=x"},
            )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotIn("secret", response.text)
        write.assert_not_called()


class BodyLimitTests(ApiTestCase):
    def assert_too_large(self, response):
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(response.json()["detail"]["category"], "body_too_large")

    def test_declared_length_is_refused_on_the_public_login_route(self):
        self.assert_too_large(
            self.client.post("/api/auth/login", content=b"x" * (MAX_BODY_BYTES + 1))
        )

    def test_chunked_body_is_counted_while_reading(self):
        def chunks():
            for _ in range(MAX_BODY_BYTES // 65536 + 1):
                yield b"x" * 65536

        self.assert_too_large(self.client.post("/api/auth/login", content=chunks()))

    def test_a_body_at_the_limit_still_reaches_the_route(self):
        payload = json.dumps({"username": "nobody", "password": "wrong"}).encode()
        response = self.client.post(
            "/api/auth/login",
            content=payload.ljust(MAX_BODY_BYTES),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 401, response.text)

    def test_unauthenticated_requests_still_get_401(self):
        response = self.client.post(
            "/api/review/decision", content=b"x" * (MAX_BODY_BYTES + 1)
        )
        self.assertEqual(response.status_code, 401)


class PasswordChangeThrottleTests(ApiTestCase):
    def change(self, client, current, new=NEW_PASSWORD):
        return client.post(
            "/api/auth/password",
            json={"current_password": current, "new_password": new},
        )

    def test_repeated_wrong_guesses_block_even_the_right_password(self):
        client = self.as_operator()
        for _ in range(LOGIN_MAX_FAILURES):
            self.assertEqual(self.change(client, "wrong-password").status_code, 400)
        blocked = self.change(client, OPERATOR_PASSWORD)
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked.headers)
        self.assertEqual(blocked.json()["detail"]["category"], "too_many_attempts")
        # Login keeps its own budget.
        self.as_operator()

    def test_failed_logins_do_not_block_a_password_change(self):
        client = self.as_operator()
        for _ in range(LOGIN_MAX_FAILURES + 1):
            last = self.client.post(
                "/api/auth/login",
                json={"username": "operator-one", "password": "wrong-password"},
            )
        self.assertEqual(last.status_code, 429)
        self.assertEqual(self.change(client, OPERATOR_PASSWORD).status_code, 200)

    def test_an_unacceptable_new_password_is_not_a_wrong_guess(self):
        client = self.as_operator()
        for _ in range(LOGIN_MAX_FAILURES + 1):
            self.assertEqual(self.change(client, OPERATOR_PASSWORD, "x").status_code, 400)
        self.assertEqual(self.change(client, OPERATOR_PASSWORD).status_code, 200)
        self.assertEqual(self.app.state.admin_auth.password_throttle._inflight, {})


class ReviewAttributionTests(ApiTestCase):
    def test_the_operator_is_recorded_and_cannot_be_forged(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "review_decisions.jsonl"
            with patch("pns.interfaces.review.REVIEW_DECISIONS_FILE", target):
                response = self.as_operator().post("/api/review/decision", json={
                    "session_id": "s", "turn": 1, "character": "mizuki",
                    "decision": "approve", "decided_by": "someone-else",
                })
            self.assertEqual(response.status_code, 200, response.text)
            record = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(record["decided_by"], self.operator.principal_id)


if __name__ == "__main__":
    unittest.main()
