import base64
import hashlib
import json
import pickle
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pns.runtime.provider_settings import ProviderSettingsError, Secret
from pns.runtime.siwc_profile import (
    DEFAULT_PROFILE_ID,
    SIWC_DEFAULT_SCOPES,
    SIWC_DYNAMIC_CLIENT_ID,
    SIWC_HOST_ID_FILE,
    SIWC_ISSUER,
    SIWC_PROFILES_FILE,
    SIWC_REQUIRED_DIRECT_SCOPE,
    SIWC_RESOURCE,
    SiwcAuthError,
    SiwcProfile,
    SiwcRefreshError,
    SiwcSecret,
    delete_profile,
    ensure_host_id,
    load_profile,
    public_projection,
    read_profiles,
    refresh_profile,
    save_profile,
    verify_id_token,
)
from scripts import siwc_connect


# Deterministic 1024-bit RSA test keypair (two fixed 512-bit primes) for offline RS256 tests.
_TEST_P = int(
    "0xd4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3"
    "d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90a1b30b",
    16,
)
_TEST_Q = int(
    "0xe1f2031425364758697a8b9cadbecfd0e1f2031425364758697a8b9cadbecfd0"
    "e1f2031425364758697a8b9cadbecfd0e1f2031425364758697a8b9cadbecfd3",
    16,
)
_TEST_E = 65537
_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _is_probable_prime(n: int) -> bool:
    if n < 2 or n % 2 == 0:
        return False
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for a in (2, 3, 5, 7, 11, 13, 17, 19, 23):
        x = pow(a, d, n)
        if x == 1 or x == n - 1:
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _next_prime(start: int) -> int:
    n = start | 1
    while not _is_probable_prime(n):
        n += 2
    return n


_RSA_P = _next_prime(_TEST_P)
_RSA_Q = _next_prime(_TEST_Q)
_RSA_N = _RSA_P * _RSA_Q
_RSA_D = pow(_TEST_E, -1, (_RSA_P - 1) * (_RSA_Q - 1))


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _int_to_b64u(val: int) -> str:
    length = (val.bit_length() + 7) // 8
    return _b64u(val.to_bytes(length, "big"))


def _make_jwks(kid: str = "test-kid-1") -> dict:
    return {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": kid,
                "n": _int_to_b64u(_RSA_N),
                "e": _int_to_b64u(_TEST_E),
            }
        ]
    }


def _sign_rs256_jwt(claims: dict, *, kid: str = "test-kid-1", alg: str = "RS256") -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    h_b64 = _b64u(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64u(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    k = (_RSA_N.bit_length() + 7) // 8
    digest = hashlib.sha256(signing_input).digest()
    t = _SHA256_DIGEST_INFO_PREFIX + digest
    em = b"\x00\x01" + (b"\xff" * (k - len(t) - 3)) + b"\x00" + t
    sig_int = pow(int.from_bytes(em, "big"), _RSA_D, _RSA_N)
    s_b64 = _b64u(sig_int.to_bytes(k, "big"))
    return f"{h_b64}.{p_b64}.{s_b64}"


def _sample_profile(
    *,
    subject: str = "user_sub_1",
    access_token: str = "at_secret_value_1234567890",
    refresh_token: str = "rt_secret_value_1234567890",
    scopes: tuple = SIWC_DEFAULT_SCOPES,
    expires_at: str = "2030-01-01T00:00:00+00:00",
    client_id: str = "oaiapp_test123",
    host_id: str = "urn:uuid:11111111-1111-4111-8111-111111111111",
) -> SiwcProfile:
    return SiwcProfile(
        profile_id=DEFAULT_PROFILE_ID,
        email="airi@example.com",
        issuer=SIWC_ISSUER,
        subject=subject,
        client_id=client_id,
        ext_agent_host_id=host_id,
        id_token=Secret("id_tok_placeholder"),
        access_token=Secret(access_token),
        refresh_token=Secret(refresh_token),
        token_type="Bearer",
        expires_at=expires_at,
        scopes=scopes,
        model="gpt-4o",
        saved_at="2026-12-09T00:00:00+00:00",
    )


class SiwcProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings_dir = self.root / "settings"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ensure_host_id_stable(self) -> None:
        first = ensure_host_id(self.settings_dir)
        second = ensure_host_id(self.settings_dir)
        self.assertTrue(first.startswith("urn:uuid:"))
        self.assertEqual(first, second)
        self.assertTrue((self.settings_dir / SIWC_HOST_ID_FILE).exists())

    def test_missing_profiles_is_disconnected_not_corrupted(self) -> None:
        self.assertIsNone(read_profiles(self.settings_dir))
        proj = public_projection(self.settings_dir)
        self.assertFalse(proj["connected"])
        self.assertFalse(proj["available"])
        self.assertIsNone(proj["token_hint"])

    def test_save_and_load_profile_roundtrip_and_redaction(self) -> None:
        host_id = ensure_host_id(self.settings_dir)
        prof = _sample_profile(host_id=host_id)
        save_profile(self.settings_dir, prof, host_id=host_id)

        loaded = load_profile(self.settings_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.subject, "user_sub_1")
        self.assertEqual(loaded.email_hint, "a***@example.com")
        self.assertNotIn("at_secret_value_1234567890", repr(loaded))
        self.assertNotIn("rt_secret_value_1234567890", repr(loaded))

        proj = public_projection(self.settings_dir)
        self.assertTrue(proj["connected"])
        self.assertTrue(proj["available"])
        self.assertTrue(proj["scopes_ok"])
        self.assertIsNone(proj["token_hint"])
        self.assertNotIn("at_secret_value_1234567890", json.dumps(proj))

    def test_corrupted_profiles_fail_closed_and_refuse_overwrite(self) -> None:
        self.settings_dir.mkdir(parents=True, exist_ok=True)
        path = self.settings_dir / SIWC_PROFILES_FILE
        path.write_text("{broken json with secret_token_xyz", encoding="utf-8")

        with self.assertRaises(ProviderSettingsError) as ctx:
            read_profiles(self.settings_dir)
        self.assertNotIn("secret_token_xyz", str(ctx.exception))

        with self.assertRaises(ProviderSettingsError):
            save_profile(self.settings_dir, _sample_profile(), host_id="urn:uuid:test")
        # Original corrupted file must remain untouched.
        self.assertIn("broken json", path.read_text(encoding="utf-8"))

    def test_sub_mismatch_refuses_overwrite(self) -> None:
        host_id = ensure_host_id(self.settings_dir)
        save_profile(self.settings_dir, _sample_profile(subject="sub_A", host_id=host_id), host_id=host_id)
        with self.assertRaises(SiwcAuthError):
            save_profile(self.settings_dir, _sample_profile(subject="sub_B", host_id=host_id), host_id=host_id)
        self.assertEqual(load_profile(self.settings_dir).subject, "sub_A")

    def test_delete_profile_keeps_host_id(self) -> None:
        host_id = ensure_host_id(self.settings_dir)
        save_profile(self.settings_dir, _sample_profile(host_id=host_id), host_id=host_id)
        self.assertTrue(delete_profile(self.settings_dir))
        self.assertFalse((self.settings_dir / SIWC_PROFILES_FILE).exists())
        self.assertEqual(ensure_host_id(self.settings_dir), host_id)

    def test_missing_direct_scope_blocks_inference_and_secret(self) -> None:
        host_id = ensure_host_id(self.settings_dir)
        prof = _sample_profile(scopes=("openid", "profile", "email"), host_id=host_id)
        save_profile(self.settings_dir, prof, host_id=host_id)

        proj = public_projection(self.settings_dir)
        self.assertTrue(proj["connected"])
        self.assertFalse(proj["available"])
        self.assertFalse(proj["scopes_ok"])

        sec = SiwcSecret(self.settings_dir)
        self.assertFalse(bool(sec))
        self.assertEqual(sec.reveal(), "")

    def test_siwc_secret_redaction_no_pickle_and_auto_refresh(self) -> None:
        host_id = ensure_host_id(self.settings_dir)
        expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(
                access_token="old_at_token",
                refresh_token="old_rt_token",
                expires_at=expired_iso,
                host_id=host_id,
            ),
            host_id=host_id,
        )

        called = []

        def fake_post(url: str, form: dict):
            called.append((url, dict(form)))
            return 200, {
                "access_token": "new_at_token_rotated",
                "refresh_token": "new_rt_token_rotated",
                "expires_in": 3600,
                "scope": " ".join(SIWC_DEFAULT_SCOPES),
                "token_type": "Bearer",
            }

        def custom_refresher(sdir: Path, pid: str, force: bool) -> SiwcProfile:
            return refresh_profile(sdir, profile_id=pid, force=force, http_post=fake_post)

        sec = SiwcSecret(self.settings_dir, refresher=custom_refresher)
        self.assertEqual(repr(sec), "<redacted>")
        self.assertEqual(str(sec), "<redacted>")
        self.assertIsNone(sec.hint())
        with self.assertRaises(TypeError):
            pickle.dumps(sec)

        self.assertTrue(bool(sec))
        self.assertEqual(sec.reveal(), "new_at_token_rotated")
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][1]["refresh_token"], "old_rt_token")
        self.assertEqual(called[0][1]["resource"], SIWC_RESOURCE)

        reloaded = load_profile(self.settings_dir)
        self.assertEqual(reloaded.access_token.reveal(), "new_at_token_rotated")
        self.assertEqual(reloaded.refresh_token.reveal(), "new_rt_token_rotated")

    def test_refresh_failure_does_not_leak_raw_body(self) -> None:
        host_id = ensure_host_id(self.settings_dir)
        expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(expires_at=expired_iso, host_id=host_id),
            host_id=host_id,
        )

        def fail_post(url: str, form: dict):
            return 401, {"error": "invalid_grant", "detail": "sensitive_internal_token_leak"}

        with self.assertRaises(SiwcRefreshError) as ctx:
            refresh_profile(self.settings_dir, http_post=fail_post)
        self.assertNotIn("sensitive_internal_token_leak", str(ctx.exception))

    def test_verify_id_token_rs256_valid_and_adversarial(self) -> None:
        now = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        jwks = _make_jwks()
        base_claims = {
            "iss": SIWC_ISSUER,
            "aud": "oaiapp_abc",
            "sub": "user_123",
            "email": "ena@example.com",
            "nonce": "nonce_xyz",
            "exp": int((now + timedelta(hours=1)).timestamp()),
        }
        token = _sign_rs256_jwt(base_claims)
        verified = verify_id_token(
            token,
            expected_issuer=SIWC_ISSUER,
            expected_audience="oaiapp_abc",
            expected_nonce="nonce_xyz",
            jwks=jwks,
            now=now,
        )
        self.assertEqual(verified["sub"], "user_123")

        # Tampered payload must fail signature check.
        parts = token.split(".")
        tampered_claims = dict(base_claims, sub="evil_user")
        tampered_payload = _b64u(json.dumps(tampered_claims, separators=(",", ":")).encode("utf-8"))
        with self.assertRaises(SiwcAuthError):
            verify_id_token(
                f"{parts[0]}.{tampered_payload}.{parts[2]}",
                expected_issuer=SIWC_ISSUER,
                expected_audience="oaiapp_abc",
                expected_nonce="nonce_xyz",
                jwks=jwks,
                now=now,
            )

        # Wrong nonce / wrong aud / expired / alg=none must all fail.
        with self.assertRaises(SiwcAuthError):
            verify_id_token(token, expected_issuer=SIWC_ISSUER, expected_audience="oaiapp_abc", expected_nonce="other", jwks=jwks, now=now)
        with self.assertRaises(SiwcAuthError):
            verify_id_token(token, expected_issuer=SIWC_ISSUER, expected_audience="oaiapp_other", expected_nonce="nonce_xyz", jwks=jwks, now=now)
        with self.assertRaises(SiwcAuthError):
            verify_id_token(token, expected_issuer=SIWC_ISSUER, expected_audience="oaiapp_abc", expected_nonce="nonce_xyz", jwks=jwks, now=now + timedelta(hours=2))
        none_token = _sign_rs256_jwt(base_claims, alg="none")
        with self.assertRaises(SiwcAuthError):
            verify_id_token(none_token, expected_issuer=SIWC_ISSUER, expected_audience="oaiapp_abc", expected_nonce="nonce_xyz", jwks=jwks, now=now)


