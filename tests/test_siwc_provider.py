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

    def test_siwc_judge_may_name_its_own_model_on_the_same_login(self) -> None:
        catalog = builtin_catalog()
        _save_connected_profile(self.settings_dir, model="gpt-6.3-astra")

        def lines(judge):
            doc = set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": judge})
            settings = settings_from_document(
                doc, catalog, {}, ooc_threshold=5.0, settings_dir=self.settings_dir
            )
            validate_settings(settings, catalog)
            return settings.generation, settings.judge

        generation, judge = lines({"card": SIWC_CARD, "model": "gpt-5.6-luna"})
        self.assertEqual((generation.model, judge.model), ("gpt-6.3-astra", "gpt-5.6-luna"))
        self.assertEqual((judge.card, judge.api_format), (SIWC_CARD, API_FORMAT_SIWC))
        self.assertIs(judge.token, generation.token)
        # Pasted whitespace never reaches the provider as part of the model name.
        self.assertEqual(lines({"card": SIWC_CARD, "model": " gpt-5.6-luna "})[1].model, "gpt-5.6-luna")
        # Without an override the judge uses the login's model, as when it follows.
        self.assertEqual(lines({"card": SIWC_CARD})[1].model, "gpt-6.3-astra")

    def test_active_siwc_requires_following_judge_and_connected_profile_to_publish(self) -> None:
        catalog = builtin_catalog()
        # Non-following judge with generation=siwc must be rejected.
        with self.assertRaises(ProviderSettingsError):
            set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": {"card": "env"}})
        # Judge-only siwc must be rejected.
        with self.assertRaises(ProviderSettingsError):
            set_active(EMPTY_DOCUMENT, {"generation": "env", "judge": {"card": SIWC_CARD}})

        # An empty override is malformed, not "use the default".
        with self.assertRaises(ProviderSettingsError):
            set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": {"card": SIWC_CARD, "model": " "}})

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

    def _save_connected_profile(self, *, access_token: str = "at_initial", expires_at: str = "2030-01-01T00:00:00+00:00"):
        self.settings_dir.mkdir(parents=True, exist_ok=True)
        host_id = ensure_host_id(self.settings_dir)
        prof = SiwcProfile(
            profile_id=DEFAULT_PROFILE_ID,
            email="ena@example.com",
            issuer=SIWC_ISSUER,
            subject="sub_ena_1",
            client_id="oaiapp_ena_1",
            ext_agent_host_id=host_id,
            id_token=Secret("id_tok"),
            access_token=Secret(access_token),
            refresh_token=Secret("rt_initial"),
            token_type="Bearer",
            expires_at=expires_at,
            scopes=SIWC_DEFAULT_SCOPES,
            model="gpt-5.6-luna",
            saved_at="2026-12-09T00:00:00+00:00",
        )
        save_profile(self.settings_dir, prof, host_id=host_id)
        return prof

    def test_logout_blocks_open_client_and_handle_persists_refreshed_token(self):
        from pns.runtime.siwc_profile import SiwcAuthError, SiwcSecret, delete_profile

        self._save_connected_profile()
        secret = SiwcSecret(self.settings_dir)
        calls = []

        def factory(tok: str, base_url: str = openai_responses.SIWC_BASE_URL):
            def create(**kw):
                calls.append(tok)
                if tok == "at_initial":
                    raise _Fake401Error("expired")
                return iter(
                    [
                        {"type": "response.output_text.delta", "delta": "ok"},
                        {"type": "response.completed", "response": SimpleNamespace(status="completed")},
                    ]
                )

            return _FakeClient(create)

        # Logout before call -> old client receives ZERO requests.
        handle = openai_responses._SiwcClientHandle("at_initial", factory=factory)
        delete_profile(self.settings_dir)
        with self.assertRaises(SiwcAuthError):
            openai_responses.complete_text(
                handle,
                model="gpt-5.6-luna",
                instructions="sys",
                input_items=[{"role": "user", "content": "hi"}],
                secret=secret,
            )
        self.assertEqual(calls, [])

        # Reconnect with refresher: Turn 1 hits 401 -> refreshes; Turn 2 reuses refreshed token directly.
        self._save_connected_profile()
        refreshes = []

        def fake_refresher(sdir, pid, force):
            refreshes.append(force)
            return self._save_connected_profile(access_token="at_fresh_2")

        secret2 = SiwcSecret(self.settings_dir, refresher=fake_refresher)
        handle2 = openai_responses._SiwcClientHandle("at_initial", factory=factory)
        r1 = openai_responses.complete_text(
            handle2,
            model="gpt-5.6-luna",
            instructions="sys",
            input_items=[{"role": "user", "content": "turn1"}],
            secret=secret2,
        )
        r2 = openai_responses.complete_text(
            handle2,
            model="gpt-5.6-luna",
            instructions="sys",
            input_items=[{"role": "user", "content": "turn2"}],
            secret=secret2,
        )
        self.assertEqual((r1.text, r2.text), ("ok", "ok"))
        self.assertEqual(len(refreshes), 1)
        self.assertEqual(calls, ["at_initial", "at_fresh_2", "at_fresh_2"])

    def test_sse_inner_failed_eof_and_401_retry_produce_clean_ledger(self):
        from pns.runtime.siwc_profile import SiwcSecret
        from pns.runtime.usage_ledger import OPERATION_FAILED, TRANSPORT_ERROR, TRANSPORT_RESPONSE

        # 1) response.completed with inner status="failed" must raise and record error.
        ledger = UsageLedger(self.root / "usage_sse")
        meter = UsageMeter(
            ledger,
            world_id="w_sse",
            protocol=API_FORMAT_SIWC,
            prices={},
            line="generation",
            account=SIWC_ACCOUNT,
            host="api.openai.com",
            card=SIWC_CARD,
        )
        bad_completed = MeteredClient(
            _FakeClient(
                lambda **kw: iter(
                    [
                        {"type": "response.output_text.delta", "delta": "partial"},
                        {"type": "response.completed", "response": SimpleNamespace(status="failed")},
                    ]
                )
            ),
            meter,
        )
        with self.assertRaises(RuntimeError):
            with meter.operation(PATH_GENERATION, "ena", "gpt-5.6-luna"):
                openai_responses.complete_text(
                    bad_completed,
                    model="gpt-5.6-luna",
                    instructions="sys",
                    input_items=[{"role": "user", "content": "hi"}],
                )

        # 2) EOF without terminal event records TRANSPORT_ERROR / OPERATION_FAILED.
        eof_client = MeteredClient(
            _FakeClient(lambda **kw: iter([{"type": "response.output_text.delta", "delta": "cut"}])),
            meter,
        )
        with self.assertRaises(RuntimeError):
            with meter.operation(PATH_GENERATION, "ena", "gpt-5.6-luna"):
                openai_responses.complete_text(
                    eof_client,
                    model="gpt-5.6-luna",
                    instructions="sys",
                    input_items=[{"role": "user", "content": "hi"}],
                )

        # 3) 401 -> refresh -> retry success writes 2 valid rows and 0 bad rows.
        self._save_connected_profile()
        secret = SiwcSecret(
            self.settings_dir,
            refresher=lambda sdir, pid, force: self._save_connected_profile(access_token="at_retry_ok"),
        )
        usage_obj = SimpleNamespace(input_tokens=10, output_tokens=5)
        metered_401 = MeteredClient(
            _FakeClient(lambda **kw: (_ for _ in ()).throw(_Fake401Error("expired"))),
            meter,
        )
        with meter.operation(PATH_GENERATION, "ena", "gpt-5.6-luna") as op:
            res = openai_responses.complete_text(
                metered_401,
                model="gpt-5.6-luna",
                instructions="sys",
                input_items=[{"role": "user", "content": "hi"}],
                secret=secret,
                client_factory=lambda tok: _FakeClient(
                    lambda **kw: iter(
                        [
                            {"type": "response.output_text.delta", "delta": "recovered"},
                            {"type": "response.completed", "response": SimpleNamespace(status="completed", usage=usage_obj)},
                        ]
                    )
                ),
            )
            self.assertEqual(res.text, "recovered")
            op.settle(True)

        rows, bad = ledger.read()
        self.assertEqual(bad, 0)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0].transport, TRANSPORT_ERROR)
        self.assertEqual(rows[1].transport, TRANSPORT_ERROR)
        self.assertEqual(
            {(r.transport, r.operation) for r in rows[2:]},
            {(TRANSPORT_ERROR, OPERATION_FAILED), (TRANSPORT_RESPONSE, OPERATION_OK)},
        )

    def test_builtin_siwc_account_guards_and_anchors(self):
        import json
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from pns.runtime import account_anchors as aa
        from pns.runtime.provider_settings import (
            Line,
            accounts_in_use,
            delete_card,
            load_accounts,
            put_card,
            validate_for_publish,
            validate_line,
        )
        from pns.runtime.siwc_profile import SiwcRefreshError, SiwcSecret

        catalog = load_accounts(self.settings_dir)
        # Ordinary card cannot attach to builtin siwc account.
        with self.assertRaises(ProviderSettingsError):
            put_card(
                EMPTY_DOCUMENT,
                "c-1",
                {
                    "name": "Bad",
                    "account": SIWC_ACCOUNT,
                    "api_format": "openai",
                    "base_url": "https://api.example.com/v1",
                    "model": "m",
                    "token": "sk-12345678",
                },
                catalog,
                create=True,
            )

        # delete_card refuses builtin siwc.
        with self.assertRaises(ProviderSettingsError):
            delete_card(EMPTY_DOCUMENT, SIWC_CARD)

        # accounts_in_use handles active.generation == "siwc" without KeyError.
        self._save_connected_profile()
        doc = set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": {"follow": "generation"}})
        (self.settings_dir / "provider.json").write_text(
            json.dumps(doc.to_file(updated_by="test")), encoding="utf-8"
        )
        settings = settings_from_document(doc, catalog, {}, ooc_threshold=5.0, settings_dir=self.settings_dir)
        self.assertEqual(accounts_in_use(self.settings_dir, settings), (SIWC_ACCOUNT,))

        # SiwcSecret.__eq__ never calls reveal().
        revealed = []
        s1 = SiwcSecret(self.settings_dir, refresher=lambda *a: revealed.append(a))
        s2 = SiwcSecret(self.settings_dir, refresher=lambda *a: revealed.append(a))
        self.assertEqual(s1, s2)
        self.assertEqual(revealed, [])

        # validate_for_publish fails loudly if expired SIWC profile cannot refresh.
        expired = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        self._save_connected_profile(expires_at=expired)
        with patch("pns.runtime.siwc_profile.refresh_profile", side_effect=SiwcRefreshError("refresh denied")):
            with self.assertRaises(ProviderSettingsError):
                validate_for_publish(settings, catalog, {})

        # validate_line strictly pins SIWC base_url even under allow_legacy_url=True.
        bad_url_line = Line(
            name="generation",
            account=SIWC_ACCOUNT,
            api_format=API_FORMAT_SIWC,
            base_url="https://api.openai.com:9443/other",
            model="gpt-5.6-luna",
            token=Secret("tok"),
            card=SIWC_CARD,
        )
        with self.assertRaises(ProviderSettingsError):
            validate_line(bad_url_line, catalog, allow_legacy_url=True)

        # Balance anchor rejected for siwc account.
        now = datetime.now(timezone.utc)
        with self.assertRaises(aa.AccountAnchorError):
            aa.save_account_anchor(self.root / "usage_anc", catalog.get(SIWC_ACCOUNT), 100.0, now, now)

    def test_session_runtime_siwc_meters_and_aborts_on_judge_auth_failure(self):
        import asyncio
        import json
        from unittest.mock import patch
        from pns.runtime.content_registry import build_content_registry
        from pns.runtime.session_runtime import SessionRuntime
        from pns.runtime.siwc_profile import SiwcRefreshError

        self._save_connected_profile()
        doc = set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": {"follow": "generation"}})
        (self.settings_dir / "provider.json").write_text(
            json.dumps(doc.to_file(updated_by="test")), encoding="utf-8"
        )
        with patch("pns.runtime.content_registry.SETTINGS_DIR", self.settings_dir):
            registry = build_content_registry()

        # 1) Normal SIWC /ws/run turn writes generation + judge ledger rows with card=siwc, cost=None.
        usage_obj = SimpleNamespace(input_tokens=40, output_tokens=10)
        judge_json = json.dumps(
            {
                "drift_score": 0,
                "drift_type": "无",
                "reason": "ok",
                "confidence": 0.9,
                "needs_human_review": False,
                "dimensions": {
                    "character_facts": {"score": 0, "reason": "ok"},
                    "psychological_mechanism": {"score": 0, "reason": "ok"},
                    "language_structure": {"score": 0, "reason": "ok"},
                    "media_authenticity": {"score": 0, "reason": "ok"},
                    "task_compliance": {"score": 0, "reason": "ok"},
                    "unsupported_invention": {"score": 0, "reason": "ok"},
                    "timeline_boundary": {"score": 0, "reason": "ok"},
                },
            }
        )
        call_idx = [0]

        def fake_create_client(api_key=None, *, settings=None):
            def create(**kw):
                call_idx[0] += 1
                text = "嗯，我在。" if call_idx[0] == 1 else judge_json
                return iter(
                    [
                        {"type": "response.output_text.delta", "delta": text},
                        {"type": "response.completed", "response": SimpleNamespace(status="completed", usage=usage_obj)},
                    ]
                )

            return _FakeClient(create)

        ledger = UsageLedger(self.root / "usage_session")
        with patch("pns.logic.router.create_client", side_effect=fake_create_client):
            rt = SessionRuntime.create(
                {"characters": ["ena", "mizuki"], "max_turns": 1, "api_delay": 0},
                registry=registry,
                history_dir=self.root / "hist1",
                drift_scores_file=self.root / "drift1.jsonl",
                usage_ledger=ledger,
            )
            msgs = asyncio.run(_collect_async(rt.run()))

        self.assertTrue(any(m.get("type") == "turn" for m in msgs))
        rows, bad = ledger.read()
        self.assertEqual(bad, 0)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r.card == SIWC_CARD and r.account == SIWC_ACCOUNT and r.cost_yuan is None for r in rows))

        # 2) Judge 401 + refresh failure must abort turn and commit 0 turns.
        def fake_create_client_judge_401(api_key=None, *, settings=None):
            is_judge = settings is not None and settings.name == "judge"

            def create(**kw):
                if is_judge:
                    raise _Fake401Error("expired")
                return iter(
                    [
                        {"type": "response.output_text.delta", "delta": "嗯，我在。"},
                        {"type": "response.completed", "response": SimpleNamespace(status="completed", usage=usage_obj)},
                    ]
                )

            return _FakeClient(create)

        with (
            patch("pns.logic.router.create_client", side_effect=fake_create_client_judge_401),
            patch("pns.runtime.siwc_profile.refresh_profile", side_effect=SiwcRefreshError("refresh denied")),
        ):
            rt2 = SessionRuntime.create(
                {"characters": ["ena", "mizuki"], "max_turns": 1, "api_delay": 0},
                registry=registry,
                history_dir=self.root / "hist2",
                drift_scores_file=self.root / "drift2.jsonl",
                usage_ledger=UsageLedger(self.root / "usage_session2"),
            )
            msgs2 = asyncio.run(_collect_async(rt2.run()))

        self.assertTrue(any(m.get("type") == "error" for m in msgs2))
        self.assertFalse(any(m.get("type") == "turn" for m in msgs2))
        self.assertEqual(len(rt2.state.turns), 0)
        self.assertFalse((self.root / "drift2.jsonl").exists())

        # 3) Judge SSE response.failed must also abort turn and commit 0 turns.
        def fake_create_client_judge_failed(api_key=None, *, settings=None):
            is_judge = settings is not None and settings.name == "judge"

            def create(**kw):
                if is_judge:
                    return iter(
                        [
                            {
                                "type": "response.failed",
                                "response": SimpleNamespace(status="failed", usage=usage_obj),
                            }
                        ]
                    )
                return iter(
                    [
                        {"type": "response.output_text.delta", "delta": "嗯，我在。"},
                        {"type": "response.completed", "response": SimpleNamespace(status="completed", usage=usage_obj)},
                    ]
                )

            return _FakeClient(create)

        ledger3 = UsageLedger(self.root / "usage_session3")
        with patch("pns.logic.router.create_client", side_effect=fake_create_client_judge_failed):
            rt3 = SessionRuntime.create(
                {"characters": ["ena", "mizuki"], "max_turns": 1, "api_delay": 0},
                registry=registry,
                history_dir=self.root / "hist3",
                drift_scores_file=self.root / "drift3.jsonl",
                usage_ledger=ledger3,
            )
            msgs3 = asyncio.run(_collect_async(rt3.run()))

        self.assertTrue(any(m.get("type") == "error" for m in msgs3))
        self.assertFalse(any(m.get("type") == "turn" for m in msgs3))
        self.assertEqual(len(rt3.state.turns), 0)
        rows3, bad3 = ledger3.read()
        self.assertEqual(bad3, 0)
        self.assertTrue(any(r.path == "judge" and r.usage is not None and r.usage.fresh_input == 40 for r in rows3))

    def test_handle_update_token_failure_does_not_advance_token_and_retry_order(self):
        attempts = []

        def flaky_factory(tok: str, base_url: str = openai_responses.SIWC_BASE_URL):
            attempts.append(tok)
            if tok == "tok_new" and attempts.count("tok_new") == 1:
                raise RuntimeError("transient build failure")
            return _FakeClient(lambda **kw: iter([]))

        handle = openai_responses._SiwcClientHandle("tok_old", factory=flaky_factory)
        with self.assertRaises(RuntimeError):
            handle.update_token("tok_new")
        # _token must still be tok_old so a subsequent call actually rebuilds instead of skipping.
        self.assertEqual(handle.api_key, "tok_old")
        handle.update_token("tok_new")
        self.assertEqual(handle.api_key, "tok_new")
        self.assertEqual(attempts, ["tok_old", "tok_new", "tok_new"])

    def test_legacy_user_siwc_account_and_card_still_load(self):
        import json
        from pns.runtime.provider_settings import load_accounts, read_document

        self.settings_dir.mkdir(parents=True, exist_ok=True)
        (self.settings_dir / "accounts.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "accounts": {
                        "siwc": {
                            "name": "Legacy Custom",
                            "kind": "other",
                            "balance": "manual",
                            "currency": "CNY",
                            "multiplier": "1",
                            "created_at": "2026-10-01T00:00:00+00:00",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.settings_dir / "provider.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "updated_by": "legacy",
                    "cards": {
                        "c-old": {
                            "name": "Legacy Card",
                            "account": "siwc",
                            "api_format": "openai",
                            "base_url": "https://api.example.com/v1",
                            "model": "m",
                            "token": "sk-legacy-1234",
                            "created_at": "2026-10-01T00:00:00+00:00",
                        }
                    },
                    "active": {"generation": "c-old", "judge": {"follow": "generation"}},
                }
            ),
            encoding="utf-8",
        )
        catalog = load_accounts(self.settings_dir)
        doc = read_document(self.settings_dir, catalog)
        self.assertIn("c-old", doc.cards)

    def _build_active_siwc_registry_then_corrupt(self, payload: str = "{not json"):
        import json
        from unittest.mock import patch
        from pns.runtime.content_registry import build_content_registry

        (self.settings_dir / "siwc_profiles.json").unlink(missing_ok=True)
        self._save_connected_profile()
        doc = set_active(EMPTY_DOCUMENT, {"generation": SIWC_CARD, "judge": {"follow": "generation"}})
        (self.settings_dir / "provider.json").write_text(
            json.dumps(doc.to_file(updated_by="test")), encoding="utf-8"
        )
        with patch("pns.runtime.content_registry.SETTINGS_DIR", self.settings_dir):
            registry = build_content_registry()
        (self.settings_dir / "siwc_profiles.json").write_text(payload, encoding="utf-8")
        return registry

    def test_corrupt_siwc_profile_session_runtime_raises_fixed_error(self):
        import json
        from pns.runtime.session_runtime import SessionRuntime, SessionSetupError

        expected = (
            "ChatGPT 套餐凭据文件损坏或不可读，请在服务器上核对 siwc_profiles.json，"
            "或在模型设置里换回 API Key 线路"
        )
        for label, payload in (("invalid_json", "{not json"), ("lone_surrogate", json.dumps({"model": "\ud800"}))):
            with self.subTest(case=label):
                registry = self._build_active_siwc_registry_then_corrupt(payload)
                with self.assertRaises(SessionSetupError) as ctx:
                    SessionRuntime.create(
                        {"scene": "nightcord_chat", "characters": ["kanade", "ena"]},
                        registry=registry,
                    )
                self.assertEqual(str(ctx.exception), expected)

    def test_corrupt_siwc_profile_ws_run_sends_fixed_error_frame_and_closes(self):
        import asyncio
        import json
        from unittest.mock import patch
        from starlette.websockets import WebSocket
        from pns.interfaces import simulate

        expected = (
            "ChatGPT 套餐凭据文件损坏或不可读，请在服务器上核对 siwc_profiles.json，"
            "或在模型设置里换回 API Key 线路"
        )
        registry = self._build_active_siwc_registry_then_corrupt(json.dumps({"model": "\ud800"}))
        incoming = [
            {"type": "websocket.connect"},
            {
                "type": "websocket.receive",
                "text": json.dumps({"scene": "nightcord_chat", "characters": ["kanade", "ena"]}),
            },
        ]
        sent = []

        async def receive():
            return incoming.pop(0) if incoming else {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            sent.append(message)

        ws = WebSocket(
            {"type": "websocket", "path": "/ws/run", "headers": [], "query_string": b""},
            receive,
            send,
        )
        with patch("pns.runtime.session_runtime.BOUNDARY.active", return_value=registry):
            asyncio.run(simulate.run_simulation(ws))

        error_frames = [
            json.loads(m["text"])
            for m in sent
            if m["type"] == "websocket.send" and "text" in m
        ]
        self.assertEqual(len(error_frames), 1)
        self.assertEqual(error_frames[0]["type"], "error")
        self.assertEqual(error_frames[0]["message"], expected)
        self.assertTrue(any(m["type"] == "websocket.close" for m in sent))

    def test_corrupt_siwc_profile_get_config_keeps_dashboard_accessible_and_reports_problem(self):
        from unittest.mock import patch
        from pns.interfaces import config as config_api
        from pns.runtime.siwc_profile import broken_public_dict

        registry = self._build_active_siwc_registry_then_corrupt("{not json")
        with patch("pns.interfaces.config.BOUNDARY.active", return_value=registry):
            cfg = config_api.get_config()
        self.assertTrue(cfg["has_key"])
        self.assertFalse(cfg["lines_usable"])
        self.assertEqual(cfg["source"], "panel")
        self.assertEqual(cfg["api_format"], API_FORMAT_SIWC)
        self.assertEqual(cfg["siwc_problem"], broken_public_dict()["problem"])

    def test_corrupt_siwc_profile_world_create_raises_fixed_adapters_unavailable(self):
        from pns.interfaces.composition import AdaptersUnavailable, WorldControlPlane

        expected = (
            "ChatGPT 套餐凭据文件损坏或不可读，请在服务器上核对 siwc_profiles.json，"
            "或在模型设置里换回 API Key 线路"
        )
        registry = self._build_active_siwc_registry_then_corrupt("{not json")
        plane = WorldControlPlane(
            root=self.settings_dir.parent / "worlds",
            registry_provider=lambda: registry,
        )
        with self.assertRaises(AdaptersUnavailable) as ctx:
            plane.create(
                world_id="corrupt-probe",
                scene_id="nightcord_chat",
                character_ids=["kanade", "ena"],
            )
        self.assertEqual(str(ctx.exception), expected)

    def test_siwc_worlds_share_one_breaker_and_other_cards_get_none(self):
        from pns.interfaces.composition import WorldControlPlane
        from pns.runtime.codex_quota import account_fingerprint

        registry = self._build_active_siwc_registry_then_corrupt()
        (self.settings_dir / "siwc_profiles.json").unlink()
        profile = self._save_connected_profile()
        plane = WorldControlPlane(
            root=self.settings_dir.parent / "worlds",
            registry_provider=lambda: registry,
            client_factory=lambda *_a, **_k: _FakeClient(lambda **_kw: iter([])),
        )
        first = plane.build_adapters(registry, world_id="a").usage_breaker
        self.assertIsNotNone(first)
        self.assertIs(plane.build_adapters(registry, world_id="b").usage_breaker, first)
        self.assertEqual(plane._siwc_fingerprint(), account_fingerprint(profile.email))
        plain = SimpleNamespace(api_format="openai")
        self.assertIsNone(plane._breaker_for(plain, plain))


async def _collect_async(aiter):
    out = []
    async for item in aiter:
        out.append(item)
    return out


if __name__ == "__main__":
    unittest.main()
