"""OIDC 協議與 JWT 驗簽：授權碼 + PKCE、JWKS 快取與 ID Token 聲明校驗。

本檔以 ``cryptography`` 現場生成密鑰並手寫 JWS，固定三件事：

- 只接受 compact JWS 與白名單算法（``RS256``／``ES256``；``HS256`` 僅在明確
  允許時），``alg=none``、未知算法、壞簽名、換掉載荷一律拒絕；
- 聲明 ``iss``／``aud``／``exp``／``nbf``／``iat``／``nonce`` 逐項校驗，時鐘偏差
  以 60 秒為限，``now`` 可注入，故測試不依賴真實時鐘；
- 授權碼流程的 discovery、JWKS（1 小時快取、``kid`` 輪換）與 token 交換全部
  走 ``httpx.MockTransport``，全程不碰真實網絡；錯誤訊息不得帶出 token、客戶端
  密鑰或 IdP 回應正文。

測試只用測試內生成的密鑰，不讀取任何真實 IdP 配置，也不驗證特定機構
（Entra／Keycloak）的配置差異——那屬於假 IdP 的 API 測試（Task 5）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.parse
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from kkg.oidc import (OIDCClient, OIDCConfig, OIDCError, new_state, pkce_pair, verify_jwt)

ISSUER = "https://idp.example"
CLIENT_ID = "grantflow-web"
CLIENT_SECRET = "s3cr3t-client-secret"
REDIRECT_URI = "https://grantflow.example/auth/oidc/callback"
AUDIENCE = CLIENT_ID
NOW = datetime(2026, 12, 3, 0, 0, 0, tzinfo=timezone.utc)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64_int(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8 or 1, "big"))


def _ts(moment: datetime) -> int:
    return int(moment.timestamp())


def _claims(**overrides) -> dict:
    """預設為「此刻有效」的 ID Token 聲明；負例只覆寫要測的那一項。"""
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "user-1",
        "exp": _ts(NOW) + 300,
        "iat": _ts(NOW) - 10,
        "nonce": "nonce-1",
        "email": "alice@example.org",
        "email_verified": True,
    }
    claims.update(overrides)
    return claims


def _jwk_rsa(key: rsa.RSAPrivateKey, kid: str = "rsa-1") -> dict:
    numbers = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256",
            "n": _b64_int(numbers.n), "e": _b64_int(numbers.e)}


def _jwk_ec(key: ec.EllipticCurvePrivateKey, kid: str = "ec-1") -> dict:
    numbers = key.public_key().public_numbers()
    return {"kty": "EC", "kid": kid, "use": "sig", "alg": "ES256", "crv": "P-256",
            "x": _b64(numbers.x.to_bytes(32, "big")),
            "y": _b64(numbers.y.to_bytes(32, "big"))}


def _sign(claims: dict, algorithm: str, key, *, kid: str | None = "rsa-1",
          header: dict | None = None) -> str:
    """手寫 compact JWS：header.payload.signature，簽名輸入是 ASCII 兩段拼接。"""
    header = dict(header) if header is not None else {"alg": algorithm, "typ": "JWT"}
    if kid is not None and "kid" not in header:
        header["kid"] = kid
    header_b64 = _b64(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode())
    claims_b64 = _b64(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode())
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    if algorithm == "none":
        signature = b""
    elif algorithm == "RS256":
        signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    elif algorithm == "ES256":
        der = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r_value, s_value = decode_dss_signature(der)
        signature = r_value.to_bytes(32, "big") + s_value.to_bytes(32, "big")
    elif algorithm == "HS256":
        signature = hmac.new(key, signing_input, hashlib.sha256).digest()
    else:  # pragma: no cover - 測試自身寫錯時立即失敗
        raise AssertionError(f"測試未支援的算法：{algorithm}")
    return f"{header_b64}.{claims_b64}.{_b64(signature)}"


def _tamper_signature(token: str) -> str:
    header_b64, claims_b64, _ = token.split(".")
    sig_b64 = _b64(bytes(64))
    return f"{header_b64}.{claims_b64}.{sig_b64}"


def _config(**overrides) -> OIDCConfig:
    values = {"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
              "redirect_uri": REDIRECT_URI}
    values.update(overrides)
    return OIDCConfig(**values)


def _metadata(**overrides) -> dict:
    document = {"issuer": ISSUER,
                "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": ISSUER + "/token",
                "jwks_uri": ISSUER + "/jwks"}
    document.update(overrides)
    return document


class FakeIdP:
    """進程內假 IdP：只回答 discovery／JWKS／token，不碰真實網絡。"""

    def __init__(self, rsa_key):
        self.rsa_key = rsa_key
        self.metadata = _metadata()
        self.jwks_document = {"keys": [_jwk_rsa(rsa_key)]}
        self.discovery_hits = 0
        self.jwks_hits = 0
        self.token_requests: list[httpx.Request] = []
        self.id_token: str | None = None
        self.token_status = 200
        self.token_body: dict | None = None
        self.token_raw: str | None = None
        self.token_handler = None
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            self.discovery_hits += 1
            return httpx.Response(200, json=self.metadata)
        if path == "/jwks":
            self.jwks_hits += 1
            return httpx.Response(200, json=self.jwks_document)
        if path == "/token":
            self.token_requests.append(request)
            if self.token_handler is not None:
                return self.token_handler(request)
            if self.token_raw is not None:
                return httpx.Response(self.token_status, text=self.token_raw)
            if self.token_body is not None:
                return httpx.Response(self.token_status, json=self.token_body)
            token = self.id_token or _sign(_claims(), "RS256", self.rsa_key)
            return httpx.Response(200, json={"access_token": "at-1", "token_type": "Bearer",
                                             "id_token": token})
        return httpx.Response(404)


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def ec_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture
def jwks(rsa_key) -> dict:
    return {"keys": [_jwk_rsa(rsa_key)]}


@pytest.fixture
def idp(rsa_key) -> FakeIdP:
    return FakeIdP(rsa_key)


@pytest.fixture
def make_client():
    """建立注入 MockTransport 的 OIDCClient；測試結束關閉底層 httpx client。"""
    opened: list[httpx.Client] = []

    def build(*, transport, config: OIDCConfig | None = None, clock=None) -> OIDCClient:
        http = httpx.Client(transport=transport)
        opened.append(http)
        return OIDCClient(config or _config(), http=http,
                          clock=clock or (lambda: NOW))

    yield build
    for http in opened:
        http.close()


# ---------------------------------------------------------------------------
# 配置、PKCE 與 state
# ---------------------------------------------------------------------------

def test_config_requires_issuer_client_id_and_redirect_uri():
    with pytest.raises(ValueError):
        OIDCConfig(issuer="", client_id=CLIENT_ID, redirect_uri=REDIRECT_URI)
    with pytest.raises(ValueError):
        OIDCConfig(issuer="   ", client_id=CLIENT_ID, redirect_uri=REDIRECT_URI)
    with pytest.raises(ValueError):
        OIDCConfig(issuer=ISSUER, client_id="", redirect_uri=REDIRECT_URI)
    with pytest.raises(ValueError):
        OIDCConfig(issuer=ISSUER, client_id=CLIENT_ID, redirect_uri="")
    with pytest.raises(ValueError):
        OIDCConfig(issuer=ISSUER, client_id=CLIENT_ID)  # 未給 redirect_uri，必須早爆


def test_config_strips_issuer_trailing_slash_and_keeps_defaults():
    config = OIDCConfig(issuer=ISSUER + "/", client_id=CLIENT_ID,
                        redirect_uri=REDIRECT_URI)
    assert config.issuer == ISSUER
    assert config.client_secret == ""
    assert config.scopes == "openid profile email"
    assert config.allow_hs256 is False


def test_config_rejects_plaintext_remote_issuer():
    with pytest.raises(ValueError, match="https"):
        OIDCConfig(issuer="http://idp.example", client_id=CLIENT_ID,
                   redirect_uri=REDIRECT_URI)


def test_config_allows_loopback_http_issuer():
    config = OIDCConfig(issuer="http://127.0.0.1:9000", client_id=CLIENT_ID,
                        redirect_uri=REDIRECT_URI)
    assert config.issuer == "http://127.0.0.1:9000"


def test_pkce_pair_matches_rfc7636_s256():
    verifier, challenge = pkce_pair()
    assert 43 <= len(verifier) <= 128
    assert set(verifier) <= set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
    expected = _b64(hashlib.sha256(verifier.encode("ascii")).digest())
    assert challenge == expected
    assert "=" not in challenge
    assert pkce_pair()[0] != verifier  # 每次新生成，不是常數


def test_new_state_is_random_url_safe():
    first, second = new_state(), new_state()
    assert first != second
    assert len(first) >= 43
    assert set(first) <= set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


# ---------------------------------------------------------------------------
# verify_jwt：RS256 正例與負例
# ---------------------------------------------------------------------------

def test_rs256_verifies_and_returns_claims(rsa_key, jwks):
    token = _sign(_claims(), "RS256", rsa_key)
    claims = verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE,
                        nonce="nonce-1", now=NOW)
    assert claims["sub"] == "user-1"
    assert claims["email"] == "alice@example.org"
    assert claims["email_verified"] is True


def test_rs256_rejects_tampered_signature(rsa_key, jwks):
    token = _tamper_signature(_sign(_claims(), "RS256", rsa_key))
    with pytest.raises(OIDCError, match="簽名"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_rs256_rejects_tampered_payload(rsa_key, jwks):
    header_b64, claims_b64, signature_b64 = _sign(_claims(), "RS256", rsa_key).split(".")
    payload = json.loads(base64.urlsafe_b64decode(claims_b64 + "=" * (-len(claims_b64) % 4)))
    payload["sub"] = "attacker"
    forged = _b64(json.dumps(payload, separators=(",", ":")).encode())
    with pytest.raises(OIDCError, match="簽名"):
        verify_jwt(f"{header_b64}.{forged}.{signature_b64}", jwks, issuer=ISSUER,
                   audience=AUDIENCE, now=NOW)


def test_alg_none_is_rejected(rsa_key, jwks):
    token = _sign(_claims(), "none", None, header={"alg": "none"})
    with pytest.raises(OIDCError, match="算法"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_unknown_algorithm_is_rejected(rsa_key, jwks):
    token = _sign(_claims(), "RS256", rsa_key, header={"alg": "RS512", "kid": "rsa-1"})
    with pytest.raises(OIDCError, match="算法"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_iss_mismatch_is_rejected(rsa_key, jwks):
    token = _sign(_claims(iss="https://evil.example"), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="iss"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_issuer_with_trailing_slash_is_accepted(rsa_key, jwks):
    # Entra v1／ADFS／Auth0／B2C 的 canonical issuer 以「/」結尾；不能因為
    # 配置端正規化去斜線就永遠驗不過。
    issuer = ISSUER + "/"
    token = _sign(_claims(iss=issuer), "RS256", rsa_key)
    claims = verify_jwt(token, jwks, issuer=issuer, audience=AUDIENCE, now=NOW)
    assert claims["iss"] == issuer


def test_aud_mismatch_is_rejected(rsa_key, jwks):
    token = _sign(_claims(aud="another-client"), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="aud"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_aud_list_containing_audience_is_accepted(rsa_key, jwks):
    token = _sign(_claims(aud=["another-client", AUDIENCE], azp=AUDIENCE),
                  "RS256", rsa_key)
    claims = verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)
    assert AUDIENCE in claims["aud"]


def test_multiple_audiences_without_azp_is_rejected(rsa_key, jwks):
    token = _sign(_claims(aud=["another-client", AUDIENCE]), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="azp"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_azp_mismatch_is_rejected(rsa_key, jwks):
    token = _sign(_claims(aud=["another-client", AUDIENCE], azp="another-client"),
                  "RS256", rsa_key)
    with pytest.raises(OIDCError, match="azp"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_azp_matches_even_with_single_audience(rsa_key, jwks):
    token = _sign(_claims(azp=AUDIENCE), "RS256", rsa_key)
    assert verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE,
                      now=NOW)["azp"] == AUDIENCE


def test_missing_exp_is_rejected(rsa_key, jwks):
    claims = _claims()
    del claims["exp"]
    with pytest.raises(OIDCError, match="exp"):
        verify_jwt(_sign(claims, "RS256", rsa_key), jwks, issuer=ISSUER,
                   audience=AUDIENCE, now=NOW)


def test_expired_beyond_leeway_is_rejected(rsa_key, jwks):
    token = _sign(_claims(exp=_ts(NOW) - 120), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="exp"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_expiry_within_leeway_is_accepted(rsa_key, jwks):
    token = _sign(_claims(exp=_ts(NOW) - 30), "RS256", rsa_key)
    assert verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)["sub"]


def test_nbf_in_the_future_beyond_leeway_is_rejected(rsa_key, jwks):
    token = _sign(_claims(nbf=_ts(NOW) + 120), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="nbf"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_nbf_within_leeway_is_accepted(rsa_key, jwks):
    token = _sign(_claims(nbf=_ts(NOW) + 30), "RS256", rsa_key)
    assert verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)["sub"]


def test_iat_in_the_future_beyond_leeway_is_rejected(rsa_key, jwks):
    token = _sign(_claims(iat=_ts(NOW) + 120), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="iat"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_iat_within_leeway_is_accepted(rsa_key, jwks):
    token = _sign(_claims(iat=_ts(NOW) + 30), "RS256", rsa_key)
    assert verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)["sub"]


def test_nonce_mismatch_is_rejected(rsa_key, jwks):
    token = _sign(_claims(nonce="another-nonce"), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="nonce"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE,
                   nonce="nonce-1", now=NOW)


def test_missing_nonce_claim_is_rejected_when_expected(rsa_key, jwks):
    claims = _claims()
    del claims["nonce"]
    with pytest.raises(OIDCError, match="nonce"):
        verify_jwt(_sign(claims, "RS256", rsa_key), jwks, issuer=ISSUER,
                   audience=AUDIENCE, nonce="nonce-1", now=NOW)


def test_nonce_is_not_required_when_not_expected(rsa_key, jwks):
    claims = _claims()
    del claims["nonce"]
    token = _sign(claims, "RS256", rsa_key)
    assert verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)["sub"]


def test_exp_must_be_numeric(rsa_key, jwks):
    token = _sign(_claims(exp=str(_ts(NOW) + 300)), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="exp"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_exp_nan_is_rejected(rsa_key, jwks):
    token = _sign(_claims(exp=float("nan")), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="exp"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_aud_type_must_be_string_or_list(rsa_key, jwks):
    token = _sign(_claims(aud=123), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="aud"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_unknown_kid_is_rejected_even_if_other_keys_match(rsa_key):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    document = {"keys": [_jwk_rsa(rsa_key), _jwk_rsa(other, kid="rsa-2")]}
    token = _sign(_claims(), "RS256", other, kid="rotated")
    with pytest.raises(OIDCError, match="kid"):
        verify_jwt(token, document, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_missing_kid_tries_all_compatible_keys(rsa_key):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    document = {"keys": [_jwk_rsa(rsa_key), _jwk_rsa(other, kid="rsa-2")]}
    token = _sign(_claims(), "RS256", other, kid=None)
    assert verify_jwt(token, document, issuer=ISSUER, audience=AUDIENCE, now=NOW)["sub"]


def test_jwks_accepts_bare_key_list(rsa_key):
    token = _sign(_claims(), "RS256", rsa_key)
    assert verify_jwt(token, [_jwk_rsa(rsa_key)], issuer=ISSUER,
                      audience=AUDIENCE, now=NOW)["sub"]


def test_jwks_ignores_encryption_only_keys(rsa_key):
    # use=enc 的公鑰只能加密，不能拿來驗簽名；即使 kid 對得上也要拒絕。
    encryption_key = _jwk_rsa(rsa_key, kid="enc-1")
    encryption_key["use"] = "enc"
    token = _sign(_claims(), "RS256", rsa_key, kid="enc-1")
    with pytest.raises(OIDCError, match="kid"):
        verify_jwt(token, {"keys": [encryption_key]}, issuer=ISSUER,
                   audience=AUDIENCE, now=NOW)


def test_verify_jwt_rejects_bad_jwks_shape(rsa_key):
    token = _sign(_claims(), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="JWKS"):
        verify_jwt(token, None, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_naive_now_is_treated_as_utc(rsa_key, jwks):
    token = _sign(_claims(), "RS256", rsa_key)
    naive = NOW.replace(tzinfo=None)
    assert verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE,
                      now=naive)["sub"]


@pytest.mark.parametrize("token", [
    "only-one-segment",
    "two.segments",
    "four.parts.here.extra",
    "!!!.###.___",
    "e30.e30.",  # 空簽名
])
def test_malformed_tokens_are_rejected(token, jwks):
    with pytest.raises(OIDCError):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_non_json_header_is_rejected(jwks):
    token = f"{_b64(b'not-json')}.{_b64(b'{}')}.{_b64(b'x')}"
    with pytest.raises(OIDCError, match="JSON"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_non_ascii_claims_segment_is_rejected(jwks):
    # 非 ASCII 段落不能讓 signing_input.encode("ascii") 拋 UnicodeEncodeError
    # （那是 500，不是 401）；必須在解碼階段成為 OIDCError。
    header = _b64(json.dumps({"alg": "RS256", "kid": "rsa-1"}).encode())
    token = f"{header}.é.{_b64(b'x')}"
    with pytest.raises(OIDCError, match="base64url"):
        verify_jwt(token, jwks, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_rs256_rejects_small_rsa_modulus():
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    token = _sign(_claims(), "RS256", weak, kid="weak-1")
    with pytest.raises(OIDCError, match="簽名"):
        verify_jwt(token, {"keys": [_jwk_rsa(weak, kid="weak-1")]}, issuer=ISSUER,
                   audience=AUDIENCE, now=NOW)


# ---------------------------------------------------------------------------
# verify_jwt：ES256（JOSE r||s）與 HS256（僅測試用途）
# ---------------------------------------------------------------------------

def test_es256_verifies_jose_r_s_signature(ec_key):
    document = {"keys": [_jwk_ec(ec_key)]}
    token = _sign(_claims(), "ES256", ec_key, kid="ec-1")
    claims = verify_jwt(token, document, issuer=ISSUER, audience=AUDIENCE,
                        nonce="nonce-1", now=NOW)
    assert claims["sub"] == "user-1"


def test_es256_rejects_tampered_signature(ec_key):
    document = {"keys": [_jwk_ec(ec_key)]}
    token = _tamper_signature(_sign(_claims(), "ES256", ec_key, kid="ec-1"))
    with pytest.raises(OIDCError, match="簽名"):
        verify_jwt(token, document, issuer=ISSUER, audience=AUDIENCE, now=NOW)


def test_es256_rejects_rsa_key_material(rsa_key):
    # 演算法混淆：header 謊稱 ES256，實際是 RSA 簽名；JWKS 只有 RSA 公鑰，
    # 不得把 RSA 公鑰當 EC 金鑰使用。
    token = _sign(_claims(), "RS256", rsa_key,
                  header={"alg": "ES256", "kid": "rsa-1"})
    with pytest.raises(OIDCError):
        verify_jwt(token, {"keys": [_jwk_rsa(rsa_key)]}, issuer=ISSUER,
                   audience=AUDIENCE, now=NOW)


def test_hs256_allowed_only_with_flag_and_correct_key():
    key = CLIENT_SECRET.encode()
    token = _sign(_claims(), "HS256", key, kid=None)
    claims = verify_jwt(token, {"keys": []}, issuer=ISSUER, audience=AUDIENCE,
                        nonce="nonce-1", now=NOW, allow_hs256=True, hs256_key=key)
    assert claims["sub"] == "user-1"


def test_hs256_is_rejected_when_flag_disabled():
    key = CLIENT_SECRET.encode()
    token = _sign(_claims(), "HS256", key, kid=None)
    with pytest.raises(OIDCError, match="算法"):
        verify_jwt(token, {"keys": []}, issuer=ISSUER, audience=AUDIENCE,
                   now=NOW, allow_hs256=False, hs256_key=key)


def test_hs256_wrong_key_is_rejected():
    token = _sign(_claims(), "HS256", CLIENT_SECRET.encode(), kid=None)
    with pytest.raises(OIDCError, match="簽名"):
        verify_jwt(token, {"keys": []}, issuer=ISSUER, audience=AUDIENCE, now=NOW,
                   allow_hs256=True, hs256_key=b"wrong-secret")


def test_hs256_requires_key_even_when_allowed():
    token = _sign(_claims(), "HS256", CLIENT_SECRET.encode(), kid=None)
    with pytest.raises(OIDCError, match="HS256"):
        verify_jwt(token, {"keys": []}, issuer=ISSUER, audience=AUDIENCE, now=NOW,
                   allow_hs256=True, hs256_key=None)


# ---------------------------------------------------------------------------
# OIDCClient：discovery、授權 URL、token 交換
# ---------------------------------------------------------------------------

def test_discover_caches_metadata(make_client, idp):
    client = make_client(transport=idp.transport)
    first = client.discover()
    second = client.discover()
    assert first["token_endpoint"] == ISSUER + "/token"
    assert first["jwks_uri"] == ISSUER + "/jwks"
    assert second == first
    assert idp.discovery_hits == 1


def test_discover_rejects_issuer_mismatch(make_client, idp):
    idp.metadata = _metadata(issuer="https://evil.example")
    client = make_client(transport=idp.transport)
    with pytest.raises(OIDCError, match="issuer"):
        client.discover()
    assert idp.discovery_hits == 1


def test_discover_tolerates_issuer_trailing_slash(make_client, idp):
    # 配置端已去尾斜線；IdP 若宣告帶斜線的同一 issuer，不應誤判為不同機構。
    idp.metadata = _metadata(issuer=ISSUER + "/")
    client = make_client(transport=idp.transport)
    assert client.discover()["issuer"] == ISSUER + "/"


def test_discover_rejects_plaintext_remote_endpoint(make_client, idp):
    idp.metadata = _metadata(token_endpoint="http://idp.example/token")
    client = make_client(transport=idp.transport)
    with pytest.raises(OIDCError, match="https"):
        client.discover()


def test_discover_allows_loopback_http_endpoints(make_client, idp):
    base = "http://127.0.0.1:9000"
    idp.metadata = _metadata(issuer=base,
                             authorization_endpoint=base + "/authorize",
                             token_endpoint=base + "/token",
                             jwks_uri=base + "/jwks")
    client = make_client(transport=idp.transport, config=_config(issuer=base))
    assert client.discover()["jwks_uri"] == base + "/jwks"


def test_verify_id_token_uses_advertised_issuer_with_trailing_slash(make_client, idp,
                                                                    rsa_key):
    # 配置的 issuer 去斜線只用於組 URL；iss 比對用 discovery 宣告的原值。
    idp.metadata = _metadata(issuer=ISSUER + "/")
    idp.id_token = _sign(_claims(iss=ISSUER + "/"), "RS256", rsa_key)
    client = make_client(transport=idp.transport)
    claims = client.verify_id_token(idp.id_token, nonce="nonce-1")
    assert claims["iss"] == ISSUER + "/"


def test_discover_requires_all_endpoints(make_client, idp):
    idp.metadata = _metadata()
    del idp.metadata["jwks_uri"]
    client = make_client(transport=idp.transport)
    with pytest.raises(OIDCError, match="discovery"):
        client.discover()


def test_discover_non_200_is_an_error(make_client):
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    client = make_client(transport=transport)
    with pytest.raises(OIDCError, match="503"):
        client.discover()


def test_discovery_network_failure_is_wrapped(make_client):
    def boom(request):
        raise httpx.ConnectError("boom", request=request)

    client = make_client(transport=httpx.MockTransport(boom))
    with pytest.raises(OIDCError, match="連線"):
        client.discover()


def test_discover_rejects_non_json_and_non_object(make_client):
    for body in ("not json at all", "[]"):
        transport = httpx.MockTransport(
            lambda request, body=body: httpx.Response(200, text=body))
        client = make_client(transport=transport)
        with pytest.raises(OIDCError, match="JSON"):
            client.discover()


def test_authorization_url_contains_required_parameters(make_client, idp):
    client = make_client(transport=idp.transport)
    verifier, challenge = pkce_pair()
    url = client.authorization_url("state-1", "nonce-1", verifier)
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "idp.example"
    assert parsed.path == "/authorize"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["scope"] == ["openid profile email"]
    assert query["state"] == ["state-1"]
    assert query["nonce"] == ["nonce-1"]
    assert query["code_challenge"] == [challenge]
    assert query["code_challenge_method"] == ["S256"]
    assert "code_verifier" not in query  # verifier 只留在服務端
    assert idp.discovery_hits == 1


def test_exchange_posts_form_with_basic_auth_and_verifies_nonce(make_client, idp, rsa_key):
    idp.id_token = _sign(_claims(), "RS256", rsa_key)
    client = make_client(transport=idp.transport)
    verifier, _ = pkce_pair()
    claims = client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")

    assert claims["sub"] == "user-1"
    assert len(idp.token_requests) == 1
    request = idp.token_requests[0]
    assert request.method == "POST"
    assert str(request.url) == ISSUER + "/token"
    form = urllib.parse.parse_qs(request.content.decode("utf-8"))
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["code-1"]
    assert form["redirect_uri"] == [REDIRECT_URI]
    assert "client_id" not in form  # 有 Basic 時不重複放進表單
    assert form["code_verifier"] == [verifier]
    assert "client_secret" not in form  # 密鑰只走 Basic
    header = request.headers["authorization"]
    assert header.startswith("Basic ")
    decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
    assert decoded == f"{CLIENT_ID}:{CLIENT_SECRET}"


def test_exchange_basic_auth_urlencodes_credentials(make_client, idp):
    # RFC 6749 §2.3.1：id／secret 先做表單編碼再 Base64；含 +/= 的密鑰不能直接拼接。
    secret = "p@ss+word/="
    client = make_client(transport=idp.transport, config=_config(client_secret=secret))
    verifier, _ = pkce_pair()
    client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")
    request = idp.token_requests[0]
    header = request.headers["authorization"]
    decoded = base64.b64decode(header.split(" ", 1)[1]).decode("ascii")
    assert decoded == CLIENT_ID + ":p%40ss%2Bword%2F%3D"


def test_exchange_without_secret_sends_no_authorization_header(make_client, idp):
    client = make_client(transport=idp.transport, config=_config(client_secret=""))
    verifier, _ = pkce_pair()
    client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")
    request = idp.token_requests[0]
    assert "authorization" not in request.headers
    form = urllib.parse.parse_qs(request.content.decode("utf-8"))
    assert form["client_id"] == [CLIENT_ID]  # 公開客戶端只能靠表單識別


def test_exchange_rejects_nonce_mismatch(make_client, idp, rsa_key):
    idp.id_token = _sign(_claims(nonce="another-nonce"), "RS256", rsa_key)
    client = make_client(transport=idp.transport)
    verifier, _ = pkce_pair()
    with pytest.raises(OIDCError, match="nonce"):
        client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")


def test_exchange_non_200_does_not_leak_body(make_client, idp):
    idp.token_status = 400
    idp.token_body = {"error": "invalid_grant",
                      "error_description": CLIENT_SECRET + "-must-not-leak"}
    client = make_client(transport=idp.transport)
    verifier, _ = pkce_pair()
    with pytest.raises(OIDCError, match="400") as excinfo:
        client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")
    assert CLIENT_SECRET not in str(excinfo.value)


def test_exchange_requires_id_token(make_client, idp):
    idp.token_body = {"access_token": "at-1", "token_type": "Bearer"}
    client = make_client(transport=idp.transport)
    verifier, _ = pkce_pair()
    with pytest.raises(OIDCError, match="id_token"):
        client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")


def test_exchange_rejects_non_json_response(make_client, idp):
    idp.token_raw = "<html>not json</html>"
    client = make_client(transport=idp.transport)
    verifier, _ = pkce_pair()
    with pytest.raises(OIDCError, match="JSON"):
        client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")


def test_exchange_does_not_follow_redirects(make_client, idp):
    def redirect(request):
        return httpx.Response(302, headers={"location": ISSUER + "/token-2"})

    idp.token_handler = redirect
    client = make_client(transport=idp.transport)
    verifier, _ = pkce_pair()
    with pytest.raises(OIDCError, match="302"):
        client.exchange("code-1", verifier, nonce="nonce-1", state="state-1")


def test_flow_helpers_reject_empty_arguments(make_client, idp):
    client = make_client(transport=idp.transport)
    verifier, _ = pkce_pair()
    with pytest.raises(ValueError):
        client.authorization_url("", "nonce-1", verifier)
    with pytest.raises(ValueError):
        client.authorization_url("state-1", "", verifier)
    with pytest.raises(ValueError):
        client.authorization_url("state-1", "nonce-1", "")
    with pytest.raises(ValueError):
        client.exchange("", verifier, nonce="nonce-1", state="state-1")
    with pytest.raises(ValueError):
        client.exchange("code-1", "", nonce="nonce-1", state="state-1")
    with pytest.raises(ValueError):
        client.exchange("code-1", verifier, nonce="", state="state-1")
    with pytest.raises(ValueError):
        client.exchange("code-1", verifier, nonce="nonce-1", state="")


# ---------------------------------------------------------------------------
# OIDCClient：JWKS 快取與 kid 輪換
# ---------------------------------------------------------------------------

def test_jwks_is_cached_and_force_refreshes(make_client, idp):
    client = make_client(transport=idp.transport)
    first = client.jwks()
    second = client.jwks()
    assert first["keys"][0]["kid"] == "rsa-1"
    assert second == first
    assert idp.jwks_hits == 1
    client.jwks(force=True)
    assert idp.jwks_hits == 2


def test_jwks_requires_non_empty_key_list(make_client, idp):
    for document in ({"keys": []}, {"keys": "not-a-list"}):
        idp.jwks_document = document
        client = make_client(transport=idp.transport)
        with pytest.raises(OIDCError, match="JWKS"):
            client.jwks()


def test_jwks_cache_expires_after_one_hour(make_client, idp):
    moments = [NOW]
    client = make_client(transport=idp.transport, clock=lambda: moments[0])
    client.jwks()
    assert idp.jwks_hits == 1
    moments[0] = NOW + timedelta(minutes=59)
    client.jwks()
    assert idp.jwks_hits == 1
    moments[0] = NOW + timedelta(hours=1, seconds=1)
    client.jwks()
    assert idp.jwks_hits == 2


def test_unknown_kid_refreshes_jwks_once_then_fails(make_client, idp, rsa_key):
    client = make_client(transport=idp.transport)
    token = _sign(_claims(), "RS256", rsa_key, kid="rotated")
    with pytest.raises(OIDCError, match="kid"):
        client.verify_id_token(token, nonce="nonce-1")
    assert idp.jwks_hits == 2  # 快取一次 + 輪換重取一次
    assert idp.discovery_hits == 1


def test_rotated_kid_verifies_after_one_refresh(make_client, idp, rsa_key):
    # 先快取舊 JWKS，再讓 IdP 以新 kid 簽 token；重取一次後應驗證成功。
    client = make_client(transport=idp.transport)
    client.jwks()
    assert idp.jwks_hits == 1
    rotated = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    idp.jwks_document = {"keys": [_jwk_rsa(rsa_key), _jwk_rsa(rotated, kid="rsa-2")]}
    token = _sign(_claims(), "RS256", rotated, kid="rsa-2")
    claims = client.verify_id_token(token, nonce="nonce-1")
    assert claims["sub"] == "user-1"
    assert idp.jwks_hits == 2
    assert idp.discovery_hits == 1


def test_known_kid_with_expired_token_does_not_refresh(make_client, idp, rsa_key):
    client = make_client(transport=idp.transport)
    token = _sign(_claims(exp=_ts(NOW) - 300), "RS256", rsa_key)
    with pytest.raises(OIDCError, match="exp"):
        client.verify_id_token(token, nonce="nonce-1")
    assert idp.jwks_hits == 1


def test_verify_id_token_rejects_malformed_token_without_refresh(make_client, idp):
    client = make_client(transport=idp.transport)
    with pytest.raises(OIDCError, match="JWT"):
        client.verify_id_token("not-a-jwt", nonce="nonce-1")
    assert idp.jwks_hits == 1


def test_client_hs256_path_skips_jwks_and_uses_client_secret(make_client, idp):
    client = make_client(transport=idp.transport, config=_config(allow_hs256=True))
    token = _sign(_claims(), "HS256", CLIENT_SECRET.encode(), kid=None)
    claims = client.verify_id_token(token, nonce="nonce-1")
    assert claims["sub"] == "user-1"
    assert idp.jwks_hits == 0  # HS256 用客戶端密鑰，不應白拿 JWKS


def test_verify_id_token_requires_sub(make_client, idp, rsa_key):
    claims = _claims()
    del claims["sub"]
    idp.id_token = _sign(claims, "RS256", rsa_key)
    client = make_client(transport=idp.transport)
    with pytest.raises(OIDCError, match="sub"):
        client.verify_id_token(idp.id_token, nonce="nonce-1")
