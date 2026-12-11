import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from pns.interfaces.usage_meter import MeteredClient, UsageMeter
from pns.logic import openai_responses
from pns.logic import router as router_mod
from pns.logic.simulation import GenerationTruncated, call_character
from pns.runtime.provider_settings import (
    API_FORMAT_SIWC,
    EMPTY_DOCUMENT,
    SIWC_ACCOUNT,
    SIWC_CARD,
    ProviderSettingsError,
    Secret,
    builtin_catalog,
    load_model_settings,
    new_account,
    put_card,
    set_active,
    settings_from_document,
    validate_for_publish,
    validate_settings,
)
from pns.runtime.siwc_profile import (
    DEFAULT_PROFILE_ID,
    SIWC_DEFAULT_SCOPES,
    SIWC_ISSUER,
    SiwcProfile,
    SiwcSecret,
    ensure_host_id,
    save_profile,
)
from pns.runtime.usage_ledger import (
    OPERATION_OK,
    PATH_GENERATION,
    Prices,
    UsageLedger,
    normalize_usage,
)


def _save_connected_profile(settings_dir: Path, *, model: str = "gpt-5.6-luna") -> None:
    host_id = ensure_host_id(settings_dir)
    prof = SiwcProfile(
        profile_id=DEFAULT_PROFILE_ID,
        email="ena@example.com",
        issuer=SIWC_ISSUER,
        subject="sub_ena_1",
        client_id="oaiapp_ena_1",
        ext_agent_host_id=host_id,
        id_token=Secret("id_tok"),
        access_token=Secret("at_tok_valid"),
        refresh_token=Secret("rt_tok_valid"),
        token_type="Bearer",
        expires_at="2030-01-01T00:00:00+00:00",
        scopes=SIWC_DEFAULT_SCOPES,
        model=model,
        saved_at="2026-12-09T00:00:00+00:00",
    )
    save_profile(settings_dir, prof, host_id=host_id)


class _Fake401Error(RuntimeError):
    status_code = 401


class _FakeResponsesAPI:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        return self._handler(**kwargs)


class _FakeClient:
    def __init__(self, handler):
        self.responses = _FakeResponsesAPI(handler)