class SiwcConnectTests(unittest.TestCase):
    def _make_attempt(self, *, dynamic: bool = True, client_id: str = SIWC_DYNAMIC_CLIENT_ID):
        verifier, challenge = siwc_connect.generate_pkce_pair()
        attempt = siwc_connect.PendingAuthAttempt(
            client_id=client_id,
            is_dynamic_registration=dynamic,
            redirect_uri=siwc_connect.make_redirect_uri(1455),
            state="state_abc",
            nonce="nonce_def",
            code_verifier=verifier,
            host_id="urn:uuid:22222222-2222-4222-8222-222222222222",
            scopes=SIWC_DEFAULT_SCOPES,
            model="gpt-4o",
        )
        return attempt, challenge

    def test_redirect_uri_strictly_127_0_0_1(self) -> None:
        uri = siwc_connect.make_redirect_uri(1455)
        self.assertEqual(uri, "http://127.0.0.1:1455/auth/callback")
        self.assertNotIn("localhost", uri)

    def test_build_authorize_url_dynamic_registration(self) -> None:
        attempt, challenge = self._make_attempt(dynamic=True)
        url = siwc_connect.build_authorize_url(attempt, code_challenge=challenge)
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(q["client_id"], [SIWC_DYNAMIC_CLIENT_ID])
        self.assertEqual(q["agent_name_hint"], ["Starlight-PNS"])
        self.assertEqual(q["ext_agent_host_id"], [attempt.host_id])
        self.assertEqual(q["resource"], [SIWC_RESOURCE])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertIn(SIWC_REQUIRED_DIRECT_SCOPE, q["scope"][0].split())

    def test_validate_callback_params_rules(self) -> None:
        attempt, _ = self._make_attempt(dynamic=True)

        # Valid dynamic registration callback
        code, cid = siwc_connect.validate_callback_params(
            {"code": ["c123"], "state": ["state_abc"], "client_id": ["oaiapp_issued_1"]},
            attempt,
        )
        self.assertEqual((code, cid), ("c123", "oaiapp_issued_1"))

        # access_denied rejected
        with self.assertRaises(SiwcAuthError):
            siwc_connect.validate_callback_params({"error": ["access_denied"]}, attempt)

        # state mismatch rejected
        with self.assertRaises(SiwcAuthError):
            siwc_connect.validate_callback_params(
                {"code": ["c123"], "state": ["wrong"], "client_id": ["oaiapp_issued_1"]},
                attempt,
            )

        # missing or still-dynamic client_id rejected
        with self.assertRaises(SiwcAuthError):
            siwc_connect.validate_callback_params({"code": ["c123"], "state": ["state_abc"]}, attempt)
        with self.assertRaises(SiwcAuthError):
            siwc_connect.validate_callback_params(
                {"code": ["c123"], "state": ["state_abc"], "client_id": [SIWC_DYNAMIC_CLIENT_ID]},
                attempt,
            )

        # Re-auth with existing client_id rejects mismatched returned client_id
        reauth, _ = self._make_attempt(dynamic=False, client_id="oaiapp_existing")
        with self.assertRaises(SiwcAuthError):
            siwc_connect.validate_callback_params(
                {"code": ["c123"], "state": ["state_abc"], "client_id": ["oaiapp_other"]},
                reauth,
            )

    def test_exchange_code_for_profile_end_to_end(self) -> None:
        attempt, _ = self._make_attempt(dynamic=True)
        now = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
        jwks = _make_jwks()
        id_tok = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "aud": "oaiapp_issued_1",
                "sub": "user_sub_99",
                "email": "mizuki@example.com",
                "nonce": attempt.nonce,
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        )
        seen_forms = []

        def fake_post(url: str, form: dict):
            seen_forms.append((url, dict(form)))
            return 200, {
                "access_token": "at_live_abc",
                "refresh_token": "rt_live_def",
                "id_token": id_tok,
                "expires_in": 3600,
                "scope": " ".join(SIWC_DEFAULT_SCOPES),
                "token_type": "Bearer",
            }

        prof = siwc_connect.exchange_code_for_profile(
            code="auth_code_1",
            issued_client_id="oaiapp_issued_1",
            attempt=attempt,
            http_post=fake_post,
            jwks_fetcher=lambda: jwks,
            now=now,
        )
        self.assertEqual(seen_forms[0][1]["redirect_uri"], attempt.redirect_uri)
        self.assertEqual(seen_forms[0][1]["client_id"], "oaiapp_issued_1")
        self.assertEqual(seen_forms[0][1]["code_verifier"], attempt.code_verifier)
        self.assertEqual(seen_forms[0][1]["resource"], SIWC_RESOURCE)
        self.assertEqual(prof.subject, "user_sub_99")
        self.assertTrue(prof.has_direct_scope)
        self.assertEqual(prof.email_hint, "m***@example.com")

        # invalid_grant fails cleanly without leaking upstream error_description
        with self.assertRaises(SiwcAuthError) as ctx:
            siwc_connect.exchange_code_for_profile(
                code="bad_code",
                issued_client_id="oaiapp_issued_1",
                attempt=attempt,
                http_post=lambda u, f: (
                    400,
                    {"error": "invalid_grant", "error_description": "LEAK_SENTINEL_RAW_DESC"},
                ),
                jwks_fetcher=lambda: jwks,
                now=now,
            )
        self.assertNotIn("LEAK_SENTINEL_RAW_DESC", str(ctx.exception))

        # state mismatch takes precedence over error=access_denied
        with self.assertRaises(SiwcAuthError) as state_ctx:
            siwc_connect.validate_callback_params(
                {"state": ["wrong_state"], "error": ["access_denied"]},
                attempt,
            )
        self.assertIn("state", str(state_ctx.exception))

    def test_refresh_does_not_resurrect_deleted_profile_and_empty_scope_clears_direct(self):
        with tempfile.TemporaryDirectory() as td:
            settings_dir = Path(td) / "settings"
            settings_dir.mkdir()
            host_id = ensure_host_id(settings_dir)
            expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
            save_profile(settings_dir, _sample_profile(host_id=host_id, expires_at=expired), host_id=host_id)

            # 1) Logout during in-flight refresh POST must abort write and not resurrect profile.
            def post_with_logout(url: str, form: dict):
                delete_profile(settings_dir)
                return 200, {
                    "access_token": "at_resurrected",
                    "refresh_token": "rt_resurrected",
                    "expires_in": 3600,
                    "scope": " ".join(SIWC_DEFAULT_SCOPES),
                }

            with self.assertRaises(SiwcRefreshError):
                refresh_profile(settings_dir, http_post=post_with_logout)
            self.assertIsNone(load_profile(settings_dir))

            # 2) Explicit scope="" clears direct scope rather than inheriting old scopes.
            save_profile(settings_dir, _sample_profile(host_id=host_id, expires_at=expired), host_id=host_id)
            updated = refresh_profile(
                settings_dir,
                http_post=lambda u, f: (
                    200,
                    {
                        "access_token": "at_empty_scope",
                        "refresh_token": "rt_empty_scope",
                        "expires_in": 3600,
                        "scope": "",
                    },
                ),
            )
            self.assertFalse(updated.has_direct_scope)
            self.assertEqual(updated.scopes, ())

    def test_host_id_and_id_token_strict_validation(self):
        with tempfile.TemporaryDirectory() as td:
            settings_dir = Path(td) / "settings"
            settings_dir.mkdir()
            (settings_dir / "siwc_host.id").write_text("not-a-uuid\nline2\n", encoding="utf-8")
            with self.assertRaises(ProviderSettingsError):
                ensure_host_id(settings_dir)
            (settings_dir / "siwc_host.id").write_text("", encoding="utf-8")
            with self.assertRaises(ProviderSettingsError):
                ensure_host_id(settings_dir)

        jwks = _make_jwks()
        now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
        # Multi-audience with mismatched azp must be rejected.
        tok_bad_azp = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "sub": "user_1",
                "aud": ["oaiapp_1", "other_client"],
                "azp": "other_client",
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        )
        with self.assertRaises(SiwcAuthError):
            verify_id_token(
                tok_bad_azp,
                expected_issuer=SIWC_ISSUER,
                expected_audience="oaiapp_1",
                jwks=jwks,
                now=now,
            )
        # Non-finite exp (NaN) must be rejected.
        tok_nan_exp = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "sub": "user_1",
                "aud": "oaiapp_1",
                "exp": float("nan"),
            }
        )
        with self.assertRaises(SiwcAuthError):
            verify_id_token(
                tok_nan_exp,
                expected_issuer=SIWC_ISSUER,
                expected_audience="oaiapp_1",
                jwks=jwks,
                now=now,
            )


