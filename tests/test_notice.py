"""P1-07/P1-08：通知配置與草稿組裝（不觸網、不落庫）。"""
import json
import smtplib
from pathlib import Path

import pytest

from kkg.notice import (DeliveryResult, FakeTransport, FileTransport, NoticeConfig,
                        SmtpTransport, build_draft, env_number, load_notice_config,
                        select_transport)


def _detail(*, signed=True, email="applicant@example.test", notice="通過。總分 84.5"):
    return {
        "id": "case-1", "app_id": "APP-1", "program_id": "HK-ACC-2027",
        "title": "項目甲", "applicant": "團隊甲", "email": email,
        "decision": {"outcome": "approved", "at": "2026-11-24T02:00:00+00:00",
                     "rule_version": "abc123"} if signed else None,
        "assessment": {"notice": notice if signed else None},
    }


def test_load_notice_config_defaults(tmp_path):
    config = load_notice_config(tmp_path, "HK-ACC-2027")
    assert config.program_id == "HK-ACC-2027"
    assert config.cc == () and config.subject_prefix == "" and config.footer == ""


def test_load_notice_config_reads_yaml_and_rejects_bad_cc(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "HK-ACC-2027.yaml").write_text(
        "subject_prefix: '加速計劃 '\nfrom_name: '秘書處'\nfooter: '查詢：x@example.test'\n"
        "cc: [secretariat@example.test]\n", encoding="utf-8")
    config = load_notice_config(folder, "HK-ACC-2027")
    assert config.subject_prefix == "加速計劃 "
    assert config.cc == ("secretariat@example.test",)

    (folder / "BAD.yaml").write_text("cc: [not-an-email]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cc"):
        load_notice_config(folder, "BAD")


def test_draft_blocks_unsigned_case(tmp_path):
    draft = build_draft(_detail(signed=False), load_notice_config(tmp_path, "HK-ACC-2027"))
    assert "個案尚未簽發" in " ".join(draft.blockers)
    assert "沒有可用的通知正文" in " ".join(draft.blockers)


def test_draft_blocks_missing_applicant_email(tmp_path):
    draft = build_draft(_detail(email=""), load_notice_config(tmp_path, "HK-ACC-2027"))
    assert any("申請人電郵" in item for item in draft.blockers)


def test_draft_renders_subject_body_and_recipients(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "HK-ACC-2027.yaml").write_text(
        "subject_prefix: '加速計劃 '\nfooter: '秘書處'\ncc: [secretariat@example.test]\n",
        encoding="utf-8")
    draft = build_draft(_detail(), load_notice_config(folder, "HK-ACC-2027"))
    assert draft.blockers == ()
    assert draft.subject.startswith("加速計劃 ")
    assert "APP-1" in draft.subject
    assert [row.kind for row in draft.recipients] == ["applicant", "cc"]
    assert draft.recipients[0].address == "applicant@example.test"
    assert "秘書處" in draft.body and "84.5" in draft.body
    assert "不代表受理" in draft.body


def test_idempotency_key_stable_and_sensitive(tmp_path):
    config = load_notice_config(tmp_path, "HK-ACC-2027")
    first = build_draft(_detail(), config)
    assert first.idempotency_key == build_draft(_detail(), config).idempotency_key
    changed_body = build_draft(_detail(notice="未通過。"), config)
    assert first.idempotency_key != changed_body.idempotency_key


def test_load_notice_config_rejects_non_list_and_oversize_cc(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "STR.yaml").write_text("cc: secretariat@example.test\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cc"):
        load_notice_config(folder, "STR")

    many = ", ".join(f"cc{index}@example.test" for index in range(21))
    (folder / "MANY.yaml").write_text(f"cc: [{many}]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cc"):
        load_notice_config(folder, "MANY")


def test_load_notice_config_rejects_non_object_yaml(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "LIST.yaml").write_text("- 第一項\n- 第二項\n", encoding="utf-8")
    with pytest.raises(ValueError, match="YAML"):
        load_notice_config(folder, "LIST")


