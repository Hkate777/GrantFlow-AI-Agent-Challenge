"""登入地理位置與異地挑戰的共用基礎（P0 IP 留痕 / P1 郵件 OTP）。

隱私契約（與 ``privacy`` 模組一致）：
- 明文 IP / OTP / challenge token 只存在於記憶體、只參與本次判定，絕不落盤；
- 入庫一律是 ``hash_ip`` 的摘要前 16 位或 ``mask_ip`` 的網段前綴；
- 所有人類可讀的判斷（「同城／异地」）都按地點標籤，不按精確 IP——
  動態 IP 與行動網路切換會令精確比對大量誤報。

本模組只提供純函式與獨立的挑戰 stores，不碰 HTTP：端點組合由 ``app`` 負責。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import secrets
import sqlite3
import time
from pathlib import Path

HASH_PREFIX = 16
IPV4_PREFIX = 24
IPV6_PREFIX = 48
UNKNOWN_REGION = "unknown"
LOCAL_REGION = "local"
PRIVATE_REGION = "private"


def hash_ip(ip: str, salt: str) -> str:
    """sha256(salt + ip) 前 16 位；相同 salt 穩定、不同 salt 不可交叉比對。"""
    return hashlib.sha256((salt + (ip or "")).encode("utf-8")).hexdigest()[:HASH_PREFIX]


def mask_ip(ip: str) -> str:
    """只保留網段前綴：IPv4 /24、IPv6 /48；非法值回 ``unknown``。"""
    try:
        address = ipaddress.ip_address(ip)
    except (ValueError, TypeError):
        return UNKNOWN_REGION
    prefix = IPV4_PREFIX if address.version == 4 else IPV6_PREFIX
    return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))


def _geoip_region(ip: str) -> str | None:
    """可選 GeoIP：環境有 ``GRANTFLOW_GEOIP_DB``（mmdb）時才嘗試，缺失即降級。

    刻意不把 geoip 套件寫進 ``requirements.txt``：比賽作品須能離線、零額外
    依賴啟動。若能導入 ``geoip2`` 且環境指定了 DB 檔，才查城市/國家；查不到
    回 ``None`` 讓 ``region_of`` 用粗判，絕不因可選依賴缺失令登入失敗。
    """
    import os
    db = (os.environ.get("GRANTFLOW_GEOIP_DB") or "").strip()
    if not db or not Path(db).exists():
        return None
    try:
        import geoip2.database  # type: ignore
    except ImportError:
        return None
    try:
        with geoip2.database.Reader(db) as reader:
            record = reader.city(ip)
            country = (record.country.iso_code or "").strip()
            city = (record.city.names or {}).get("en", "").strip()
            if country and city:
                return f"{country}/{city}"
            return country or None
    except Exception:
        return None


def region_of(ip: str) -> dict:
    """回傳 ``{region, source}``。

    - 有 GeoIP DB 時 source="geoip"，region 為 ``國家/城市``；
    - 否則 source="coarse"，loopback=local、私網=private、公網=網段前綴；
    - 非法 IP 一律 ``unknown``（ ``is_remote`` 對 unknown 回 False，避免誤報）。
    """
    try:
        address = ipaddress.ip_address(ip)
    except (ValueError, TypeError):
        return {"region": UNKNOWN_REGION, "source": "coarse"}

    geo = _geoip_region(ip)
    if geo:
        return {"region": geo, "source": "geoip"}

    if address.is_loopback:
        region = LOCAL_REGION
    elif address.is_private or address.is_link_local:
        region = PRIVATE_REGION
    else:
        region = mask_ip(ip)
    return {"region": region, "source": "coarse"}


_KNOWN_SAFE = frozenset({UNKNOWN_REGION, LOCAL_REGION, PRIVATE_REGION, ""})

# 風險評分權重（P2）：分數只寫審計供評審展示，是否挑戰由 mode 決定（off 永不挑戰）。
RISK_REMOTE = 40
RISK_OFFHOURS = 10
RISK_BLACKLIST = 50
DEFAULT_RISK_THRESHOLD = 40
_VALID_MODES = frozenset({"off", "new_location", "always"})


def normalize_mode(value: str | None) -> str:
    """把 ``GRANTFLOW_LOGIN_VERIFY`` 正規化；非法值一律降級 ``off``（安全預設）。"""
    mode = (value or "").strip().casefold()
    return mode if mode in _VALID_MODES else "off"


def _blacklisted(ip: str) -> bool:
    """可選黑名單：``GRANTFLOW_IP_BLACKLIST`` 逗號分隔 IP/CIDR，命中 +50。"""
    import os
    raw = (os.environ.get("GRANTFLOW_IP_BLACKLIST") or "").strip()
    if not raw:
        return False
    try:
        address = ipaddress.ip_address(ip)
    except (ValueError, TypeError):
        return False
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            if address in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            continue
    return False


def decide(previous_region: str, current_region: str, mode: str, *, ip: str = "",
           hour: int | None = None, tz: str | None = None,
           threshold: int = DEFAULT_RISK_THRESHOLD) -> dict:
    """決定是否挑戰並計算風險分（P1 挑戰 + P2 評分合一）。

    - ``off``：永不挑戰（預設，保證演示流程不被驗證碼打斷）；
    - ``always``：每次都挑戰；
    - ``new_location``：僅在由已知公網標籤變成另一已知標籤時挑戰。

    風險分：異地 +40、非工作時段（22:00–06:00）+10、黑名單 +50；分數與原因
    回供上層寫入審計 detail。``hour`` 可注入以便測試；``None`` 取本地小時。
    ``tz``（IANA 時區名，如 ``Asia/Hong_Kong``）指定「非工作時段」按哪個時區
    判定（P3 加固）：伺服器在境外／UTC 時不再誤判；時區無效或系統缺 tzdata
    時安全降級為伺服器本地時間。
    """
    mode = normalize_mode(mode)
    remote = is_remote(previous_region, current_region)
    if hour is None:
        from datetime import datetime
        hour = _local_hour(datetime.now, tz)
    offhours = 22 <= hour or hour < 6
    blacklist = _blacklisted(ip)
    score = (RISK_REMOTE if remote else 0) + (RISK_OFFHOURS if offhours else 0) \
        + (RISK_BLACKLIST if blacklist else 0)
    reasons = []
    if remote:
        reasons.append("remote")
    if offhours:
        reasons.append("offhours")
    if blacklist:
        reasons.append("blacklist")
    if mode == "always":
        need = True
    elif mode == "new_location":
        need = remote
    else:
        need = False
    return {"need_challenge": need, "risk_score": score,
            "threshold": int(threshold), "reasons": reasons,
            "mode": mode, "remote": remote}


def _local_hour(now_callable, tz: str | None) -> int:
    """按指定 IANA 時區取當前小時；``tz`` 為空或無效時用伺服器本地時間。

    時區解析失敗（拼錯名、系統缺 tzdata）一律降級而不是讓登入失敗——
    offhours 只影響風險分（+10），不該有權否決登入本身。
    """
    if tz:
        try:
            from zoneinfo import ZoneInfo
            return now_callable(ZoneInfo(tz)).hour
        except Exception:
            pass
    return now_callable().hour


def is_remote(previous_region: str, current_region: str) -> bool:
    """判斷是否異地登入，兼顧「不誤報」與「不 fail-open」。

    - 當前地點無法判定（current 含 unknown/local/private/空）→ False：本地
      開發、內網與粗判不出來時不干擾登入，也不因前綴差異製造大量誤報。
    - 上次是**本機**（prev=local）或**無基線**（prev 空）→ False：本機開發
      豁免；首次登入沒有「已知地點」可比，建立基線即可。
    - 上次是**粗判私網／未知基線**（prev=private/unknown）而當前為明確公網
      → True（P2 修復 fail-open）：反向代理未開 trust_proxy 時 client_ip 取到
      私網，基線被記成 private；若一律當安全，往後從任意公網登入都不挑戰，
      new_location 二次驗證形同虛設。此情形下應把它當異地並挑戰一次。
    - 兩者皆為已知公網標籤 → 不同即異地。
    """
    prev = (previous_region or "").strip()
    cur = (current_region or "").strip()
    if cur in _KNOWN_SAFE:          # 當前地點不明：不誤報
        return False
    if prev in {LOCAL_REGION, ""}:  # 本機豁免／首次無基線：建立基線即可
        return False
    if prev in {PRIVATE_REGION, UNKNOWN_REGION}:  # 粗判基線跳公網：須挑戰
        return True
    return prev != cur


# ---------------------------------------------------------------------------
# P1：郵件 OTP 挑戰 stores（獨立表，建在同一 auth.sqlite3）
# ---------------------------------------------------------------------------

_CHALLENGES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS login_challenges (
        token_hash TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        ip_hash TEXT NOT NULL,
        region TEXT NOT NULL,
        otp_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        consumed INTEGER NOT NULL DEFAULT 0,
        last_sent_at REAL NOT NULL DEFAULT 0,
        risk_note TEXT NOT NULL DEFAULT '',
        resend_count INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS login_challenges_account ON login_challenges(account_id)",
    # 過期清理查詢（prune 的 DELETE ... WHERE expires_at<=?）走此索引，免全表掃描。
    "CREATE INDEX IF NOT EXISTS login_challenges_expires ON login_challenges(expires_at)",
)

OTP_DIGITS = 6
MAX_ATTEMPTS = 5
# 每賬號活躍挑戰上限（P3 郵件轟炸加固）：持有效口令的攻擊者換 IP 反覆觸發
# 異地登入，可無限給目標郵箱刷驗證碼郵件。達上限時 ``create`` 拋
# ``ChallengeError("limit")``，端點層拒絕並記 challenge_limit_hit 審計。
MAX_ACTIVE_PER_ACCOUNT = 3
# P2 加固：單一挑戰最多重發次數（連同首次共 4 封），以及單一賬號在時間窗內
# 的寄信總量上限。持有效口令者即便併發 resend 或換 IP 新建挑戰，也不能無限
# 給目標郵箱刷驗證碼——兩道上限任一命中即回統一 limit 錯誤。
MAX_RESENDS_PER_CHALLENGE = 3
MAIL_WINDOW_SECONDS = 600
MAX_MAILS_PER_ACCOUNT_WINDOW = 6
DEFAULT_TTL_SECONDS = 600
RESEND_COOLDOWN = 30  # 重發間隔（秒），避免轟炸收件匣。


def _otp_hash(challenge_token: str, otp: str) -> str:
    """OTP 摘要與 challenge token 綁定：不同 challenge 相同 OTP 也得不同哈希。"""
    return hashlib.sha256(f"{challenge_token}:{otp}".encode("utf-8")).hexdigest()


class ChallengeError(Exception):
    """挑戰無效或已消耗／過期／鎖定。"""


class LoginChallengeStore:
    """一次性登入挑戰：token 與 OTP 都只存哈希，明文只回傳一次。

    ``verify`` 的單次消費靠 ``UPDATE ... WHERE consumed=0`` 的 ``rowcount``
    判斷，併發重放只會有一個請求拿到 ``rowcount==1``。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        with contextlib.closing(self._connect()) as connection:
            for statement in _CHALLENGES_SCHEMA:
                connection.execute(statement)
            # 舊庫冪等補列：不重建表、不遺失既有挑戰。
            columns = {row["name"] for row in connection.execute(
                "PRAGMA table_info(login_challenges)")}
            if "last_sent_at" not in columns:
                connection.execute(
                    "ALTER TABLE login_challenges"
                    " ADD COLUMN last_sent_at REAL NOT NULL DEFAULT 0")
            if "risk_note" not in columns:
                # 衛生收尾：挑戰建立時的風險分摘要入庫，verify 成功後原樣帶入
                # login_succeeded 審計，令 via=otp 與 via=local 摘要欄位一致。
                connection.execute(
                    "ALTER TABLE login_challenges"
                    " ADD COLUMN risk_note TEXT NOT NULL DEFAULT ''")
            if "resend_count" not in columns:
                # P2 加固：每挑戰重發次數計數，配合 MAX_RESENDS_PER_CHALLENGE 限流。
                connection.execute(
                    "ALTER TABLE login_challenges"
                    " ADD COLUMN resend_count INTEGER NOT NULL DEFAULT 0")

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _now() -> float:
        return time.time()

    def send_count_in_window(self, account_id: str, *, window: int = MAIL_WINDOW_SECONDS,
                             now: float | None = None,
                             connection: sqlite3.Connection | None = None) -> int:
        """賬號在時間窗內的寄信總次數：每條挑戰的「首次 + 重發次數」。

        只讀，不記 OTP／明文 IP。傳入 ``connection`` 時直接在既有交易上查詢，
        避免 create/resend 的寫交易內重開連線造成 SQLite 鎖等待。
        """
        if not isinstance(account_id, str) or not account_id.strip():
            return 0
        moment = self._now() if now is None else float(now)
        cutoff = moment - int(window)
        key = account_id.strip().casefold()

        def query(conn):
            # created_at 欄宣告為 TEXT，Historical 資料把時間戳記存成字串；
            # 用 CAST(... AS REAL) 強制數值比較，避免字串按字典序比對（"1000.0"
            # < "406.0" 為真）導致時間窗計數永遠為 0。
            row = conn.execute(
                "SELECT COALESCE(SUM(1 + resend_count), 0) FROM login_challenges"
                " WHERE account_id=? AND CAST(created_at AS REAL)>=?", (key, cutoff)).fetchone()
            return int(row[0])

        if connection is not None:
            return query(connection)
        with contextlib.closing(self._connect()) as own:
            return query(own)

    def create(self, account_id: str, *, ip_hash: str = "", region: str = "",
               ttl: int = DEFAULT_TTL_SECONDS, now: float | None = None,
               risk_note: str = "") -> tuple[str, str]:
        """建立挑戰，回傳 ``(challenge_token, otp)`` 各一次明文。

        每賬號活躍（未消費、未過期）挑戰數達 ``MAX_ACTIVE_PER_ACCOUNT`` 時拋
        ``ChallengeError("limit")``——由端點層統一拒絕，避免給同一收件匣刷郵件。
        ``risk_note`` 是挑戰建立時的風險分摘要（不含 OTP／明文 IP），verify
        成功後原樣帶入 login_succeeded 審計。
        """
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("challenge 必須綁定非空賬號。")
        ttl = int(ttl)
        if ttl <= 0:
            raise ValueError("ttl 必須是正整數。")
        moment = self._now() if now is None else float(now)
        token = secrets.token_urlsafe(32)
        otp = f"{secrets.randbelow(10 ** OTP_DIGITS):0{OTP_DIGITS}d}"
        with contextlib.closing(self._connect()) as connection:
            try:
                # P3 併發加固：COUNT 與 INSERT 必須在同一**寫**交易內。
                # 連線是 autocommit（isolation_level=None），若只靠兩條獨立
                # 語句，多執行緒同時 create 會各自讀到舊計數而一起插入
                #（實測 6 執行緒全部成功，突破上限）。BEGIN IMMEDIATE 先取
                # SQLite 寫鎖，將併發串行化，第二個之後的請求才會看到已
                # 提交的挑戰並正確回 limit。
                connection.execute("BEGIN IMMEDIATE")
                active = connection.execute(
                    "SELECT COUNT(*) FROM login_challenges"
                    " WHERE account_id=? AND consumed=0 AND expires_at>?",
                    (account_id.strip().casefold(), moment)).fetchone()[0]
                if int(active) >= MAX_ACTIVE_PER_ACCOUNT:
                    connection.rollback()
                    raise ChallengeError("limit")
                # P2 加固：賬號時間窗寄信總量上限。擋住「換 IP 反覆新建挑戰」
                # 的郵件轟炸——活躍數上限只管並發存在數，時間窗上限管總寄信次數。
                sent = self.send_count_in_window(
                    account_id, now=moment, connection=connection)
                if sent >= MAX_MAILS_PER_ACCOUNT_WINDOW:
                    connection.rollback()
                    raise ChallengeError("limit")
                connection.execute(
                    "INSERT INTO login_challenges"
                    " (token_hash, account_id, ip_hash, region, otp_hash, created_at,"
                    "  expires_at, attempts, consumed, last_sent_at, risk_note, resend_count)"
                    " VALUES (?,?,?,?,?,?,?,0,0,?,?,0)",
                    (self._hash_token(token), account_id.strip().casefold(), ip_hash, region,
                     _otp_hash(token, otp), moment, moment + ttl, moment, risk_note or ""))
                connection.commit()
            except BaseException:
                # 任何例外路徑都回滾，不留懸掛寫交易（例如 INTO 違反唯一約束、
                # 磁碟錯誤、KeyboardInterrupt）； limit 分支已回滾，此處
                # in_transaction 為 False 時不重複動作。
                if connection.in_transaction:
                    connection.rollback()
                raise
        return token, otp

    def resend(self, token: str, *, now: float | None = None) -> tuple[str, float]:
        """重發驗證碼：產生新 OTP 並重置重試次數，回 ``(新 otp, 新過期時刻)``。

        僅在挑戰未消費、未過期且通過冷卻期時允許；失敗拋 ``ChallengeError``。
        新 OTP 覆寫同一哈希（challenge token 不變），明文只回傳這一次。

        P2 加固：檢查與更新包在 ``BEGIN IMMEDIATE`` 寫交易內——原先 SELECT
        冷卻檢查與 UPDATE 分離，多執行緒同時 resend 會一起讀到舊的
        last_sent_at 而全部通過冷卻（併發擊穿）；寫鎖串行化後只有第一個通過。
        另加兩道轟炸上限：每挑戰重發次數、賬號時間窗寄信總量。
        """
        if not isinstance(token, str) or not token:
            raise ChallengeError("invalid")
        moment = self._now() if now is None else float(now)
        token_hash = self._hash_token(token)
        with contextlib.closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM login_challenges WHERE token_hash=?", (token_hash,)).fetchone()
                if row is None:
                    raise ChallengeError("invalid")
                if row["consumed"]:
                    raise ChallengeError("consumed")
                if moment >= float(row["expires_at"]):
                    raise ChallengeError("expired")
                if moment - float(row["last_sent_at"] or 0) < RESEND_COOLDOWN:
                    raise ChallengeError("cooldown")
                if int(row["resend_count"]) >= MAX_RESENDS_PER_CHALLENGE:
                    raise ChallengeError("limit")
                # 時間窗總量：把即將發出的這一封也算進去（+1）。
                sent = self.send_count_in_window(
                    row["account_id"], now=moment, connection=connection)
                if sent >= MAX_MAILS_PER_ACCOUNT_WINDOW:
                    raise ChallengeError("limit")
                otp = f"{secrets.randbelow(10 ** OTP_DIGITS):0{OTP_DIGITS}d}"
                connection.execute(
                    "UPDATE login_challenges"
                    " SET otp_hash=?, attempts=0, last_sent_at=?, resend_count=resend_count+1"
                    " WHERE token_hash=?",
                    (_otp_hash(token, otp), moment, token_hash))
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
        return otp, float(row["expires_at"])

    def verify(self, token: str, otp: str, *, now: float | None = None) -> dict:
        """核驗 OTP；成功回挑戰摘要（含 ip_hash/region/account_id），失敗拋 ``ChallengeError``。

        恆定時間比較、過期／鎖定／重放檢查；成功必須以 ``consumed=0`` 的原子
        更新取唯一消費權，失敗才累計 attempts（避免成功重入時把 attempts 錯加）。
        """
        if not isinstance(token, str) or not token or not isinstance(otp, str) or not otp:
            raise ChallengeError("invalid")
        moment = self._now() if now is None else float(now)
        token_hash = self._hash_token(token)
        with contextlib.closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM login_challenges WHERE token_hash=?", (token_hash,)).fetchone()
            if row is None:
                raise ChallengeError("invalid")
            if row["consumed"]:
                raise ChallengeError("consumed")
            if moment >= float(row["expires_at"]):
                raise ChallengeError("expired")
            if row["attempts"] >= MAX_ATTEMPTS:
                connection.execute(
                    "UPDATE login_challenges SET consumed=1 WHERE token_hash=?", (token_hash,))
                raise ChallengeError("locked")

            correct = hmac.compare_digest(str(row["otp_hash"]), _otp_hash(token, otp))
            if not correct:
                connection.execute(
                    "UPDATE login_challenges SET attempts=attempts+1 WHERE token_hash=?",
                    (token_hash,))
                raise ChallengeError("bad_otp")

            # 原子單次消費：併發重放只有一個請求能拿到 rowcount==1。
            cursor = connection.execute(
                "UPDATE login_challenges SET consumed=1 WHERE token_hash=? AND consumed=0",
                (token_hash,))
            if cursor.rowcount != 1:
                raise ChallengeError("consumed")
            return {"account_id": row["account_id"], "ip_hash": row["ip_hash"],
                    "region": row["region"], "expires_at": row["expires_at"],
                    "risk_note": row["risk_note"] or ""}

    def void(self, token: str) -> None:
        """作廢未寄出成功的挑戰（發信失敗時呼叫），避免殘留可兌換記錄。"""
        with contextlib.closing(self._connect()) as connection:
            connection.execute(
                "UPDATE login_challenges SET consumed=1 WHERE token_hash=?",
                (self._hash_token(token),))

    def fail_count(self, token: str) -> int:
        """只讀取失敗次數（供審計 detail 使用；不記 OTP）。

        讀取用 ``contextlib.closing`` 顯式關閉連線，不依賴垃圾回收。
        """
        if not isinstance(token, str) or not token:
            return 0
        with contextlib.closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT attempts FROM login_challenges WHERE token_hash=?",
                (self._hash_token(token),)).fetchone()
        return int(row["attempts"]) if row else 0

    def account_of(self, token: str) -> str:
        """只讀取挑戰綁定的賬號（供失敗審計 subject；不記 OTP／明文 IP）。

        讀取用 ``contextlib.closing`` 顯式關閉連線，不依賴垃圾回收。
        """
        if not isinstance(token, str) or not token:
            return ""
        with contextlib.closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT account_id FROM login_challenges WHERE token_hash=?",
                (self._hash_token(token),)).fetchone()
        return str(row["account_id"]) if row else ""

    def prune(self, *, now: float | None = None) -> int:
        """清理已過期挑戰；回傳刪除筆數（可掛到既有會話清理週期）。"""
        moment = self._now() if now is None else float(now)
        with contextlib.closing(self._connect()) as connection:
            cursor = connection.execute(
                "DELETE FROM login_challenges WHERE expires_at<=?", (moment,))
        return cursor.rowcount