_REPO_ROOT = Path(__file__).resolve().parents[1]

# Runs in a separate interpreter: refreshes the profile with a fake token endpoint that
# logs which refresh token it was handed, holds the "request" open for a moment so two
# processes overlap, and rotates the refresh token like the real endpoint does.
_REFRESH_CHILD = """
import sys, time
from pathlib import Path
from pns.runtime.siwc_profile import refresh_profile
settings_dir, log, name, force = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4] == "1"
def post(url, form):
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(form["refresh_token"] + "\\n")
    time.sleep(0.8)
    return 200, {"access_token": "at_" + name, "refresh_token": "rt_by_" + name, "expires_in": 3600}
refresh_profile(settings_dir, force=force, http_post=post)
"""


class SiwcReviewFixTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings_dir = Path(self._tmp.name) / "settings"
        self.settings_dir.mkdir()
        self.host_id = ensure_host_id(self.settings_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_provider(self, generation: str) -> None:
        doc = {"version": 2, "cards": {}, "active": {"generation": generation, "judge": {"follow": "generation"}}}
        (self.settings_dir / "provider.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_corrupt_profile_file_only_vetoes_the_siwc_line(self) -> None:
        from pns.runtime import provider_settings as ps

        (self.settings_dir / SIWC_PROFILES_FILE).write_text('{"version": 999}', encoding="utf-8")
        env = {"MIMO_API_KEY": "sk-test-key-0123456789", "PNS_API_KEY_NAME": "MIMO_API_KEY"}

        # No provider.json (lines derived from .env) and an explicit env card: both still load,
        # and the built-in card reports itself unavailable instead of taking the settings down.
        for generation in (None, "env"):
            if generation is not None:
                self._write_provider(generation)
            settings, _ = ps.load_model_settings(self.settings_dir, env, ooc_threshold=5.0)
            card = settings.public_dict()["siwc_card"]
            self.assertFalse(card["available"])
            self.assertFalse(card["connected"])
            self.assertIn("siwc_profiles.json", card["problem"])

        # When SIWC is active, cold load degrades cleanly so the server can start and the
        # operator can switch back to env/cards, while validation, publish, token access,
        # and writers still fail closed on the broken file.
        self._write_provider("siwc")
        siwc_settings, catalog = ps.load_model_settings(self.settings_dir, env, ooc_threshold=5.0)
        self.assertEqual(siwc_settings.generation.card, ps.SIWC_CARD)
        self.assertFalse(siwc_settings.public_dict()["siwc_card"]["available"])
        self.assertIn("siwc_profiles.json", siwc_settings.public_dict()["siwc_card"]["problem"])
        with self.assertRaises(ProviderSettingsError):
            bool(siwc_settings.generation.token)
        with self.assertRaises(ProviderSettingsError):
            siwc_settings.generation.token.reveal()
        with self.assertRaises(ProviderSettingsError):
            ps.validate_settings(siwc_settings, catalog)
        with self.assertRaises(ProviderSettingsError):
            ps.validate_for_publish(siwc_settings, catalog, env)

        # Writers keep refusing to treat the broken file as empty.
        with self.assertRaises(ProviderSettingsError):
            save_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)

    def _run_two_refreshers(self, *, force: bool) -> list:
        import os
        import subprocess
        import sys

        expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(host_id=self.host_id, expires_at=expired, refresh_token="rt_original"),
            host_id=self.host_id,
        )
        log = Path(self._tmp.name) / "posts.log"
        env = dict(os.environ, PYTHONPATH=str(_REPO_ROOT))
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", _REFRESH_CHILD, str(self.settings_dir), str(log), name, "1" if force else "0"],
                cwd=str(_REPO_ROOT),
                env=env,
            )
            for name in ("server", "cli")
        ]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=60), 0)
        return log.read_text(encoding="utf-8").split()

    def test_concurrent_refresh_across_processes_redeems_each_token_once(self) -> None:
        # Forced (e.g. `siwc_connect.py refresh` next to a 401 retry): both POST, but the
        # second one must use the token the first rotated in, never the same one twice.
        posted = self._run_two_refreshers(force=True)
        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0], "rt_original")
        self.assertIn(posted[1], ("rt_by_server", "rt_by_cli"))

    def test_concurrent_expiry_refresh_across_processes_posts_once(self) -> None:
        # Not forced (two processes notice the same expiry): the one that waited finds a
        # fresh token on disk and does not POST at all.
        self.assertEqual(self._run_two_refreshers(force=False), ["rt_original"])

    def test_stuck_lock_holder_times_out_instead_of_blocking_forever(self) -> None:
        import fcntl
        import time
        from unittest.mock import patch

        from pns.runtime import siwc_profile as sp

        save_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
        # Another holder (a separate open file description, as another process would have).
        with open(self.settings_dir / ".siwc_profiles.lock", "a+b") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            with patch.object(sp, "FILE_MUTEX_TIMEOUT_SECONDS", 0.3):
                started = time.monotonic()
                with self.assertRaises(sp.SiwcRefreshError):
                    sp.save_login_profile(
                        self.settings_dir,
                        _sample_profile(host_id=self.host_id),
                        host_id=self.host_id,
                    )
                self.assertLess(time.monotonic() - started, 5.0)
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        # Once the holder is gone the same call goes through.
        sp.save_login_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)

    def test_tokens_join_the_log_redactor(self) -> None:
        from pns.runtime.secret_values import secret_values_snapshot

        expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                expires_at=expired,
                access_token="at_redact_probe_on_disk_0001",
                refresh_token="rt_redact_probe_on_disk_0001",
            ),
            host_id=self.host_id,
        )
        load_profile(self.settings_dir)
        snapshot = secret_values_snapshot()
        self.assertIn("at_redact_probe_on_disk_0001", snapshot)
        self.assertIn("rt_redact_probe_on_disk_0001", snapshot)
        self.assertIn("id_tok_placeholder", snapshot)

        refresh_profile(
            self.settings_dir,
            http_post=lambda url, form: (
                200,
                {
                    "access_token": "at_redact_probe_rotated_0002",
                    "refresh_token": "rt_redact_probe_rotated_0002",
                    "expires_in": 3600,
                },
            ),
        )
        snapshot = secret_values_snapshot()
        self.assertIn("at_redact_probe_rotated_0002", snapshot)
        self.assertIn("rt_redact_probe_rotated_0002", snapshot)


class _FakeMsvcrt:
    """Byte-range locks shared across fds, like Windows LockFileEx on one file."""

    LK_UNLCK = 0
    LK_NBLCK = 2

    def __init__(self) -> None:
        self.owner = None
        self.calls = []

    def locking(self, fd, mode, nbytes):
        self.calls.append((fd, mode, nbytes))
        if mode == self.LK_NBLCK:
            if self.owner is not None and self.owner != fd:
                raise OSError(36, "Resource deadlock avoided")
            self.owner = fd
        elif mode == self.LK_UNLCK:
            if self.owner != fd:
                raise OSError(13, "Permission denied")
            self.owner = None


