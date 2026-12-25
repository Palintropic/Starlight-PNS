# tests/test_ws_run_limits.py — /ws/run 的参数由客户端给，花多少由服务端定。
#
# 运行: python -m unittest tests.test_ws_run_limits -v
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from pns.interfaces import simulate  # noqa: E402
from pns.interfaces.authz import PRINCIPAL_SCOPE_KEY  # noqa: E402
from pns.logic.simulation import MAX_GENERATION_TOKENS  # noqa: E402
from pns.runtime.reload import DEFAULT_STOP_TIMEOUT, SessionLimitReached, SessionSupervisor  # noqa: E402
from pns.runtime.session_runtime import (  # noqa: E402
    MAX_API_DELAY_SECONDS,
    MAX_SESSION_TURNS,
    MAX_SESSIONS_PER_OWNER,
    MAX_TEMPERATURE,
    SessionRuntime,
    SessionSetupError,
)
from test_simulate_ws import _FakeRuntime, _params, _socket  # noqa: E402


class _CreateCase(unittest.TestCase):
    def setUp(self):
        self.supervisor = SessionSupervisor()
        for target, value in (
            ("pns.runtime.provider_settings.read_env_key", "test-key"),
            ("pns.runtime.session_runtime.router_mod.create_client", object()),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def create(self, owner=None, **params):
        return SessionRuntime.create(params, supervisor=self.supervisor, owner=owner)


class ParameterLimitTests(_CreateCase):
    def test_the_upper_bounds_themselves_are_allowed(self):
        runtime = self.create(
            max_turns=MAX_SESSION_TURNS,
            max_tokens=MAX_GENERATION_TOKENS,
            temperature=MAX_TEMPERATURE,
            api_delay=MAX_API_DELAY_SECONDS,
        )
        self.assertEqual(runtime.max_turns, MAX_SESSION_TURNS)

    def test_anything_past_a_bound_is_refused(self):
        for params in (
            {"max_turns": MAX_SESSION_TURNS + 1},
            {"max_turns": 0},
            {"max_tokens": MAX_GENERATION_TOKENS + 1},
            {"max_tokens": 0},
            {"temperature": MAX_TEMPERATURE + 0.1},
            {"temperature": -0.1},
            {"api_delay": MAX_API_DELAY_SECONDS + 1},
            {"api_delay": -1},
        ):
            with self.subTest(params=params), self.assertRaises(SessionSetupError):
                self.create(**params)
        self.assertEqual(self.supervisor.live_session_ids(), [])

    def test_the_non_finite_numbers_json_lets_through_are_refused(self):
        for name in ("max_turns", "max_tokens", "temperature", "api_delay"):
            for literal in ("NaN", "Infinity", "-Infinity"):
                params = json.loads(f'{{"{name}": {literal}}}')
                with self.subTest(params=params), self.assertRaises(SessionSetupError):
                    self.create(**params)


class ModelTests(_CreateCase):
    def test_the_client_cannot_pick_another_model(self):
        for model in ("some-expensive-model", ["x"], {"a": 1}, 0, False):
            with self.subTest(model=model), self.assertRaises(SessionSetupError):
                self.create(model=model)

    def test_naming_the_active_model_is_fine(self):
        active = self.create().model
        self.assertEqual(self.create(model=active).model, active)


class ConcurrencyTests(_CreateCase):
    def test_an_owner_is_capped_and_gets_the_slot_back(self):
        held = [self.create(owner="u1") for _ in range(MAX_SESSIONS_PER_OWNER)]
        with self.assertRaises(SessionSetupError):
            self.create(owner="u1")
        self.assertEqual(len(self.supervisor.live_session_ids()), MAX_SESSIONS_PER_OWNER)
        self.create(owner="u2")
        held[0].close()
        self.create(owner="u1")

    def test_a_refusal_takes_no_slot(self):
        self.supervisor.admit("a", object(), owner="u", owner_limit=1)
        for _ in range(2):
            with self.assertRaises(SessionLimitReached):
                self.supervisor.admit("b", object(), owner="u", owner_limit=1)
        self.supervisor.release("a")
        self.assertTrue(self.supervisor.wait_until_idle(0))
        self.supervisor.admit("b", object(), owner="u", owner_limit=1)


class OwnerWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_owner_is_the_principal_not_the_connection(self):
        ws, _ = _socket([_params()], sends_before_gone=99)
        ws.scope[PRINCIPAL_SCOPE_KEY] = SimpleNamespace(principal_id="u-7")
        with patch.object(
            simulate.SessionRuntime, "create", return_value=_FakeRuntime()
        ) as create:
            await simulate.run_simulation(ws)
        self.assertEqual(create.call_args.kwargs["owner"], "u-7")

    async def test_connections_without_a_principal_still_share_a_cap(self):
        ws, _ = _socket([_params()], sends_before_gone=99)
        with patch.object(
            simulate.SessionRuntime, "create", return_value=_FakeRuntime()
        ) as create:
            await simulate.run_simulation(ws)
        self.assertTrue(create.call_args.kwargs["owner"])

    def test_a_sleeping_session_can_still_leave_within_the_reload_timeout(self):
        self.assertLessEqual(MAX_API_DELAY_SECONDS * 2, DEFAULT_STOP_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