class OpenAIResponsesTests(unittest.TestCase):
    def test_request_shape_strictly_enforces_preview_limitations(self) -> None:
        usage = SimpleNamespace(
            input_tokens=20,
            output_tokens=10,
            input_tokens_details=SimpleNamespace(cached_tokens=4, cache_write_tokens=0),
        )
        final_resp = SimpleNamespace(status="completed", usage=usage)
        events = [
            {"type": "response.output_text.delta", "delta": "绘名："},
            {"type": "response.output_text.delta", "delta": "画完了。"},
            {"type": "response.completed", "response": final_resp},
        ]
        client = _FakeClient(lambda **kw: iter(events))

        res = openai_responses.complete_text(
            client,
            model="gpt-5.6-luna",
            instructions="你是东云绘名。",
            input_items=[{"role": "user", "content": "画得怎么样了"}],
        )
        self.assertEqual(res.text, "绘名：画完了。")
        self.assertEqual(res.usage, usage)

        sent = client.responses.calls[0]
        self.assertIs(sent["store"], False)
        self.assertIs(sent["stream"], True)
        self.assertEqual(sent["instructions"], "你是东云绘名。")
        for forbidden in ("temperature", "max_output_tokens", "top_p", "metadata", "user", "previous_response_id"):
            self.assertNotIn(forbidden, sent)

    def test_system_role_in_input_rejected(self) -> None:
        client = _FakeClient(lambda **kw: iter([]))
        with self.assertRaises(ValueError):
            openai_responses.complete_text(
                client,
                model="gpt-5.6-luna",
                instructions="sys",
                input_items=[{"role": "system", "content": "bad"}],
            )

    def test_incomplete_stream_maps_to_generation_truncated(self) -> None:
        events = [
            {"type": "response.output_text.delta", "delta": "半句"},
            {
                "type": "response.incomplete",
                "response": SimpleNamespace(
                    status="incomplete",
                    incomplete_details=SimpleNamespace(reason="max_output_tokens"),
                ),
            },
        ]
        client = _FakeClient(lambda **kw: iter(events))

        class _FakeRegistry:
            models = SimpleNamespace(
                generation=SimpleNamespace(api_format=API_FORMAT_SIWC, token=Secret("x"))
            )
            def character_system(self, char, ctx, compat=False):
                return "sys"
            def character_name(self, char):
                return "绘名"

        with self.assertRaises(GenerationTruncated):
            call_character(
                client,
                "ena",
                [{"role": "user", "content": "hi"}],
                {},
                "gpt-5.6-luna",
                1024,
                0.85,
                registry=_FakeRegistry(),
            )

    def test_401_refreshes_and_retries_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td) / "settings"
            _save_connected_profile(sdir)

            refreshes = []

            def fake_refresher(d: Path, pid: str, force: bool) -> SiwcProfile:
                refreshes.append((pid, force))
                host_id = ensure_host_id(d)
                return SiwcProfile(
                    profile_id=pid,
                    email="ena@example.com",
                    issuer=SIWC_ISSUER,
                    subject="sub_ena_1",
                    client_id="oaiapp_ena_1",
                    ext_agent_host_id=host_id,
                    id_token=Secret("id_tok"),
                    access_token=Secret("at_refreshed"),
                    refresh_token=Secret("rt_refreshed"),
                    token_type="Bearer",
                    expires_at="2030-01-01T00:00:00+00:00",
                    scopes=SIWC_DEFAULT_SCOPES,
                    model="gpt-5.6-luna",
                    saved_at="2026-12-09T00:00:00+00:00",
                )

            secret = SiwcSecret(sdir, refresher=fake_refresher)
            first_client = _FakeClient(lambda **kw: (_ for _ in ()).throw(_Fake401Error("expired")))
            retried_tokens = []

            def factory(new_tok: str):
                retried_tokens.append(new_tok)
                return _FakeClient(
                    lambda **kw: iter(
                        [
                            {"type": "response.output_text.delta", "delta": "重试成功"},
                            {"type": "response.completed", "response": SimpleNamespace(status="completed", usage=None)},
                        ]
                    )
                )

            res = openai_responses.complete_text(
                first_client,
                model="gpt-5.6-luna",
                instructions="sys",
                input_items=[{"role": "user", "content": "hi"}],
                secret=secret,
                client_factory=factory,
            )
            self.assertEqual(res.text, "重试成功")
            self.assertEqual(refreshes, [(DEFAULT_PROFILE_ID, True)])
            self.assertEqual(retried_tokens, ["at_refreshed"])

    def test_router_call_siwc_omits_temperature(self) -> None:
        events = [
            {"type": "response.output_text.delta", "delta": '{"ooc_score": 1}'},
            {"type": "response.completed", "response": SimpleNamespace(status="completed", usage=None)},
        ]
        client = _FakeClient(lambda **kw: iter(events))
        line = SimpleNamespace(api_format=API_FORMAT_SIWC, base_url="https://api.openai.com/v1", token=Secret("x"))
        out = router_mod._call(client, "gpt-5.6-luna", "ROUTER_SYS", "USER_MSG", settings=line)
        self.assertEqual(out, '{"ooc_score": 1}')
        self.assertNotIn("temperature", client.responses.calls[0])
        self.assertIs(client.responses.calls[0]["store"], False)
        self.assertIs(client.responses.calls[0]["stream"], True)


class SiwcProviderSettingsAndMeterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings_dir = self.root / "settings"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reserved_ids_and_card_format_guards(self) -> None:
        catalog = builtin_catalog()
        with self.assertRaises(ProviderSettingsError):
            new_account(catalog, SIWC_ACCOUNT, {"name": "x", "kind": "other", "currency": "USD", "multiplier": "1"})
        with self.assertRaises(ProviderSettingsError):
            new_account(catalog, "my_siwc", {"name": "x", "kind": "siwc", "currency": "USD", "multiplier": "1"})
        with self.assertRaises(ProviderSettingsError):
            put_card(
                EMPTY_DOCUMENT,
                SIWC_CARD,
                {"name": "x", "account": "env", "api_format": "openai", "base_url": "https://api.openai.com/v1", "model": "m", "token": "sk-1"},
                catalog,
                create=True,
            )
        with self.assertRaises(ProviderSettingsError):
            put_card(
                EMPTY_DOCUMENT,
                "c-test1",
                {"name": "x", "account": "env", "api_format": API_FORMAT_SIWC, "base_url": "https://api.openai.com/v1", "model": "m", "token": "sk-1"},
                catalog,
                create=True,
            )

    def test_active_siwc_requires_following_judge_and_connected_profile_to_publish(self) -> None:
        catalog = builtin_catalog()
        # Non-following judge with generation=siwc must be rejected.
        with self.assertRaises(ProviderSettingsError):
            set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": {"card": "env"}})
        # Judge-only siwc must be rejected.
        with self.assertRaises(ProviderSettingsError):
            set_active(EMPTY_DOCUMENT, {"generation": "env", "judge": {"card": SIWC_CARD}})

        doc = set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": {"follow": "generation"}})
        # Disconnected: normal load succeeds (so server can start), publish fails!
        settings_disconnected = settings_from_document(
            doc, catalog, {}, ooc_threshold=5.0, settings_dir=self.settings_dir
        )
        self.assertEqual(settings_disconnected.generation.api_format, API_FORMAT_SIWC)
        self.assertFalse(settings_disconnected.siwc_card["available"])
        with self.assertRaises(ProviderSettingsError):
            validate_settings(settings_disconnected, catalog)
        with self.assertRaises(ProviderSettingsError):
            validate_for_publish(settings_disconnected, catalog, {})

        # Connected: publish succeeds and public_dict exposes siwc_card without token.
        _save_connected_profile(self.settings_dir)
        settings_ok = settings_from_document(
            doc, catalog, {}, ooc_threshold=5.0, settings_dir=self.settings_dir
        )
        validate_settings(settings_ok, catalog)
        validate_for_publish(settings_ok, catalog, {})
        pub = settings_ok.public_dict()
        self.assertTrue(pub["siwc_card"]["connected"])
        self.assertTrue(pub["siwc_card"]["available"])
        self.assertNotIn("at_tok_valid", str(pub))

    def test_metered_client_records_siwc_usage_and_null_cost(self) -> None:
        usage_obj = SimpleNamespace(
            input_tokens=30,
            output_tokens=12,
            input_tokens_details=SimpleNamespace(cached_tokens=10, cache_write_tokens=2),
        )
        norm = normalize_usage(API_FORMAT_SIWC, usage_obj)
        self.assertEqual((norm.fresh_input, norm.cache_write, norm.cache_read, norm.output), (20, 2, 10, 12))

        ledger = UsageLedger(self.root / "usage")
        meter = UsageMeter(
            ledger,
            world_id="w1",
            protocol=API_FORMAT_SIWC,
            prices={"gpt-5.6-luna": Prices(1.0, 1.0, 0.5, 2.0)},
            line="generation",
            account=SIWC_ACCOUNT,
            host="api.openai.com",
            multiplier="1",
            card=SIWC_CARD,
        )
        raw_client = _FakeClient(
            lambda **kw: iter(
                [
                    {"type": "response.output_text.delta", "delta": "好了"},
                    {"type": "response.completed", "response": SimpleNamespace(status="completed", usage=usage_obj)},
                ]
            )
        )
        metered = MeteredClient(raw_client, meter)
        with meter.operation(PATH_GENERATION, "ena", "gpt-5.6-luna") as op:
            res = openai_responses.complete_text(
                metered,
                model="gpt-5.6-luna",
                instructions="sys",
                input_items=[{"role": "user", "content": "hi"}],
            )
            self.assertEqual(res.text, "好了")
            op.settle(True)

        rows, bad = ledger.read()
        self.assertEqual(bad, 0)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.card, SIWC_CARD)
        self.assertEqual(row.account, SIWC_ACCOUNT)
        self.assertEqual(row.host, "api.openai.com")
        self.assertEqual(row.operation, OPERATION_OK)
        self.assertIsNone(row.cost_yuan)
        self.assertEqual(row.usage.fresh_input, 20)
        self.assertEqual(row.usage.cache_read, 10)
        self.assertEqual(row.usage.output, 12)


if __name__ == "__main__":
    unittest.main()