class SiwcReviewRound2Tests(unittest.TestCase):
    """Second Astra review of #114: F4, F6–F10."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings_dir = Path(self._tmp.name) / "settings"
        self.settings_dir.mkdir()
        self.host_id = ensure_host_id(self.settings_dir)
        self.env = {"MIMO_API_KEY": "sk-test-key-0123456789", "PNS_API_KEY_NAME": "MIMO_API_KEY"}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_provider(self, generation: str) -> None:
        doc = {"version": 2, "cards": {}, "active": {"generation": generation, "judge": {"follow": "generation"}}}
        (self.settings_dir / "provider.json").write_text(json.dumps(doc), encoding="utf-8")

    def _write_raw_profile(self, **overrides) -> None:
        raw = _sample_profile(host_id=self.host_id).to_file_dict()
        raw.update(overrides)
        doc = {"version": 1, "host_id": self.host_id, "profiles": {DEFAULT_PROFILE_ID: raw}}
        (self.settings_dir / SIWC_PROFILES_FILE).write_text(json.dumps(doc), encoding="utf-8")

    # F4
    def test_following_judge_uses_the_generation_siwc_line_not_a_second_read(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch

        from pns.runtime import provider_settings as ps
        from pns.runtime import siwc_profile as sp

        base = _sample_profile(host_id=self.host_id)
        save_profile(self.settings_dir, base, host_id=self.host_id)
        self._write_provider("siwc")
        reads = []
        real = sp.load_profile

        def racing_load(settings_dir, profile_id=DEFAULT_PROFILE_ID):
            # A login with --model B lands right after the first read.
            reads.append(1)
            profile = real(settings_dir, profile_id=profile_id)
            return replace(profile, model="model-A" if len(reads) == 1 else "model-B")

        with patch.object(sp, "load_profile", racing_load):
            settings, _ = ps.load_model_settings(self.settings_dir, self.env, ooc_threshold=5.0)
        self.assertEqual(settings.generation.model, "model-A")
        self.assertEqual(settings.judge.model, settings.generation.model)
        self.assertEqual(settings.judge.name, ps.LINE_JUDGE)
        self.assertEqual(settings.judge.card, "siwc")

    # F6
    def test_lock_file_owned_by_someone_else_and_read_only_still_locks(self) -> None:
        import os

        from pns.runtime import siwc_profile as sp

        lock = self.settings_dir / sp.LOCK_FILE_NAME
        lock.write_bytes(b"")
        os.chmod(lock, 0o444)
        if os.access(lock, os.W_OK):
            self.skipTest("running as a user that ignores file modes (root)")
        sp.save_login_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
        refreshed = refresh_profile(
            self.settings_dir,
            force=True,
            http_post=lambda url, form: (200, {"access_token": "at_after_ro_lock_0001", "expires_in": 3600}),
        )
        self.assertEqual(refreshed.access_token.reveal(), "at_after_ro_lock_0001")

    # F7
    def test_access_token_without_refresh_is_usable_until_it_actually_expires(self) -> None:
        soon = (datetime.now(timezone.utc) + timedelta(seconds=40)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(host_id=self.host_id, refresh_token="", expires_at=soon),
            host_id=self.host_id,
        )
        self.assertTrue(public_projection(self.settings_dir)["available"])
        secret = SiwcSecret(self.settings_dir)
        self.assertTrue(secret)
        self.assertEqual(secret.reveal(), "at_secret_value_1234567890")
        # refresh_profile itself agrees: nothing to redeem, nothing posted.
        posted = []
        refresh_profile(self.settings_dir, http_post=lambda url, form: posted.append(form) or (500, {}))
        self.assertEqual(posted, [])

        gone = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(host_id=self.host_id, refresh_token="", expires_at=gone),
            host_id=self.host_id,
        )
        self.assertFalse(public_projection(self.settings_dir)["available"])
        self.assertFalse(SiwcSecret(self.settings_dir))
        with self.assertRaises(SiwcRefreshError):
            SiwcSecret(self.settings_dir).reveal()

    def test_refresh_token_still_refreshes_inside_the_skew_window(self) -> None:
        soon = (datetime.now(timezone.utc) + timedelta(seconds=40)).isoformat()
        save_profile(self.settings_dir, _sample_profile(host_id=self.host_id, expires_at=soon), host_id=self.host_id)
        posted = []

        def post(url, form):
            posted.append(form["refresh_token"])
            return 200, {"access_token": "at_skew_refreshed_0001", "expires_in": 3600}

        self.assertEqual(SiwcSecret(self.settings_dir, refresher=lambda d, p, f: refresh_profile(d, profile_id=p, force=f, http_post=post)).reveal(), "at_skew_refreshed_0001")
        self.assertEqual(posted, ["rt_secret_value_1234567890"])

    # F8
    def test_out_of_range_times_and_huge_numbers_count_as_a_broken_file(self) -> None:
        from pns.runtime import provider_settings as ps

        cases = (
            {"expires_at": "0001-01-01T00:00:00+01:00"},
            {"saved_at": "0001-01-01T00:00:00+01:00"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self._write_raw_profile(**overrides)
                with self.assertRaises(ProviderSettingsError):
                    read_profiles(self.settings_dir)
                settings, _ = ps.load_model_settings(self.settings_dir, self.env, ooc_threshold=5.0)
                self.assertFalse(settings.public_dict()["siwc_card"]["available"])

        (self.settings_dir / SIWC_PROFILES_FILE).write_text('{"version": ' + "9" * 5000 + "}", encoding="utf-8")
        with self.assertRaises(ProviderSettingsError):
            read_profiles(self.settings_dir)
        settings, _ = ps.load_model_settings(self.settings_dir, self.env, ooc_threshold=5.0)
        self.assertFalse(settings.public_dict()["siwc_card"]["available"])

    # F9
    def test_windows_backend_is_picked_without_fcntl(self) -> None:
        import sys
        from unittest.mock import patch

        from pns.runtime import siwc_profile as sp

        fake = _FakeMsvcrt()
        with patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
            backend = sp._lock_backend()
        self.assertIsInstance(backend, sp._WindowsLock)
        with patch.dict(sys.modules, {"fcntl": None, "msvcrt": None}):
            self.assertIsNone(sp._lock_backend())

    def test_windows_lock_excludes_another_holder_and_times_out(self) -> None:
        import os
        import time
        from unittest.mock import patch

        from pns.runtime import siwc_profile as sp

        fake = _FakeMsvcrt()
        backend = sp._WindowsLock(fake)
        holder = os.open(self.settings_dir / sp.LOCK_FILE_NAME, os.O_RDONLY | os.O_CREAT, 0o644)
        try:
            self.assertTrue(backend.try_acquire(holder))
            with patch.object(sp, "_lock_backend", lambda: backend), patch.object(sp, "FILE_MUTEX_TIMEOUT_SECONDS", 0.3):
                started = time.monotonic()
                with self.assertRaises(SiwcRefreshError):
                    sp.save_login_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
                self.assertLess(time.monotonic() - started, 5.0)
                backend.release(holder)
                sp.save_login_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
                # Re-entrant inside one thread: refresh under logout-style nesting takes it once.
                with sp._file_mutex(self.settings_dir):
                    with sp._file_mutex(self.settings_dir):
                        pass
        finally:
            os.close(holder)
        self.assertIsNone(fake.owner)
        self.assertTrue(all(n == 1 for _, _, n in fake.calls))

    def test_platform_without_any_lock_fails_closed(self) -> None:
        from unittest.mock import patch

        from pns.runtime import siwc_profile as sp

        with patch.object(sp, "_lock_backend", lambda: None):
            with self.assertRaises(SiwcRefreshError):
                sp.save_login_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
        self.assertIsNone(load_profile(self.settings_dir))

    # F10
    def test_relogin_never_puts_the_id_token_in_the_browser_url(self) -> None:
        from unittest.mock import patch

        save_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
        opened = []
        with patch.object(siwc_connect.webbrowser, "open", lambda url: opened.append(url)), \
                patch("builtins.print"):
            rc = siwc_connect._run_login(self.settings_dir, port=0, model="gpt-4o", no_browser=False, timeout=0.05)
        self.assertEqual(rc, 2)
        self.assertEqual(len(opened), 1)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(opened[0]).query)
        self.assertNotIn("id_token_hint", query)
        self.assertNotIn("id_tok_placeholder", opened[0])
        self.assertEqual(query["client_id"], ["oaiapp_test123"])


class SiwcReviewRound3Tests(unittest.TestCase):
    """Astra re-review of badf84f: R1, R7–R10."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings_dir = Path(self._tmp.name) / "settings"
        self.settings_dir.mkdir()
        self.host_id = ensure_host_id(self.settings_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # R1
    def test_lone_surrogates_count_as_a_broken_file(self) -> None:
        raw = _sample_profile(host_id=self.host_id).to_file_dict()
        for field, value in (("model", "\ud800"), ("email", "\udfff@example.com")):
            with self.subTest(field=field):
                doc = {"version": 1, "host_id": self.host_id, "profiles": {"default": dict(raw, **{field: value})}}
                (self.settings_dir / SIWC_PROFILES_FILE).write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(ProviderSettingsError):
                    read_profiles(self.settings_dir)
        doc = {"version": 1, "host_id": self.host_id, "profiles": {"\ud800": raw}}
        (self.settings_dir / SIWC_PROFILES_FILE).write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaises(ProviderSettingsError):
            read_profiles(self.settings_dir)

    # R7
    def test_in_process_wait_shares_the_same_budget(self) -> None:
        import threading
        import time
        from unittest.mock import patch

        from pns.runtime import siwc_profile as sp

        expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        save_profile(self.settings_dir, _sample_profile(host_id=self.host_id, expires_at=expired), host_id=self.host_id)
        entered, finish = threading.Event(), threading.Event()

        def slow(url, form):
            entered.set()
            finish.wait(5)
            return 400, {}

        outcome = {}

        def second():
            started = time.monotonic()
            try:
                refresh_profile(self.settings_dir, force=True, http_post=lambda u, f: (400, {}))
            except SiwcRefreshError as e:
                outcome["error"] = str(e)
            outcome["elapsed"] = time.monotonic() - started

        with patch.object(sp, "FILE_MUTEX_TIMEOUT_SECONDS", 0.2):
            first = threading.Thread(target=lambda: self.assertRaises(SiwcRefreshError, refresh_profile, self.settings_dir, http_post=slow))
            first.start()
            self.assertTrue(entered.wait(5))
            other = threading.Thread(target=second)
            other.start()
            other.join(3)
            self.assertFalse(other.is_alive())
            finish.set()
            first.join(5)
        self.assertIn("超时", outcome["error"])
        self.assertLess(outcome["elapsed"], 2.0)

    # R8
    def test_missing_settings_directory_never_runs_a_change_unlocked(self) -> None:
        from pns.runtime import siwc_profile as sp

        missing = Path(self._tmp.name) / "nowhere"
        with self.assertRaises(SiwcRefreshError):
            refresh_profile(missing, force=True, http_post=lambda u, f: self.fail("must not post"))
        self.assertFalse(delete_profile(missing))
        with self.assertRaises(SiwcRefreshError):
            with sp._file_mutex(missing):
                self.fail("entered the critical section without a lock")
        self.assertFalse(missing.exists())

        # Login creates the directory first and then saves under the lock.
        sp.save_login_profile(missing, _sample_profile(host_id=self.host_id), host_id=self.host_id)
        self.assertTrue((missing / sp.LOCK_FILE_NAME).exists())
        self.assertIsNotNone(load_profile(missing))

    # R9
    def test_permanent_lock_errors_fail_fast(self) -> None:
        import time
        from unittest.mock import patch

        from pns.runtime import siwc_profile as sp

        class _BrokenMsvcrt(_FakeMsvcrt):
            def locking(self, fd, mode, nbytes):
                raise OSError(22, "Invalid argument")

        class _BrokenFcntl:
            LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8

            def flock(self, fd, op):
                import errno

                raise OSError(errno.ENOLCK, "No locks available")

        for backend in (sp._WindowsLock(_BrokenMsvcrt()), sp._PosixLock(_BrokenFcntl())):
            with self.subTest(backend=type(backend).__name__):
                started = time.monotonic()
                with patch.object(sp, "_lock_backend", lambda: backend):
                    with self.assertRaises(SiwcRefreshError) as ctx:
                        sp.save_login_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
                self.assertNotIn("超时", str(ctx.exception))
                self.assertLess(time.monotonic() - started, 1.0)

    # R10
    def test_blank_model_is_refused_before_login_and_on_save(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch

        opened = []
        with patch.object(siwc_connect.webbrowser, "open", lambda url: opened.append(url)), \
                patch("builtins.print"):
            rc = siwc_connect._run_login(self.settings_dir, port=0, model="   ", no_browser=False, timeout=0.05)
        self.assertEqual(rc, 2)
        self.assertEqual(opened, [])

        save_profile(self.settings_dir, _sample_profile(host_id=self.host_id), host_id=self.host_id)
        with self.assertRaises(ProviderSettingsError):
            save_profile(
                self.settings_dir,
                replace(_sample_profile(host_id=self.host_id), model="   "),
                host_id=self.host_id,
            )
        self.assertEqual(load_profile(self.settings_dir).model, "gpt-4o")

    def test_default_http_post_form_translates_timeout_oserror_and_http_exception(self) -> None:
        import http.client
        from unittest.mock import patch

        from pns.runtime import provider_settings as ps
        from pns.runtime.siwc_profile import (
            SIWC_TOKEN_URL,
            default_fetch_jwks,
            default_http_post_form,
        )

        for exc in (
            TimeoutError("timed out"),
            OSError("network unreachable"),
            http.client.IncompleteRead(b"partial"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with patch("urllib.request.urlopen", side_effect=exc):
                    with self.assertRaises(SiwcRefreshError):
                        default_http_post_form(SIWC_TOKEN_URL, {"grant_type": "refresh_token"})

        # validate_for_publish must translate TimeoutError into ProviderSettingsError, not leak 500.
        expired = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        save_profile(self.settings_dir, _sample_profile(host_id=self.host_id, expires_at=expired), host_id=self.host_id)
        catalog = ps.load_accounts(self.settings_dir)
        doc = ps.set_active(ps.EMPTY_DOCUMENT, {"generation": ps.SIWC_CARD, "judge": {"follow": "generation"}})
        settings = ps.settings_from_document(doc, catalog, {}, ooc_threshold=5.0, settings_dir=self.settings_dir)
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(ProviderSettingsError):
                ps.validate_for_publish(settings, catalog, {})

        with patch("urllib.request.urlopen", side_effect=http.client.IncompleteRead(b"partial")):
            with self.assertRaises(SiwcAuthError):
                default_fetch_jwks()

    def test_refresh_and_exchange_reject_bool_and_non_finite_expires_in(self) -> None:
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        expected_exp = (now + timedelta(seconds=3600)).isoformat()
        expired = (now - timedelta(minutes=10)).isoformat()
        jwks = _make_jwks()

        verifier, _ = siwc_connect.generate_pkce_pair()
        attempt = siwc_connect.PendingAuthAttempt(
            client_id=SIWC_DYNAMIC_CLIENT_ID,
            is_dynamic_registration=True,
            redirect_uri=siwc_connect.make_redirect_uri(1455),
            state="state_exp",
            nonce="nonce_exp",
            code_verifier=verifier,
            host_id=self.host_id,
            scopes=SIWC_DEFAULT_SCOPES,
            model="gpt-5.4",
        )
        id_tok = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "aud": "oaiapp_issued_exp",
                "sub": "user_sub_exp",
                "email": "ena@example.com",
                "nonce": attempt.nonce,
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        )

        from pns.runtime.siwc_profile import MAX_EXPIRES_IN_SECONDS

        cases = (
            (True, expected_exp),
            (False, expected_exp),
            ("3600", expected_exp),
            (None, expected_exp),
            (float("inf"), expected_exp),
            (float("-inf"), expected_exp),
            (float("nan"), expected_exp),
            (10**400, expected_exp),
            (1e20, (now + timedelta(seconds=MAX_EXPIRES_IN_SECONDS)).isoformat()),
        )
        for bad_expires_in, want_exp in cases:
            with self.subTest(expires_in=bad_expires_in):
                save_profile(
                    self.settings_dir,
                    _sample_profile(host_id=self.host_id, expires_at=expired),
                    host_id=self.host_id,
                )
                refreshed = refresh_profile(
                    self.settings_dir,
                    http_post=lambda url, form, val=bad_expires_in: (
                        200,
                        {"access_token": "at_ok_exp", "expires_in": val},
                    ),
                    now=now,
                )
                self.assertEqual(refreshed.expires_at, want_exp)

                exchanged = siwc_connect.exchange_code_for_profile(
                    code="code_exp",
                    issued_client_id="oaiapp_issued_exp",
                    attempt=attempt,
                    http_post=lambda url, form, val=bad_expires_in: (
                        200,
                        {
                            "access_token": "at_login_exp",
                            "refresh_token": "rt_login_exp",
                            "id_token": id_tok,
                            "expires_in": val,
                            "scope": " ".join(SIWC_DEFAULT_SCOPES),
                            "token_type": "Bearer",
                        },
                    ),
                    jwks_fetcher=lambda: jwks,
                    now=now,
                )
                self.assertEqual(exchanged.expires_at, want_exp)

        # Abnormally short or non-positive finite numeric expires_in MUST be rejected rather
        # than extended past the token's real lifetime.
        for short_val in (-10, 0, 1, 30, 60):
            with self.subTest(short_expires_in=short_val):
                save_profile(
                    self.settings_dir,
                    _sample_profile(
                        host_id=self.host_id,
                        access_token="at_before_short_ttl",
                        expires_at=expired,
                    ),
                    host_id=self.host_id,
                )
                with self.assertRaises(SiwcRefreshError) as refresh_ctx:
                    refresh_profile(
                        self.settings_dir,
                        http_post=lambda url, form, val=short_val: (
                            200,
                            {"access_token": "at_short_exp", "expires_in": val},
                        ),
                        now=now,
                    )
                self.assertEqual(str(refresh_ctx.exception), "令牌响应的 expires_in 过短，已拒绝")
                # Rejected short TTL must not overwrite the stored profile.
                self.assertEqual(load_profile(self.settings_dir).access_token.reveal(), "at_before_short_ttl")

                with self.assertRaises(SiwcAuthError) as exchange_ctx:
                    siwc_connect.exchange_code_for_profile(
                        code="code_exp",
                        issued_client_id="oaiapp_issued_exp",
                        attempt=attempt,
                        http_post=lambda url, form, val=short_val: (
                            200,
                            {
                                "access_token": "at_short_login",
                                "refresh_token": "",
                                "id_token": id_tok,
                                "expires_in": val,
                                "scope": " ".join(SIWC_DEFAULT_SCOPES),
                                "token_type": "Bearer",
                            },
                        ),
                        jwks_fetcher=lambda: jwks,
                        now=now,
                    )
                self.assertEqual(str(exchange_ctx.exception), "令牌响应的 expires_in 过短，已拒绝")

    def test_refresh_preserves_rotated_refresh_token_when_jwks_fails_without_enabling_unverified_tokens(self) -> None:
        """Kanade P2-3: if refresh rotates refresh_token and JWKS fetch fails, persist the rotated
        refresh_token while keeping the profile expired/unverified so the next attempt recovers."""
        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        expired = (now - timedelta(minutes=10)).isoformat()
        jwks = _make_jwks()
        id_tok_ok = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "aud": "oaiapp_test123",
                "sub": "user_sub_1",
                "email": "airi@example.com",
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        )

        # Case 1: expired profile -> token rotation succeeds -> JWKS fetch fails transiently.
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_old",
                refresh_token="rt_old",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )
        redeemed = []

        def post_step1(url, form):
            redeemed.append(form["refresh_token"])
            return (
                200,
                {
                    "access_token": "at_unverified_1",
                    "refresh_token": "rt_rotated_1",
                    "id_token": id_tok_ok,
                    "expires_in": 3600,
                },
            )

        with self.assertRaises(SiwcAuthError):
            refresh_profile(
                self.settings_dir,
                http_post=post_step1,
                jwks_fetcher=lambda: (_ for _ in ()).throw(SiwcAuthError("无法获取 OpenAI JWKS 公钥")),
                now=now,
            )
        self.assertEqual(redeemed, ["rt_old"])

        mid = load_profile(self.settings_dir)
        self.assertIsNotNone(mid)
        self.assertEqual(mid.refresh_token.reveal(), "rt_rotated_1")
        self.assertEqual(mid.access_token.reveal(), "at_old")
        self.assertEqual(mid.id_token.reveal(), "id_tok_placeholder")
        self.assertTrue(mid.is_expired(now=now))
        self.assertTrue(mid.needs_refresh(now=now))

        # Second attempt (after cooldown elapses & JWKS recovered) redeems rt_rotated_1 and recovers fully.
        from pns.runtime.siwc_profile import REFRESH_BACKOFF_BASE_SECONDS

        def post_step2(url, form):
            redeemed.append(form["refresh_token"])
            return (
                200,
                {
                    "access_token": "at_verified_2",
                    "refresh_token": "rt_rotated_2",
                    "id_token": id_tok_ok,
                    "expires_in": 3600,
                },
            )

        recovered = refresh_profile(
            self.settings_dir,
            http_post=post_step2,
            jwks_fetcher=lambda: jwks,
            now=now + timedelta(seconds=REFRESH_BACKOFF_BASE_SECONDS),
        )
        self.assertEqual(redeemed, ["rt_old", "rt_rotated_1"])
        self.assertEqual(recovered.access_token.reveal(), "at_verified_2")
        self.assertEqual(recovered.refresh_token.reveal(), "rt_rotated_2")
        self.assertEqual(recovered.id_token.reveal(), id_tok_ok)
        self.assertFalse(recovered.is_expired(now=now + timedelta(seconds=REFRESH_BACKOFF_BASE_SECONDS)))

        # Case 2: force=True on an unexpired profile -> JWKS fails -> rotated RT saved AND
        # expires_at clamped <= now so the unverified/stale access_token cannot be reused.
        future = (now + timedelta(minutes=30)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_force_old",
                refresh_token="rt_force_old",
                expires_at=future,
            ),
            host_id=self.host_id,
        )
        with self.assertRaises(SiwcAuthError):
            refresh_profile(
                self.settings_dir,
                force=True,
                http_post=lambda url, form: (
                    200,
                    {
                        "access_token": "at_force_unverified",
                        "refresh_token": "rt_force_rotated",
                        "id_token": id_tok_ok,
                        "expires_in": 3600,
                    },
                ),
                jwks_fetcher=lambda: (_ for _ in ()).throw(SiwcAuthError("无法获取 OpenAI JWKS 公钥")),
                now=now,
            )
        mid_force = load_profile(self.settings_dir)
        self.assertEqual(mid_force.refresh_token.reveal(), "rt_force_rotated")
        self.assertEqual(mid_force.access_token.reveal(), "at_force_old")
        self.assertTrue(mid_force.is_expired(now=now))
        self.assertTrue(mid_force.needs_refresh(now=now))

        # Case 3: JWKS succeeds, ID token fails sub verification -> do NOT persist rotated RT.
        id_tok_wrong_sub = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "aud": "oaiapp_test123",
                "sub": "user_sub_DIFFERENT",
                "email": "other@example.com",
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        )
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_sec_old",
                refresh_token="rt_sec_old",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )
        with self.assertRaises(SiwcRefreshError):
            refresh_profile(
                self.settings_dir,
                http_post=lambda url, form: (
                    200,
                    {
                        "access_token": "at_sec_new",
                        "refresh_token": "rt_sec_rotated_evil",
                        "id_token": id_tok_wrong_sub,
                        "expires_in": 3600,
                    },
                ),
                jwks_fetcher=lambda: jwks,
                now=now,
            )
        after_bad_sub = load_profile(self.settings_dir)
        self.assertEqual(after_bad_sub.refresh_token.reveal(), "rt_sec_old")

    def test_oauth_http_helpers_catch_huge_int_non_utf8_recursion_and_oversized_bodies(self) -> None:
        """Kanade P2-4: huge integers, non-UTF-8 JWKS, deep JSON RecursionError, and oversized
        bodies must translate to fixed domain errors rather than leaking raw exceptions."""
        import io
        from unittest.mock import patch

        from pns.runtime import siwc_profile as sp

        class _FakeResp:
            def __init__(self, body: bytes, status: int = 200):
                self._buf = io.BytesIO(body)
                self.status = status

            def read(self, amt: int = -1) -> bytes:
                return self._buf.read(amt)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        huge_int_body = b'{"expires_in":' + (b"9" * 5000) + b"}"
        with patch("urllib.request.urlopen", return_value=_FakeResp(huge_int_body)):
            status, parsed = sp.default_http_post_form(sp.SIWC_TOKEN_URL, {"grant_type": "refresh_token"})
        self.assertEqual((status, parsed), (200, {}))

        with patch("urllib.request.urlopen", return_value=_FakeResp(b"{}")):
            with patch.object(sp.json, "loads", side_effect=RecursionError("deep")):
                status, parsed = sp.default_http_post_form(sp.SIWC_TOKEN_URL, {"grant_type": "refresh_token"})
        self.assertEqual((status, parsed), (200, {}))

        oversized = b" " * (sp.MAX_OAUTH_RESPONSE_BYTES + 16)
        with patch("urllib.request.urlopen", return_value=_FakeResp(oversized)):
            with self.assertRaises(SiwcRefreshError) as ctx:
                sp.default_http_post_form(sp.SIWC_TOKEN_URL, {"grant_type": "refresh_token"})
        self.assertEqual(str(ctx.exception), "OpenAI 授权服务器响应过大")

        # JWKS: non-UTF-8 bytes, huge int, RecursionError, oversized body.
        with patch("urllib.request.urlopen", return_value=_FakeResp(b"\xff\xfe")):
            with self.assertRaises(SiwcAuthError) as ctx:
                sp.default_fetch_jwks()
        self.assertEqual(str(ctx.exception), "OpenAI JWKS 响应不是合法 JSON")

        huge_jwks = b'{"keys":[],"x":' + (b"9" * 5000) + b"}"
        with patch("urllib.request.urlopen", return_value=_FakeResp(huge_jwks)):
            with self.assertRaises(SiwcAuthError) as ctx:
                sp.default_fetch_jwks()
        self.assertEqual(str(ctx.exception), "OpenAI JWKS 响应不是合法 JSON")

        with patch("urllib.request.urlopen", return_value=_FakeResp(b"{}")):
            with patch.object(sp.json, "loads", side_effect=RecursionError("deep")):
                with self.assertRaises(SiwcAuthError) as ctx:
                    sp.default_fetch_jwks()
        self.assertEqual(str(ctx.exception), "OpenAI JWKS 响应不是合法 JSON")

        with patch("urllib.request.urlopen", return_value=_FakeResp(oversized)):
            with self.assertRaises(SiwcAuthError) as ctx:
                sp.default_fetch_jwks()
        self.assertEqual(str(ctx.exception), "OpenAI JWKS 响应过大")

    def test_expires_at_from_payload_rejects_short_ttl_and_clamps_upper_bound(self) -> None:
        """Kanade round-2 #8: never extend a short/non-positive finite expires_in past its real
        lifetime; reject < MIN_EXPIRES_IN_SECONDS while still clamping > MAX_EXPIRES_IN_SECONDS."""
        from pns.runtime import siwc_profile as sp

        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        max_exp = (now + timedelta(seconds=sp.MAX_EXPIRES_IN_SECONDS)).isoformat()
        default_exp = (now + timedelta(seconds=3600)).isoformat()

        for short in (-3600, -1, 0, 0.5, 1, 30, sp.REFRESH_SKEW_SECONDS, sp.MIN_EXPIRES_IN_SECONDS - 1):
            with self.subTest(short=short):
                with self.assertRaises(SiwcAuthError) as ctx:
                    sp.expires_at_from_payload(now, short)
                self.assertEqual(str(ctx.exception), "令牌响应的 expires_in 过短，已拒绝")

        for huge in (sp.MAX_EXPIRES_IN_SECONDS + 1, 1e11, 1e20):
            with self.subTest(huge=huge):
                self.assertEqual(sp.expires_at_from_payload(now, huge), max_exp)

        for invalid in (True, False, "3600", None, float("inf"), float("-inf"), float("nan"), 10**400):
            with self.subTest(invalid=invalid):
                self.assertEqual(sp.expires_at_from_payload(now, invalid), default_exp)

        for normal in (sp.MIN_EXPIRES_IN_SECONDS, 600, 3600, 86400, sp.MAX_EXPIRES_IN_SECONDS):
            with self.subTest(normal=normal):
                self.assertEqual(
                    sp.expires_at_from_payload(now, normal),
                    (now + timedelta(seconds=normal)).isoformat(),
                )

    def test_refresh_short_ttl_preserves_rotated_refresh_token_after_identity_and_commit_checks(self) -> None:
        """Kanade round-3 P2 #2: short-TTL rejection must preserve a rotated refresh_token
        after identity and concurrent-write checks pass, without adopting the short-TTL AT."""
        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        expired = (now - timedelta(minutes=10)).isoformat()
        jwks = _make_jwks()
        id_tok_ok = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "aud": "oaiapp_test123",
                "sub": "user_sub_1",
                "email": "airi@example.com",
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        )
        id_tok_wrong_sub = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "aud": "oaiapp_test123",
                "sub": "user_sub_OTHER",
                "email": "other@example.com",
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        )

        # Case 1: rotated RT2 + expires_in=1 (no id_token) -> RT2 saved, AT rejected, next call redeems RT2.
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_old_1",
                refresh_token="rt_1",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )
        redeemed = []

        def post_short_then_ok(url, form):
            rt = form["refresh_token"]
            redeemed.append(rt)
            if rt == "rt_1":
                return 200, {"access_token": "at_short_bad", "refresh_token": "rt_2", "expires_in": 1}
            if rt == "rt_2":
                return 200, {"access_token": "at_recovered", "refresh_token": "rt_3", "expires_in": 3600}
            return 400, {"error": "invalid_grant"}

        with self.assertRaises(SiwcRefreshError) as ctx:
            refresh_profile(self.settings_dir, http_post=post_short_then_ok, now=now)
        self.assertEqual(str(ctx.exception), "令牌响应的 expires_in 过短，已拒绝")

        mid = load_profile(self.settings_dir)
        self.assertEqual(mid.refresh_token.reveal(), "rt_2")
        self.assertEqual(mid.access_token.reveal(), "at_old_1")
        self.assertTrue(mid.is_expired(now=now))
        self.assertTrue(mid.needs_refresh(now=now))

        # After any cooldown window, refreshing must submit rt_2 and recover.
        recovered = refresh_profile(
            self.settings_dir,
            http_post=post_short_then_ok,
            now=now + timedelta(minutes=10),
        )
        self.assertEqual(redeemed, ["rt_1", "rt_2"])
        self.assertEqual(recovered.access_token.reveal(), "at_recovered")
        self.assertEqual(recovered.refresh_token.reveal(), "rt_3")

        # Case 2: rotated RT2 + valid id_token (matching sub) + expires_in=1 -> RT2 saved, AT/ID not adopted.
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_old_2",
                refresh_token="rt_id_1",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )
        with self.assertRaises(SiwcRefreshError):
            refresh_profile(
                self.settings_dir,
                http_post=lambda url, form: (
                    200,
                    {
                        "access_token": "at_short_with_id",
                        "refresh_token": "rt_id_2",
                        "id_token": id_tok_ok,
                        "expires_in": 1,
                    },
                ),
                jwks_fetcher=lambda: jwks,
                now=now,
            )
        mid2 = load_profile(self.settings_dir)
        self.assertEqual(mid2.refresh_token.reveal(), "rt_id_2")
        self.assertEqual(mid2.access_token.reveal(), "at_old_2")
        self.assertEqual(mid2.id_token.reveal(), "id_tok_placeholder")
        self.assertTrue(mid2.is_expired(now=now))

        # Case 3: rotated RT2 + mismatched sub in id_token + expires_in=1 -> MUST NOT save RT2.
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_old_3",
                refresh_token="rt_sec_1",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )
        with self.assertRaises(SiwcRefreshError) as bad_sub_ctx:
            refresh_profile(
                self.settings_dir,
                http_post=lambda url, form: (
                    200,
                    {
                        "access_token": "at_short_evil",
                        "refresh_token": "rt_sec_evil",
                        "id_token": id_tok_wrong_sub,
                        "expires_in": 1,
                    },
                ),
                jwks_fetcher=lambda: jwks,
                now=now,
            )
        self.assertEqual(str(bad_sub_ctx.exception), "刷新返回的账户身份不一致")
        self.assertEqual(load_profile(self.settings_dir).refresh_token.reveal(), "rt_sec_1")

        # Case 4: profile deleted during refresh returning rotated RT2 + expires_in=1 -> MUST NOT resurrect.
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_old_4",
                refresh_token="rt_del_1",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )

        def post_while_deleted(url, form):
            (self.settings_dir / SIWC_PROFILES_FILE).unlink()
            return 200, {"access_token": "at_short_del", "refresh_token": "rt_del_2", "expires_in": 1}

        with self.assertRaises(SiwcRefreshError):
            refresh_profile(self.settings_dir, http_post=post_while_deleted, now=now)
        self.assertIsNone(load_profile(self.settings_dir))

    def test_refresh_short_ttl_triggers_cooldown_backoff_and_prevents_post_storm(self) -> None:
        """Kanade round-3 P2 #1: repeated calls after a short-TTL rejection must fail fast
        during cooldown instead of storming the upstream token endpoint."""
        from unittest.mock import patch
        from pns.logic import openai_responses
        from pns.runtime import siwc_profile as sp

        # 1) Public complete_text() -> SiwcSecret.reveal() -> refresh_profile() storm probe:
        # 8 consecutive calls while upstream returns expires_in=1 must send ONLY 1 token POST
        # and 0 inference requests.
        expired_real = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_storm_old",
                refresh_token="rt_storm_1",
                expires_at=expired_real,
            ),
            host_id=self.host_id,
        )
        post_calls = []
        inference_calls = []

        import io
        import urllib.parse

        class _FakeStormResp:
            status = 200

            def __init__(self, body: bytes):
                self._buf = io.BytesIO(body)

            def read(self, amt: int = -1) -> bytes:
                return self._buf.read(amt)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            parsed_form = dict(urllib.parse.parse_qsl(req.data.decode("utf-8")))
            post_calls.append(parsed_form["refresh_token"])
            body = json.dumps(
                {"access_token": "at_storm_short", "refresh_token": "rt_storm_2", "expires_in": 1}
            ).encode("utf-8")
            return _FakeStormResp(body)

        class _CountingClient:
            class _Responses:
                def create(self, **kw):
                    inference_calls.append(kw)
                    return iter([])

            responses = _Responses()

        handle = openai_responses._SiwcClientHandle("at_storm_old", factory=lambda tok, base_url=None: _CountingClient())
        secret = SiwcSecret(self.settings_dir)
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            for _ in range(8):
                with self.assertRaises(SiwcRefreshError):
                    openai_responses.complete_text(
                        handle,
                        model="gpt-5.6-luna",
                        instructions="sys",
                        input_items=[{"role": "user", "content": "hi"}],
                        secret=secret,
                    )

        self.assertEqual(post_calls, ["rt_storm_1"])
        self.assertEqual(inference_calls, [])
        self.assertEqual(load_profile(self.settings_dir).refresh_token.reveal(), "rt_storm_2")

        # 2) Exponential backoff with explicit timestamps and recovery once cooldown elapses.
        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        expired_t0 = (t0 - timedelta(minutes=10)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_exp_old",
                refresh_token="rt_b1",
                expires_at=expired_t0,
            ),
            host_id=self.host_id,
        )
        seq = []

        def backoff_post(url, form):
            rt = form["refresh_token"]
            seq.append(rt)
            if rt == "rt_b1":
                return 200, {"access_token": "at_s1", "refresh_token": "rt_b2", "expires_in": 1}
            if rt == "rt_b2":
                return 200, {"access_token": "at_s2", "refresh_token": "rt_b3", "expires_in": 1}
            if rt == "rt_b3":
                return 200, {"access_token": "at_ok", "refresh_token": "rt_b4", "expires_in": 3600}
            return 400, {"error": "invalid_grant"}

        # t0: 1st POST fails with short TTL -> base cooldown (15s).
        with self.assertRaises(SiwcRefreshError):
            refresh_profile(self.settings_dir, http_post=backoff_post, now=t0)
        self.assertEqual(seq, ["rt_b1"])

        # t0 + 14s: still inside 1st cooldown -> NO POST.
        with self.assertRaises(SiwcRefreshError) as cd1:
            refresh_profile(self.settings_dir, http_post=backoff_post, now=t0 + timedelta(seconds=14))
        self.assertIn("冷却", str(cd1.exception))
        self.assertEqual(seq, ["rt_b1"])

        # t0 + 15s: 1st cooldown elapsed -> 2nd POST submits rt_b2 -> fails again -> 30s cooldown.
        with self.assertRaises(SiwcRefreshError):
            refresh_profile(
                self.settings_dir,
                http_post=backoff_post,
                now=t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS),
            )
        self.assertEqual(seq, ["rt_b1", "rt_b2"])

        # t0 + 44s: still inside 2nd doubled cooldown (15 + 30 = 45s) -> NO POST.
        with self.assertRaises(SiwcRefreshError) as cd2:
            refresh_profile(
                self.settings_dir,
                http_post=backoff_post,
                now=t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS * 3 - 1),
            )
        self.assertIn("冷却", str(cd2.exception))
        self.assertEqual(seq, ["rt_b1", "rt_b2"])

        # t0 + 45s: 2nd cooldown elapsed -> 3rd POST submits rt_b3 -> recovers!
        recovered = refresh_profile(
            self.settings_dir,
            http_post=backoff_post,
            now=t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS * 3),
        )
        self.assertEqual(seq, ["rt_b1", "rt_b2", "rt_b3"])
        self.assertEqual(recovered.access_token.reveal(), "at_ok")
        self.assertEqual(recovered.refresh_token.reveal(), "rt_b4")

        # 3) Out-of-process profile replacement (new saved_at) bypasses stale cooldown immediately.
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_oop_old",
                refresh_token="rt_oop_1",
                expires_at=expired_t0,
            ),
            host_id=self.host_id,
        )
        with self.assertRaises(SiwcRefreshError):
            refresh_profile(
                self.settings_dir,
                http_post=lambda url, form: (200, {"access_token": "at_short", "expires_in": 1}),
                now=t0,
            )
        # Simulate another process rewriting siwc_profiles.json directly on disk with new saved_at.
        path = self.settings_dir / SIWC_PROFILES_FILE
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["profiles"]["default"]["saved_at"] = (t0 + timedelta(seconds=1)).isoformat()
        raw["profiles"]["default"]["refresh_token"] = "rt_oop_relogin"
        path.write_text(json.dumps(raw), encoding="utf-8")

        oop_redeemed = []

        def post_after_relogin(url, form):
            oop_redeemed.append(form["refresh_token"])
            return 200, {"access_token": "at_oop_ok", "refresh_token": "rt_oop_2", "expires_in": 3600}

        refreshed = refresh_profile(
            self.settings_dir,
            http_post=post_after_relogin,
            now=t0 + timedelta(seconds=2),
        )
        self.assertEqual(oop_redeemed, ["rt_oop_relogin"])
        self.assertEqual(refreshed.access_token.reveal(), "at_oop_ok")

    def test_cross_process_refresh_cooldown_is_shared_and_not_reset_by_rt_preservation(self) -> None:
        """Kanade round-4 P2 #1: cooldown state persisted in siwc_profiles.json under the
        cross-process lock must be shared across processes and never cleared by RT preservation."""
        import os
        import subprocess
        import sys
        from pns.runtime import siwc_profile as sp

        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        expired_t0 = (t0 - timedelta(minutes=10)).isoformat()

        # Verify legacy v1 profile JSON without any refresh_backoff_* fields still loads cleanly.
        legacy_payload = {
            "version": 1,
            "host_id": self.host_id,
            "profiles": {
                "default": {
                    "email": "airi@example.com",
                    "issuer": SIWC_ISSUER,
                    "subject": "user_sub_1",
                    "client_id": "oaiapp_test123",
                    "ext_agent_host_id": self.host_id,
                    "id_token": "id_legacy",
                    "access_token": "at_legacy",
                    "refresh_token": "rt_1",
                    "token_type": "Bearer",
                    "expires_at": expired_t0,
                    "scopes": list(SIWC_DEFAULT_SCOPES),
                    "model": "gpt-5.6-luna",
                    "saved_at": "2026-12-09T00:00:00+00:00",
                }
            },
        }
        (self.settings_dir / SIWC_PROFILES_FILE).write_text(json.dumps(legacy_payload), encoding="utf-8")
        loaded_legacy = load_profile(self.settings_dir)
        self.assertIsNotNone(loaded_legacy)
        self.assertEqual(loaded_legacy.refresh_token.reveal(), "rt_1")

        posts_log = Path(self._tmp.name) / "xproc_posts.log"

        def post_in_parent(url, form):
            rt = form["refresh_token"]
            with posts_log.open("a", encoding="utf-8") as f:
                f.write(f"A:{rt}\n")
            if rt == "rt_1":
                return 200, {"access_token": "at_s1", "refresh_token": "rt_2", "expires_in": 1}
            if rt == "rt_3":
                return 200, {"access_token": "at_recovered", "refresh_token": "rt_4", "expires_in": 3600}
            return 200, {"access_token": "at_sx", "refresh_token": "rt_unexpected", "expires_in": 1}

        child_code = (
            "import sys\n"
            "from datetime import datetime\n"
            "from pathlib import Path\n"
            "from pns.runtime.siwc_profile import SiwcRefreshError, refresh_profile\n"
            "sdir, log_path, now_iso, next_rt = sys.argv[1:5]\n"
            "now = datetime.fromisoformat(now_iso)\n"
            "def fake_post(url, form):\n"
            "    with open(log_path, 'a', encoding='utf-8') as f:\n"
            "        f.write(f'B:{form[\"refresh_token\"]}\\n')\n"
            "    return 200, {'access_token': 'at_b_short', 'refresh_token': next_rt, 'expires_in': 1}\n"
            "try:\n"
            "    refresh_profile(Path(sdir), http_post=fake_post, now=now)\n"
            "except SiwcRefreshError as e:\n"
            "    print(str(e))\n"
            "    sys.exit(10)\n"
            "sys.exit(0)\n"
        )
        env = dict(os.environ, PYTHONPATH=str(_REPO_ROOT))

        def run_child(at_dt: datetime, next_rt: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-c", child_code, str(self.settings_dir), str(posts_log), at_dt.isoformat(), next_rt],
                cwd=str(_REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )

        # 1) Process A at t=0 submits rt_1 -> short TTL + rt_2 -> enters 15s cooldown on disk.
        with self.assertRaises(SiwcRefreshError):
            refresh_profile(self.settings_dir, http_post=post_in_parent, now=t0)

        # 2) Process B at t=1 must see Process A's persisted cooldown -> 0 POSTs.
        res_b1 = run_child(t0 + timedelta(seconds=1), "rt_b_unused")
        self.assertEqual(res_b1.returncode, 10, res_b1.stderr)
        self.assertIn("冷却", res_b1.stdout)

        # 3) Process A at t=2 must STILL be in cooldown -> 0 POSTs (total still 1 POST!).
        with self.assertRaises(SiwcRefreshError) as ctx_a2:
            refresh_profile(self.settings_dir, http_post=post_in_parent, now=t0 + timedelta(seconds=2))
        self.assertIn("冷却", str(ctx_a2.exception))
        self.assertEqual(posts_log.read_text(encoding="utf-8").splitlines(), ["A:rt_1"])

        # 4) Process B at t=15s retries (submits rt_2 -> returns rt_3 + short TTL) -> 30s cooldown until t=45s.
        res_b2 = run_child(t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS), "rt_3")
        self.assertEqual(res_b2.returncode, 10, res_b2.stderr)
        self.assertEqual(posts_log.read_text(encoding="utf-8").splitlines(), ["A:rt_1", "B:rt_2"])

        # 5) Process A at t=30s sees Process B's doubled 30s cooldown -> 0 POSTs.
        with self.assertRaises(SiwcRefreshError) as ctx_a3:
            refresh_profile(
                self.settings_dir,
                http_post=post_in_parent,
                now=t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS * 2),
            )
        self.assertIn("冷却", str(ctx_a3.exception))
        self.assertEqual(posts_log.read_text(encoding="utf-8").splitlines(), ["A:rt_1", "B:rt_2"])

        # 6) Process A at t=45s recovers with rt_3 and clears persisted cooldown.
        recovered = refresh_profile(
            self.settings_dir,
            http_post=post_in_parent,
            now=t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS * 3),
        )
        self.assertEqual(posts_log.read_text(encoding="utf-8").splitlines(), ["A:rt_1", "B:rt_2", "A:rt_3"])
        self.assertEqual(recovered.access_token.reveal(), "at_recovered")
        self.assertEqual(recovered.refresh_token.reveal(), "rt_4")
        self.assertIsNone(recovered.refresh_backoff_until)
        self.assertEqual(recovered.refresh_backoff_failures, 0)

    def test_refresh_cooldown_starts_after_slow_post_completes(self) -> None:
        """Kanade round-4 P2 #2: a slow 16s POST returning short TTL must start its 15s
        cooldown from completion time (t+16s -> t+31s), not from request start (t+0s -> t+15s)."""
        from unittest.mock import patch
        from pns.runtime import siwc_profile as sp

        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        clock = [t0]
        expired = (t0 - timedelta(minutes=10)).isoformat()
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_slow_old",
                refresh_token="rt_slow_1",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )

        posts = []

        def slow_post(url, form):
            rt = form["refresh_token"]
            posts.append(rt)
            if rt == "rt_slow_1":
                # Simulate a 16-second upstream token POST (> 15s base cooldown).
                clock[0] = clock[0] + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS + 1)
                return 200, {"access_token": "at_slow_short", "refresh_token": "rt_slow_2", "expires_in": 1}
            return 200, {"access_token": "at_slow_ok", "refresh_token": "rt_slow_3", "expires_in": 3600}

        def fake_utc_now(now=None):
            if now is None:
                return clock[0]
            return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

        with patch.object(sp, "_utc_now", side_effect=fake_utc_now):
            # Call 1 starts at t=0, finishes at t=16s -> cooldown must hold until t=31s.
            with self.assertRaises(SiwcRefreshError):
                refresh_profile(self.settings_dir, http_post=slow_post)
            self.assertEqual(posts, ["rt_slow_1"])

            # Immediate Call 2 at t=16s must be rejected by cooldown with ZERO new POST.
            with self.assertRaises(SiwcRefreshError) as ctx2:
                refresh_profile(self.settings_dir, http_post=slow_post)
            self.assertIn("冷却", str(ctx2.exception))
            self.assertEqual(posts, ["rt_slow_1"])

            # Call 3 at t=30s (still < 31s) is still in cooldown.
            clock[0] = t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS * 2)
            with self.assertRaises(SiwcRefreshError) as ctx3:
                refresh_profile(self.settings_dir, http_post=slow_post)
            self.assertIn("冷却", str(ctx3.exception))
            self.assertEqual(posts, ["rt_slow_1"])

            # Call 4 at t=31s (16s + 15s) is allowed to retry and recovers with rt_slow_2.
            clock[0] = t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS * 2 + 1)
            recovered = refresh_profile(self.settings_dir, http_post=slow_post)
            self.assertEqual(posts, ["rt_slow_1", "rt_slow_2"])
            self.assertEqual(recovered.access_token.reveal(), "at_slow_ok")

    def test_refresh_jwks_failure_records_cooldown_and_prevents_post_storm(self) -> None:
        """Kanade round-4 P2 #3: when refresh returns id_token + short TTL + rotated RT and
        JWKS fetch fails, cooldown must still engage so repeated calls do not storm upstream."""
        from pns.runtime import siwc_profile as sp

        t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
        expired = (t0 - timedelta(minutes=10)).isoformat()
        jwks = _make_jwks()
        id_tok_ok = _sign_rs256_jwt(
            {
                "iss": SIWC_ISSUER,
                "aud": "oaiapp_test123",
                "sub": "user_sub_1",
                "email": "airi@example.com",
                "exp": int((t0 + timedelta(hours=1)).timestamp()),
            }
        )
        save_profile(
            self.settings_dir,
            _sample_profile(
                host_id=self.host_id,
                access_token="at_jwks_old",
                refresh_token="rt_jwks_1",
                expires_at=expired,
            ),
            host_id=self.host_id,
        )

        posts = []

        def post_jwks_storm(url, form):
            rt = form["refresh_token"]
            posts.append(rt)
            return (
                200,
                {
                    "access_token": "at_jwks_unverified",
                    "refresh_token": f"rt_jwks_rot_{len(posts)}",
                    "id_token": id_tok_ok,
                    "expires_in": 1,
                },
            )

        # Call 1 hits upstream, JWKS fails -> preserves RT + records cooldown -> raises SiwcAuthError.
        with self.assertRaises(SiwcAuthError):
            refresh_profile(
                self.settings_dir,
                http_post=post_jwks_storm,
                jwks_fetcher=lambda: (_ for _ in ()).throw(SiwcAuthError("无法获取 OpenAI JWKS 公钥")),
                now=t0,
            )

        # Calls 2..8 within cooldown must fail fast without hitting upstream!
        for step in range(1, 8):
            with self.assertRaises(SiwcRefreshError) as ctx:
                refresh_profile(
                    self.settings_dir,
                    http_post=post_jwks_storm,
                    jwks_fetcher=lambda: (_ for _ in ()).throw(SiwcAuthError("无法获取 OpenAI JWKS 公钥")),
                    now=t0 + timedelta(seconds=step),
                )
            self.assertIn("冷却", str(ctx.exception))

        self.assertEqual(posts, ["rt_jwks_1"])
        mid = load_profile(self.settings_dir)
        self.assertEqual(mid.refresh_token.reveal(), "rt_jwks_rot_1")
        self.assertEqual(mid.access_token.reveal(), "at_jwks_old")
        self.assertEqual(mid.id_token.reveal(), "id_tok_placeholder")
        self.assertTrue(mid.is_expired(now=t0))

        # After cooldown elapses and JWKS recovers, next call redeems rt_jwks_rot_1 and succeeds.
        recovered = refresh_profile(
            self.settings_dir,
            http_post=lambda url, form: (
                posts.append(form["refresh_token"])
                or (
                    200,
                    {
                        "access_token": "at_jwks_recovered",
                        "refresh_token": "rt_jwks_final",
                        "id_token": id_tok_ok,
                        "expires_in": 3600,
                    },
                )
            ),
            jwks_fetcher=lambda: jwks,
            now=t0 + timedelta(seconds=sp.REFRESH_BACKOFF_BASE_SECONDS),
        )
        self.assertEqual(posts, ["rt_jwks_1", "rt_jwks_rot_1"])
        self.assertEqual(recovered.access_token.reveal(), "at_jwks_recovered")
        self.assertEqual(recovered.refresh_token.reveal(), "rt_jwks_final")








if __name__ == "__main__":
    unittest.main()