def test_load_notice_config_rejects_bad_text_values(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "NUM.yaml").write_text("footer: 42\n", encoding="utf-8")
    with pytest.raises(ValueError, match="footer"):
        load_notice_config(folder, "NUM")

    (folder / "LONG.yaml").write_text(
        f"subject_prefix: {'x' * 201}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="subject_prefix"):
        load_notice_config(folder, "LONG")

    (folder / "NL.yaml").write_text(
        'subject_prefix: "加速\\r\\nBcc: evil@example.test"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="換行"):
        load_notice_config(folder, "NL")


def test_load_notice_config_allows_footer_newlines_but_blanks_are_empty(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "FOOT.yaml").write_text(
        'footer: "第一行\\n第二行"\nsubject_prefix: \'   \'\n', encoding="utf-8")
    config = load_notice_config(folder, "FOOT")
    assert config.footer == "第一行\n第二行"
    assert config.subject_prefix == ""


def test_load_notice_config_whitespace_only_footer_is_empty(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "BLANKFOOT.yaml").write_text('footer: "   "\n', encoding="utf-8")
    assert load_notice_config(folder, "BLANKFOOT").footer == ""


def test_draft_blocks_invalid_applicant_email(tmp_path):
    draft = build_draft(_detail(email="not-an-email"), load_notice_config(tmp_path, "HK-ACC-2027"))
    assert any("申請人電郵格式無效" in item for item in draft.blockers)
    assert draft.recipients == ()


def test_cc_skipped_when_it_matches_applicant_identity(tmp_path):
    config = NoticeConfig(
        "HK-ACC-2027", cc=("ａｐｐｌｉｃａｎｔ@example.test", "secretariat@example.test"))
    draft = build_draft(_detail(), config)
    assert [row.address for row in draft.recipients] == [
        "applicant@example.test", "secretariat@example.test"]


def test_idempotency_key_normalizes_recipient_address_case(tmp_path):
    config = load_notice_config(tmp_path, "HK-ACC-2027")
    plain = build_draft(_detail(), NoticeConfig(config.program_id, cc=("secretariat@example.test",)))
    shouted = build_draft(_detail(), NoticeConfig(config.program_id, cc=("SECRETARIAT@example.test",)))
    wide = build_draft(_detail(), NoticeConfig(config.program_id, cc=("ｓｅｃｒｅｔａｒｉａｔ@example.test",)))
    assert plain.idempotency_key == shouted.idempotency_key == wide.idempotency_key


def test_subject_rejects_header_breaks(tmp_path):
    detail = _detail()
    detail["app_id"] = "APP-1\r\nBcc: evil@example.test"
    detail["program_name"] = "加速計劃\r\nX"
    draft = build_draft(detail, load_notice_config(tmp_path, "HK-ACC-2027"))
    assert "\r" not in draft.subject and "\n" not in draft.subject
    assert "加速計劃 X 申請結果通知（APP-1 Bcc: evil@example.test）" in draft.subject


def _notification():
    return {"id": "n-1", "case_id": "case-1", "subject": "結果通知",
            "body": "正文", "recipients_json": json.dumps(
                [{"kind": "applicant", "address": "a@example.test", "source": "x"}])}


def test_file_transport_writes_eml_without_overwrite(tmp_path):
    transport = FileTransport(tmp_path)
    result = transport.send(_notification(), "grantflow@example.test")
    assert isinstance(result, DeliveryResult)
    assert result.outcome == "sent"
    path = tmp_path / "n-1.eml"
    text = path.read_text(encoding="utf-8")
    assert "Subject: 結果通知" in text
    assert "a@example.test" in text
    assert "Message-ID:" in text
    again = transport.send(_notification(), "grantflow@example.test")
    assert again.outcome == "sent" and again.remote_ref == str(path)


def test_file_transport_does_not_rewrite_existing_file(tmp_path):
    path = tmp_path / "n-1.eml"
    path.write_text("舊內容", encoding="utf-8")
    result = FileTransport(tmp_path).send(_notification(), "grantflow@example.test")
    assert result.outcome == "sent" and path.read_text(encoding="utf-8") == "舊內容"


def test_fake_transport_records_messages():
    transport = FakeTransport()
    assert transport.send(_notification(), "f@example.test").outcome == "sent"
    assert len(transport.messages) == 1


def test_fake_transport_plays_back_scripted_outcomes():
    transport = FakeTransport(["retryable", "permanent"])
    assert transport.send(_notification(), "f@example.test").outcome == "retryable"
    assert transport.send(_notification(), "f@example.test").outcome == "permanent"
    assert len(transport.messages) == 2


def test_smtp_transport_classifies_errors(monkeypatch):
    class FakeSMTP:
        code = 250
        def __init__(self, host, port, timeout=30): pass
        def ehlo(self): pass
        def starttls(self, context=None): pass
        def login(self, user, password): pass
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def send_message(self, message, from_addr=None, to_addrs=None):
            if self.code >= 500:
                raise smtplib.SMTPResponseException(self.code, b"rejected")
            if self.code >= 400:
                raise smtplib.SMTPResponseException(self.code, b"try later")
        def quit(self): pass
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    transport = SmtpTransport("mail.example.test", 25, starttls=False, username="",
                              password="", timeout=5, from_address="n@example.test")
    assert transport.send(_notification(), "n@example.test").outcome == "sent"
    FakeSMTP.code = 451
    assert transport.send(_notification(), "n@example.test").outcome == "retryable"
    FakeSMTP.code = 550
    assert transport.send(_notification(), "n@example.test").outcome == "permanent"


def test_smtp_transport_treats_connection_failure_as_retryable(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(smtplib, "SMTP", refuse)
    transport = SmtpTransport("mail.example.test", 25, starttls=False, username="",
                              password="", timeout=5, from_address="n@example.test")
    result = transport.send(_notification(), "n@example.test")
    assert result.outcome == "retryable" and "connection refused" in result.detail


def test_smtp_transport_starttls_and_login_path(monkeypatch):
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=30):
            calls.append(("connect", host, port, timeout))
        def ehlo(self): calls.append(("ehlo",))
        def starttls(self, context=None): calls.append(("starttls", context is not None))
        def login(self, user, password): calls.append(("login", user, password))
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def send_message(self, message, from_addr=None, to_addrs=None):
            calls.append(("send", from_addr, to_addrs))
        def quit(self): pass

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    transport = SmtpTransport("mail.example.test", 587, starttls=True, username="user",
                              password="pw", timeout=7, from_address="n@example.test")
    result = transport.send(_notification(), "")
    assert result.outcome == "sent" and result.remote_ref == "<n-1@example.test>"
    assert [call[0] for call in calls] == [
        "connect", "ehlo", "starttls", "ehlo", "login", "send"]
    assert ("connect", "mail.example.test", 587, 7) in calls
    assert ("starttls", True) in calls and ("login", "user", "pw") in calls


def test_select_transport_defaults_to_file(tmp_path):
    transport, notes = select_transport({}, remote_access=False, outbox_dir=tmp_path)
    assert transport.name == "file" and notes
    assert isinstance(transport, FileTransport) and transport.directory == tmp_path


def test_select_transport_requires_outbound_for_smtp(tmp_path):
    env = {"GRANTFLOW_NOTICE_TRANSPORT": "smtp", "GRANTFLOW_SMTP_HOST": "mail.example.test"}
    transport, notes = select_transport(env, remote_access=False, outbox_dir=tmp_path)
    assert transport.name == "file" and any("OUTBOUND" in note for note in notes)
    with pytest.raises(ValueError, match="OUTBOUND"):
        select_transport(env, remote_access=True, outbox_dir=tmp_path)


def test_select_transport_falls_back_locally_without_host_or_from(tmp_path):
    env = {"GRANTFLOW_NOTICE_TRANSPORT": "smtp", "GRANTFLOW_OUTBOUND": "1",
           "GRANTFLOW_SMTP_HOST": "mail.example.test"}
    transport, notes = select_transport(env, remote_access=False, outbox_dir=tmp_path)
    assert transport.name == "file" and any("GRANTFLOW_NOTICE_FROM" in note for note in notes)
    with pytest.raises(ValueError, match="GRANTFLOW_NOTICE_FROM"):
        select_transport(env, remote_access=True, outbox_dir=tmp_path)


def test_select_transport_returns_smtp_when_fully_configured(tmp_path):
    env = {"GRANTFLOW_NOTICE_TRANSPORT": "smtp", "GRANTFLOW_OUTBOUND": "1",
           "GRANTFLOW_SMTP_HOST": "mail.example.test", "GRANTFLOW_SMTP_PORT": "2525",
           "GRANTFLOW_SMTP_STARTTLS": "0", "GRANTFLOW_NOTICE_FROM": "n@example.test"}
    transport, notes = select_transport(env, remote_access=True, outbox_dir=tmp_path)
    assert transport.name == "smtp" and notes == []
    assert transport.host == "mail.example.test" and transport.port == 2525
    assert transport.starttls is False and transport.from_address == "n@example.test"


def test_select_transport_rejects_unknown_name(tmp_path):
    with pytest.raises(ValueError, match="transport"):
        select_transport({"GRANTFLOW_NOTICE_TRANSPORT": "smpt"}, remote_access=False,
                         outbox_dir=tmp_path)


def _smtp_env(**overrides):
    env = {"GRANTFLOW_NOTICE_TRANSPORT": "smtp", "GRANTFLOW_OUTBOUND": "1",
           "GRANTFLOW_SMTP_HOST": "mail.example.test",
           "GRANTFLOW_NOTICE_FROM": "n@example.test"}
    env.update(overrides)
    return env


@pytest.mark.parametrize("raw", [None, "true", "TRUE", "1", "yes", " 2 "])
def test_select_transport_enables_starttls_unless_explicitly_off(tmp_path, raw):
    env = _smtp_env()
    if raw is not None:
        env["GRANTFLOW_SMTP_STARTTLS"] = raw
    transport, _notes = select_transport(env, remote_access=True, outbox_dir=tmp_path)
    assert transport.name == "smtp" and transport.starttls is True


@pytest.mark.parametrize("raw", ["0", "false", " No ", "OFF", "off"])
def test_select_transport_disables_starttls_only_on_explicit_false(tmp_path, raw):
    transport, _notes = select_transport(_smtp_env(GRANTFLOW_SMTP_STARTTLS=raw),
                                         remote_access=True, outbox_dir=tmp_path)
    assert transport.starttls is False


def test_select_transport_uses_default_port_and_timeout_when_unset(tmp_path):
    transport, notes = select_transport(_smtp_env(), remote_access=True, outbox_dir=tmp_path)
    assert transport.port == 587 and transport.timeout == 30 and notes == []
    blank, _notes = select_transport(_smtp_env(GRANTFLOW_SMTP_PORT="   "),
                                     remote_access=True, outbox_dir=tmp_path)
    assert blank.port == 587


@pytest.mark.parametrize("key", ["GRANTFLOW_SMTP_PORT", "GRANTFLOW_SMTP_TIMEOUT"])
def test_select_transport_falls_back_locally_on_non_numeric_settings(tmp_path, key):
    env = _smtp_env(**{key: "not-a-number"})
    transport, notes = select_transport(env, remote_access=False, outbox_dir=tmp_path)
    assert transport.name == "file" and any(key in note for note in notes)
    with pytest.raises(ValueError, match=key):
        select_transport(env, remote_access=True, outbox_dir=tmp_path)


def test_env_number_defaults_clamps_and_rejects_non_finite():
    """共用的數值解析：空白＝預設、非法／非有限值回報不可用、超範圍夾緊。"""
    assert env_number({}, "X", 2.0, kind=float, minimum=0.1) == (2.0, True)
    assert env_number({"X": "   "}, "X", 5, kind=int, minimum=1) == (5, True)
    assert env_number({"X": "abc"}, "X", 5, kind=int, minimum=1) == (5, False)
    assert env_number({"X": "0"}, "X", 5, kind=int, minimum=1) == (1, True)
    assert env_number({"X": "-5"}, "X", 30, kind=int, minimum=0) == (0, True)
    assert env_number({"X": "30.5"}, "X", 30, kind=float, minimum=1) == (30.5, True)
    assert env_number({"X": "70000"}, "X", 587, kind=int,
                      minimum=1, maximum=65535) == (65535, True)
    for raw in ("inf", "-inf", "nan"):
        assert env_number({"X": raw}, "X", 587, kind=int,
                          minimum=1, maximum=65535) == (587, False)


def test_select_transport_handles_non_finite_and_out_of_range_numbers(tmp_path):
    """inf／nan 不得令端口或逾時失控：本機回落 file 並提示，遠端明確失敗。"""
    for key in ("GRANTFLOW_SMTP_PORT", "GRANTFLOW_SMTP_TIMEOUT"):
        env = _smtp_env(**{key: "inf"})
        transport, notes = select_transport(env, remote_access=False, outbox_dir=tmp_path)
        assert transport.name == "file" and any(key in note for note in notes)
        with pytest.raises(ValueError, match=key):
            select_transport(env, remote_access=True, outbox_dir=tmp_path)
    # 超範圍數值夾到合法區間，不因一個打錯的埠令 smtp 整個不能用。
    high, _notes = select_transport(_smtp_env(GRANTFLOW_SMTP_PORT="70000"),
                                    remote_access=True, outbox_dir=tmp_path)
    assert high.name == "smtp" and high.port == 65535
    low, _notes = select_transport(_smtp_env(GRANTFLOW_SMTP_PORT="0"),
                                   remote_access=True, outbox_dir=tmp_path)
    assert low.port == 1
    quick, _notes = select_transport(_smtp_env(GRANTFLOW_SMTP_TIMEOUT="0"),
                                     remote_access=True, outbox_dir=tmp_path)
    assert quick.timeout == 1


def test_file_transport_rejects_malformed_notification(tmp_path):
    broken = {"id": "n-1", "recipients_json": "not json"}
    result = FileTransport(tmp_path).send(broken, "grantflow@example.test")
    assert result.outcome == "permanent" and "通知內容無效" in result.detail
    assert not (tmp_path / "n-1.eml").exists()

    missing_address = {"id": "n-2",
                       "recipients_json": json.dumps([{"kind": "applicant"}])}
    assert FileTransport(tmp_path).send(missing_address, "f@example.test").outcome == "permanent"

    header_break = {"id": "n-3", "subject": "結果\r\nBcc: evil@example.test",
                    "recipients_json": json.dumps(
                        [{"kind": "applicant", "address": "a@example.test"}])}
    assert FileTransport(tmp_path).send(header_break, "f@example.test").outcome == "permanent"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", "", "x" * 65, "n-1.eml/..", "n 1"])
def test_file_transport_rejects_unsafe_notification_id(tmp_path, bad_id):
    notification = _notification()
    notification["id"] = bad_id
    result = FileTransport(tmp_path).send(notification, "grantflow@example.test")
    assert result.outcome == "permanent" and "通知編號" in result.detail
    assert list(tmp_path.iterdir()) == []


def test_smtp_transport_rejects_malformed_notification_without_connecting(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("畸形通知不應建立 SMTP 連線")

    monkeypatch.setattr(smtplib, "SMTP", boom)
    transport = SmtpTransport("mail.example.test", 25, starttls=False, username="",
                              password="", timeout=5, from_address="n@example.test")
    result = transport.send({"id": "n-1", "recipients_json": "not json"}, "n@example.test")
    assert result.outcome == "permanent" and "通知內容無效" in result.detail


def test_smtp_transport_reports_partial_refusal_as_permanent(monkeypatch):
    class FakeSMTP:
        def __init__(self, host, port, timeout=30): pass
        def ehlo(self): pass
        def starttls(self, context=None): pass
        def login(self, user, password): pass
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def send_message(self, message, from_addr=None, to_addrs=None):
            return {"bad@example.test": (550, b"nope")}
        def quit(self): pass

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    transport = SmtpTransport("mail.example.test", 25, starttls=False, username="",
                              password="", timeout=5, from_address="n@example.test")
    result = transport.send(_notification(), "n@example.test")
    assert result.outcome == "permanent" and "1 位" in result.detail
    assert result.remote_ref == ""


def test_smtp_transport_reports_full_refusal_with_count(monkeypatch):
    class FakeSMTP:
        def __init__(self, host, port, timeout=30): pass
        def ehlo(self): pass
        def starttls(self, context=None): pass
        def login(self, user, password): pass
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def send_message(self, message, from_addr=None, to_addrs=None):
            raise smtplib.SMTPRecipientsRefused(
                {"a@example.test": (550, b"no"), "c@example.test": (550, b"no")})
        def quit(self): pass

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    transport = SmtpTransport("mail.example.test", 25, starttls=False, username="",
                              password="", timeout=5, from_address="n@example.test")
    result = transport.send(_notification(), "n@example.test")
    assert result.outcome == "permanent" and "2 位" in result.detail

