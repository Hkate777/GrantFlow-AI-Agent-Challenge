"""OIDC 授權碼流程與 JWT 驗簽（不引入額外 JWT 依賴）。

企業信任階段要回答「誰能登入」，第一步是把登入交給機構的 IdP（規格 §4.1）。
本模組只做協議與驗簽：身份關聯、Cookie 會話與授權決策分別在 ``auth``／
``session``／``access``，這裡不重複實作安全規則。

- :class:`OIDCConfig`：issuer／client_id／redirect_uri 必填；issuer 去尾斜線
  只用於組 discovery／JWKS URL，``iss`` 比對用 discovery 宣告的原值（可帶斜線）；
- :func:`pkce_pair`／:func:`new_state`：RFC 7636 S256 與 32 字節隨機 state；
- :class:`OIDCClient`：discovery（快取）、JWKS（1 小時快取、``kid`` 輪換重取
  一次）、授權 URL、授權碼換 token；
- :func:`verify_jwt`：純函數，接受 compact JWS 與 JWKS，驗簽後逐項校驗聲明。

**算法白名單**：只接受 ``RS256``（RSA PKCS#1 v1.5 + SHA-256）與 ``ES256``
（ECDSA P-256 + SHA-256，JOSE 的 r||s 簽名轉 DER 再驗）；``HS256`` 只在呼叫方
明確傳入 ``allow_hs256=True`` 且提供 ``hs256_key`` 時可用，供測試或私有部署，
正式 OIDC 不應開啟。``alg=none`` 與任何其他算法一律拒絕——信任 header 的 ``alg``
是最常見的 JWT 驗簽漏洞。

**為何不用 PyJWT**：專案沒有 PyJWT，但 ``cryptography`` 已在 requirements 宣告；
自行驗簽的風險由「嚴格白名單 + 生成密鑰的負例測試」承擔（規格 §12）。
本模組只證明協議與簽名，不證明特定機構（Entra／Keycloak）的配置。

**TLS 邊界**：issuer 與 discovery 宣告的授權／token／JWKS 端點必須是 ``https``；
只有 ``localhost``／``127.0.0.0/8``／``::1`` 的 ``http`` 例外（本機 demo 與假 IdP），
不對任意內網 http 放行。RSA 密鑰要求 ≥ 2048 位。

**憑據邊界**：本模組不寫日誌；例外訊息只帶狀態碼與固定說明，絕不含 token、
客戶端密鑰或 IdP 回應正文。``state`` 由呼叫方（app 的簽名 Cookie）核對；
``exchange`` 只確認它有值，避免「有授權碼但沒有 state」的半套流程。

時鐘可注入（``clock`` 回傳 UTC ``datetime``）；聲明時間以 ``now`` 參數為準，
預設 60 秒偏差容忍，故測試可完全不依賴真實時鐘。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import math
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

# 非對稱算法（需要 JWKS）／全部允許的算法。HS256 不在前者，因為它的密鑰是
# 客戶端密鑰而非 JWKS 中的公鑰。
_ASYMMETRIC_ALGORITHMS = ("RS256", "ES256")
_SUPPORTED_ALGORITHMS = ("RS256", "ES256", "HS256")
_JWKS_TTL = timedelta(hours=1)
_HTTP_TIMEOUT = 10
_DISCOVERY_PATH = "/.well-known/openid-configuration"


class OIDCError(Exception):
    """OIDC 協議、簽名或聲明校驗失敗；訊息不含任何憑據。"""


def _is_loopback_host(host: str | None) -> bool:
    """``localhost``／``127.0.0.0/8``／``::1`` 等本機迴環位址。"""
    if not host:
        return False
    host = host.strip("[]").casefold()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _insecure_url(value: str) -> bool:
    """URL 不是 https，且不是本機迴環 http 時回傳 True。

    OIDC 的 issuer 與端點都傳遞或接收憑據；正式部署必須 TLS。本機 demo 與
    假 IdP 使用 ``127.0.0.1``／``localhost`` 的 http 是唯一例外，且只認迴環位址，
    不接受任意內網 http。
    """
    try:
        parts = urlsplit(value)
    except ValueError:
        return True
    if parts.scheme == "https" and parts.hostname:
        return False
    return not (parts.scheme == "http" and _is_loopback_host(parts.hostname))


@dataclass(frozen=True)
class OIDCConfig:
    """OIDC 客戶端配置。

    欄位順序沿用規格（``client_secret`` 在 ``redirect_uri`` 之前）。Python 的
    dataclass 不允許「有預設值的欄位」排在「必填欄位」前，故 ``redirect_uri``
    以空字串作佔位，並在 ``__post_init__`` 視同必填——缺少即 ``ValueError``，
    不會帶著半套配置進入流程。

    ``issuer`` 只為「組 URL」而去尾斜線；``iss`` 聲明的比對用 discovery 宣告的
    原值（見 :meth:`OIDCClient.verify_id_token`），避免把尾斜線差異誤判成不同機構。
    """

    issuer: str
    client_id: str
    client_secret: str = ""
    redirect_uri: str = ""
    scopes: str = "openid profile email"
    allow_hs256: bool = False

    def __post_init__(self) -> None:
        for name in ("issuer", "client_id", "redirect_uri"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"OIDCConfig.{name} 不可為空。")
        # issuer 的尾斜線會讓 ``{issuer}/.well-known/...`` 出現雙斜線；統一去掉。
        issuer = self.issuer.strip().rstrip("/")
        if not issuer:
            raise ValueError("OIDCConfig.issuer 不可為空。")
        if _insecure_url(issuer):
            raise ValueError(
                "OIDCConfig.issuer 必須使用 https（僅本機迴環允許 http）。")
        object.__setattr__(self, "issuer", issuer)


def pkce_pair() -> tuple[str, str]:
    """生成 RFC 7636 S256 的 ``(verifier, challenge)``。

    verifier 為 48 字節隨機（約 64 個 URL-safe 字元，落在 43–128 的規範區間），
    challenge 是 verifier 的 SHA-256 再 base64url（無 padding）。
    """
    verifier = secrets.token_urlsafe(48)
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def new_state() -> str:
    """32 字節隨機 state（base64url，約 43 字元）；一次性，用後即棄。"""
    return secrets.token_urlsafe(32)


def verify_jwt(token: str, jwks, *, issuer: str, audience: str, nonce: str | None = None,
               now: datetime | None = None, leeway: int = 60, allow_hs256: bool = False,
               hs256_key: bytes | str | None = None) -> dict:
    """驗證 compact JWS 的簽名與 ID Token 聲明，回傳聲明字典。

    只接受三段式 compact JWS。``RS256``／``ES256`` 用 ``jwks``（``{"keys": [...]}``
    或密鑰列表）；``HS256`` 只用 ``hs256_key``，且必須 ``allow_hs256=True``。
    ``kid`` 存在時只嘗試同 ``kid`` 的相容密鑰；沒有 ``kid`` 時嘗試全部相容密鑰。

    聲明校驗：``iss`` 必須等於 ``issuer``；``aud``（字串或清單）必須包含
    ``audience``；``exp`` 必填且須大於 ``now - leeway``；``nbf`` 與 ``iat``
    存在時不得超前 ``now + leeway``；``nonce`` 有給定期間必須完全相同。
    驗簽先於聲明，避免在未驗證的載荷上做任何信任判斷。

    失敗一律 :class:`OIDCError`（參數用法錯誤為 ``ValueError``）；訊息不含
    token、密鑰或簽名內容。
    """
    if not isinstance(issuer, str) or not issuer:
        raise ValueError("issuer 不可為空。")
    if not isinstance(audience, str) or not audience:
        raise ValueError("audience 不可為空。")
    if (isinstance(leeway, bool) or not isinstance(leeway, (int, float))
            or not math.isfinite(leeway) or leeway < 0):
        raise ValueError("leeway 必須是非負數。")
    if nonce is not None and not isinstance(nonce, str):
        raise ValueError("nonce 必須是字串或 None。")

    header_segment, claims_segment, signature_segment = _split_jws(token)
    header = _decode_object(header_segment)

    algorithm = header.get("alg")
    if algorithm not in _SUPPORTED_ALGORITHMS:
        raise OIDCError("不支援的 JWT 簽名算法。")
    if algorithm == "HS256" and not allow_hs256:
        raise OIDCError("不允許使用 HS256 簽名算法。")
    if not signature_segment:
        raise OIDCError("JWT 缺少簽名。")

    # 先解碼 claims 段落：任何非 ASCII／非 base64 字元都在這裡變成 OIDCError，
    # 不會讓 signing_input 的 ASCII 編碼拋出 UnicodeEncodeError（會洩漏 500）。
    claims = _decode_object(claims_segment)
    signing_input = f"{header_segment}.{claims_segment}".encode("ascii")
    signature = _b64url_decode(signature_segment)

    if algorithm == "HS256":
        if isinstance(hs256_key, str):
            key_bytes = hs256_key.encode("utf-8")
        elif isinstance(hs256_key, (bytes, bytearray)):
            key_bytes = bytes(hs256_key)
        elif hs256_key is None:
            raise OIDCError("缺少 HS256 驗簽密鑰。")
        else:
            raise ValueError("hs256_key 必須是字串或 bytes。")
        if not key_bytes:
            raise OIDCError("缺少 HS256 驗簽密鑰。")
        expected = hmac.new(key_bytes, signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, signature):
            raise OIDCError("JWT 簽名驗證失敗。")
    else:
        keys = _jwks_keys(jwks)
        candidates = [key for key in keys if _compatible_key(key, algorithm)]
        kid = header.get("kid")
        if isinstance(kid, str) and kid:
            candidates = [key for key in candidates if key.get("kid") == kid]
        if not candidates:
            raise OIDCError("JWKS 找不到 kid 對應的密鑰。" if kid
                            else "JWKS 沒有可用的密鑰。")
        if not any(_verify_asymmetric(signature, signing_input, key, algorithm)
                   for key in candidates):
            raise OIDCError("JWT 簽名驗證失敗。")

    _validate_claims(claims, issuer=issuer, audience=audience, nonce=nonce,
                     now=now, leeway=leeway)

    return claims


class OIDCClient:
    """OIDC 授權碼流程客戶端；HTTP 與時鐘可注入（測試用 ``MockTransport``）。

    ``http`` 由呼叫方提供時本類不負責關閉；未提供則自行建立（正式執行路徑）。
    discovery 永久快取（同一 issuer 的文件不會變），JWKS 只快取 1 小時——
    ``kid`` 會輪換，過久的快取會讓合法的登入失敗。
    """

    def __init__(self, config: OIDCConfig, http: httpx.Client | None = None, clock=None):
        if not isinstance(config, OIDCConfig):
            raise TypeError("config 必須是 OIDCConfig。")
        self.config = config
        self._http = http if http is not None else httpx.Client()
        self._clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))
        self._metadata: dict | None = None
        self._jwks_document: dict | None = None
        self._jwks_fetched_at: datetime | None = None

    def discover(self) -> dict:
        """取得並快取 OIDC discovery 文件；issuer 必須與配置一致。

        IdP 宣告的 issuer 若只是尾斜線之差，視為同一機構（配置端已去斜線）；
        任何其他差異都拒絕，避免把 token 端點指向別的機構。
        """
        if self._metadata is not None:
            return dict(self._metadata)
        response = self._request("GET", self.config.issuer + _DISCOVERY_PATH)
        if response.status_code != 200:
            raise OIDCError(f"OIDC discovery 失敗（HTTP {response.status_code}）。")
        document = _json_object(response, context="OIDC discovery ")
        advertised = document.get("issuer")
        if not isinstance(advertised, str) or advertised.rstrip("/") != self.config.issuer:
            raise OIDCError("OIDC discovery 的 issuer 與配置不符。")
        for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            value = document.get(field)
            if not isinstance(value, str) or not value.strip():
                raise OIDCError("OIDC discovery 文件缺少必要欄位。")
            if _insecure_url(value):
                raise OIDCError(
                    f"OIDC discovery 的 {field} 必須使用 https"
                    "（僅本機迴環允許 http）。")
        self._metadata = document
        return dict(document)

    def jwks(self, force: bool = False) -> dict:
        """取得 JWKS（預設快取 1 小時）；``force=True`` 立即重取。

        回傳完整 JWKS 文件（``{"keys": [...]}``），供 :func:`verify_jwt` 直接使用。
        空清單或格式錯誤視為失敗，不用空 JWKS 把驗簽「通過」。
        """
        if (not force and self._jwks_document is not None
                and self._jwks_fetched_at is not None
                and self._now() - self._jwks_fetched_at < _JWKS_TTL):
            return dict(self._jwks_document)
        metadata = self.discover()
        response = self._request("GET", metadata["jwks_uri"])
        if response.status_code != 200:
            raise OIDCError(f"取得 JWKS 失敗（HTTP {response.status_code}）。")
        document = _json_object(response, context="JWKS ")
        keys = document.get("keys")
        if not isinstance(keys, list) or not keys or not all(
                isinstance(key, dict) for key in keys):
            raise OIDCError("JWKS 缺少可用的密鑰。")
        self._jwks_document = document
        self._jwks_fetched_at = self._now()
        return dict(document)

    def authorization_url(self, state: str, nonce: str, code_verifier: str) -> str:
        """組出授權端點 URL；verifier 只以 S256 challenge 出現，絕不入 URL。"""
        for name, value in (("state", state), ("nonce", nonce),
                            ("code_verifier", code_verifier)):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} 不可為空。")
        challenge = _b64url(hashlib.sha256(code_verifier.encode("utf-8")).digest())
        metadata = self.discover()
        endpoint = metadata["authorization_endpoint"]
        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "scope": self.config.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        separator = "&" if "?" in endpoint else "?"
        return endpoint + separator + urlencode(params, quote_via=quote)

    def exchange(self, code: str, code_verifier: str, *, nonce: str, state: str) -> dict:
        """以授權碼換 token，驗完 ID Token 後回傳其聲明。

        ``access_token`` 等原始 token 回應不外流：本階段只用 ID Token 關聯賬號
        （規格 §4.1），保留原始回應只會擴大憑據暴露面。``state`` 由回調層與
        簽名 Cookie 比對；此處只確認流程沒有缺值。非 200 的正文不進例外訊息，
        因為 IdP 的錯誤描述常含授權碼或內部細節。
        """
        if not isinstance(code, str) or not code:
            raise ValueError("授權碼不可為空。")
        if not isinstance(code_verifier, str) or not code_verifier:
            raise ValueError("code_verifier 不可為空。")
        if not isinstance(nonce, str) or not nonce:
            raise ValueError("nonce 不可為空。")
        if not isinstance(state, str) or not state:
            raise ValueError("state 不可為空。")
        metadata = self.discover()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.config.redirect_uri,
            "code_verifier": code_verifier,
        }
        headers = None
        if self.config.client_secret:
            # 有 secret 時走 HTTP Basic，client_id 不再重複放進表單。
            headers = {"Authorization": _basic_authorization(
                self.config.client_id, self.config.client_secret)}
        else:
            form["client_id"] = self.config.client_id
        response = self._request("POST", metadata["token_endpoint"], data=form,
                                 headers=headers)
        if response.status_code != 200:
            raise OIDCError(f"換取 token 失敗（HTTP {response.status_code}）。")
        payload = _json_object(response, context="token 端點")
        id_token = payload.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise OIDCError("token 端點回應缺少 id_token。")
        return self.verify_id_token(id_token, nonce=nonce)

    def verify_id_token(self, token: str, *, nonce: str) -> dict:
        """以快取 JWKS 驗證 ID Token；``kid`` 未知時重取一次 JWKS。

        IdP 輪換簽名密鑰時，新 token 的 ``kid`` 不在快取中；重取一次即可，
        不在簽名或聲明失敗時盲目重取（那會把每個壞 token 變成兩次 HTTP）。
        ``sub`` 必填（規格 §4.1），供上層關聯預配賬號。

        ``iss`` 用 **discovery 宣告的原值**比對（可帶尾斜線），配置端去斜線只用
        於組 URL；否則 Entra v1／ADFS／Auth0／B2C 這類 canonical issuer 以 ``/``
        結尾的 IdP 會永遠驗不過，且沒有逃生門。
        """
        metadata = self.discover()
        header = _header_or_none(token)
        algorithm = header.get("alg") if header is not None else None
        if self.config.allow_hs256 and algorithm == "HS256":
            # 測試／私有部署的 HS256 用客戶端密鑰，不需要 JWKS。
            document: dict = {"keys": []}
        else:
            document = self.jwks()
            if algorithm in _ASYMMETRIC_ALGORITHMS:
                kid = header.get("kid")
                known = {key.get("kid") for key in _jwks_keys(document)}
                if isinstance(kid, str) and kid and kid not in known:
                    document = self.jwks(force=True)
        claims = verify_jwt(
            token, document,
            issuer=metadata["issuer"],
            audience=self.config.client_id,
            nonce=nonce,
            now=self._now(),
            allow_hs256=self.config.allow_hs256,
            hs256_key=self.config.client_secret or None,
        )
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise OIDCError("ID Token 缺少 sub。")
        return claims

    # -- 內部 ---------------------------------------------------------------

    def _now(self) -> datetime:
        return _as_utc(self._clock())

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return self._http.request(method, url, timeout=_HTTP_TIMEOUT,
                                      follow_redirects=False, **kwargs)
        except httpx.HTTPError as exc:
            raise OIDCError("無法連線至身分提供者。") from exc


# ---------------------------------------------------------------------------
# 內部工具：base64url、JWT 解析、JWKS 與聲明校驗
# ---------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment:
        raise OIDCError("JWT 段落不是合法的 base64url。")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        # validate=True：拒絕非字母表字元，不用 Python 預設的寬鬆解碼。
        return base64.b64decode(padded, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise OIDCError("JWT 段落不是合法的 base64url。") from exc


def _basic_authorization(client_id: str, client_secret: str) -> str:
    """RFC 6749 §2.3.1 的 Basic 憑據：先做表單編碼，再 Base64。

    ``httpx`` 的 ``auth=(id, secret)`` 直接拼接原字串；當密鑰含 ``+``／``=``／
    ``/``／非 ASCII 時會與 IdP 解碼結果不一致，故自行編碼。
    """
    credential = f"{quote(client_id, safe='')}:{quote(client_secret, safe='')}"
    return "Basic " + base64.b64encode(credential.encode("ascii")).decode("ascii")


def _as_utc(moment: datetime) -> datetime:
    """時鐘回傳的 naive datetime 視為 UTC；有 tz 則換算成 UTC。"""
    if not isinstance(moment, datetime):
        raise TypeError("時鐘必須回傳 datetime。")
    if moment.tzinfo is None or moment.utcoffset() is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _split_jws(token: str) -> tuple[str, str, str]:
    if not isinstance(token, str):
        raise OIDCError("JWT 必須是字串。")
    parts = token.split(".")
    if len(parts) != 3:
        raise OIDCError("JWT 必須是 compact JWS（三段）。")
    header_segment, claims_segment, signature_segment = parts
    if not header_segment or not claims_segment:
        raise OIDCError("JWT 標頭或載荷為空。")
    return header_segment, claims_segment, signature_segment


def _decode_object(segment: str) -> dict:
    raw = _b64url_decode(segment)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OIDCError("JWT 標頭或載荷不是合法的 JSON。") from exc
    if not isinstance(value, dict):
        raise OIDCError("JWT 標頭或載荷不是合法的 JSON。")
    return value


def _header_or_none(token: str) -> dict | None:
    """解析標頭供「是否需要重取 JWKS」判斷；壞 token 交由 verify_jwt 報錯。"""
    try:
        header_segment, _, _ = _split_jws(token)
        return _decode_object(header_segment)
    except OIDCError:
        return None


def _json_object(response: httpx.Response, *, context: str) -> dict:
    try:
        payload = response.json()
    except ValueError as exc:
        raise OIDCError(f"{context}回應不是合法 JSON。") from exc
    if not isinstance(payload, dict):
        raise OIDCError(f"{context}回應不是 JSON 物件。")
    return payload


def _jwks_keys(jwks) -> list[dict]:
    keys = jwks.get("keys") if isinstance(jwks, dict) else jwks
    if not isinstance(keys, (list, tuple)):
        raise OIDCError("JWKS 格式不正確。")
    return [key for key in keys if isinstance(key, dict)]


def _compatible_key(key: dict, algorithm: str) -> bool:
    # 加密用途的密鑰（use=enc）不能用來驗簽名。
    if key.get("use") not in (None, "", "sig"):
        return False
    if algorithm == "RS256":
        return key.get("kty") == "RSA"
    if algorithm == "ES256":
        return key.get("kty") == "EC" and key.get("crv") == "P-256"
    return False


def _key_int(key: dict, name: str) -> int:
    value = key.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(name)
    return int.from_bytes(_b64url_decode(value), "big")


def _verify_asymmetric(signature: bytes, signing_input: bytes, key: dict,
                       algorithm: str) -> bool:
    """嘗試以單一 JWK 驗簽；任何格式／長度／簽名問題都只回 False。"""
    try:
        if algorithm == "RS256":
            public_key = rsa.RSAPublicNumbers(
                _key_int(key, "e"), _key_int(key, "n")).public_key()
            if public_key.key_size < 2048:  # 1024 位 RSA 已可被實務破解
                return False
            public_key.verify(signature, signing_input, padding.PKCS1v15(),
                              hashes.SHA256())
            return True
        if len(signature) != 64:  # JOSE 的 ES256 簽名固定為 r||s 各 32 字節
            return False
        r_value = int.from_bytes(signature[:32], "big")
        s_value = int.from_bytes(signature[32:], "big")
        public_key = ec.EllipticCurvePublicNumbers(
            _key_int(key, "x"), _key_int(key, "y"), ec.SECP256R1()).public_key()
        public_key.verify(encode_dss_signature(r_value, s_value), signing_input,
                          ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, OIDCError, TypeError, ValueError):
        return False


def _number_claim(claims: dict, name: str) -> float:
    value = claims.get(name)
    # bool 是 int 的子類；NaN／inf 會讓比較全部為 False，必須明確拒絕。
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value)):
        raise OIDCError(f"ID Token 的 {name} 必須是有限數值。")
    return float(value)


def _validate_claims(claims: dict, *, issuer: str, audience: str,
                     nonce: str | None, now: datetime | None, leeway: float) -> None:
    current = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    now_ts = current.timestamp()

    if claims.get("iss") != issuer:
        raise OIDCError("ID Token 的 iss 與預期不符。")

    aud = claims.get("aud")
    if isinstance(aud, str):
        audiences = [aud]
    elif isinstance(aud, list) and aud and all(isinstance(item, str) for item in aud):
        audiences = aud
    else:
        raise OIDCError("ID Token 的 aud 格式不正確。")
    if audience not in audiences:
        raise OIDCError("ID Token 的 aud 不包含本客戶端。")
    # 多個 aud 時 azp 必填；只要出現 azp，就必須是本客戶端（OIDC Core 3.1.3.7）。
    if "azp" in claims:
        authorized_party = claims.get("azp")
        if not isinstance(authorized_party, str) or not hmac.compare_digest(
                authorized_party.encode("utf-8"), audience.encode("utf-8")):
            raise OIDCError("ID Token 的 azp 與本客戶端不符。")
    elif len(audiences) > 1:
        raise OIDCError("ID Token 的 azp 缺失（多個 aud）。")

    expires_at = _number_claim(claims, "exp")
    if expires_at <= now_ts - leeway:
        raise OIDCError("ID Token 已過期（exp）。")
    if "nbf" in claims:
        not_before = _number_claim(claims, "nbf")
        if not_before > now_ts + leeway:
            raise OIDCError("ID Token 尚未生效（nbf）。")
    if "iat" in claims:
        issued_at = _number_claim(claims, "iat")
        if issued_at > now_ts + leeway:
            raise OIDCError("ID Token 的 iat 在未來。")
    if nonce is not None:
        claimed_nonce = claims.get("nonce")
        if not isinstance(claimed_nonce, str) or not hmac.compare_digest(
                claimed_nonce.encode("utf-8"), nonce.encode("utf-8")):
            raise OIDCError("ID Token 的 nonce 與本次請求不符。")
