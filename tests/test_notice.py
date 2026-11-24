"""P1-07/P1-08：通知配置與草稿組裝（不觸網、不落庫）。"""
import json
from pathlib import Path

import pytest

from kkg.notice import NoticeConfig, build_draft, load_notice_config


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

