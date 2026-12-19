from datetime import datetime, timedelta, timezone

import pytest

from accounts.repo import AccountsRepo
from accounts.security import TokenVault, VaultError, hash_password, hash_token, new_link_code, validate_email, validate_password, verify_password
from accounts.settings_models import SystemSettings, UserSettings, effective_limits


def test_password_hashing_and_validation():
    h = hash_password("correct horse battery")
    assert h != "correct horse battery" and verify_password("correct horse battery", h)
    assert not verify_password("wrong password!!", h) and not verify_password("", h) and not verify_password("x", None)
    assert hash_password("correct horse battery") != h  # salted
    for bad in ("short", "a" * 300):
        with pytest.raises(ValueError):
            validate_password(bad)
    assert validate_email(" A@B.com ") == "a@b.com"
    with pytest.raises(ValueError):
        validate_email("nope")


def test_vault_roundtrip_wrong_key_and_tamper():
    v = TokenVault(TokenVault.generate_key())
    enc = v.encrypt("secret-token")
    assert "secret-token" not in enc and v.decrypt(enc) == "secret-token"
    with pytest.raises(VaultError):
        TokenVault(TokenVault.generate_key()).decrypt(enc)
    with pytest.raises(VaultError):
        v.decrypt(enc[:-4] + "AAAA")
    with pytest.raises(Exception):
        TokenVault("not-a-key")


def test_tokens_and_codes():
    assert hash_token("a") == hash_token("a") != hash_token("b") and len(hash_token("a")) == 64
    code = new_link_code()
    assert len(code) == 8 and not set(code) & set("0O1IL")


def test_user_limits_can_only_be_stricter():
    sysset = SystemSettings()
    assert UserSettings(risk_pct=0.2).violations(sysset) == []
    for bad in (UserSettings(risk_pct=0.6), UserSettings(daily_loss_pct=3), UserSettings(weekly_loss_pct=9), UserSettings(max_open_positions=5), UserSettings(min_confidence=0.5), UserSettings(daily_loss_pct=2, weekly_loss_pct=1.5)):
        assert bad.violations(sysset), bad
    lim = effective_limits(sysset, UserSettings(risk_pct=0.2, min_confidence=0.9))
    assert lim.max_risk_pct == 0.2 and lim.min_confidence == 0.9
    # lowering the system caps re-clamps stored user values
    tight = SystemSettings(risk_pct_cap=0.1)
    assert effective_limits(tight, UserSettings(risk_pct=0.4)).max_risk_pct == 0.1


def test_system_settings_validation():
    with pytest.raises(Exception):
        SystemSettings(daily_loss_pct_cap=5, weekly_loss_pct_cap=3)
    with pytest.raises(Exception):
        SystemSettings(enabled_pairs=["EURUSD"])
    with pytest.raises(Exception):
        SystemSettings(claude_model_analysis="rm -rf /")
    with pytest.raises(Exception):
        SystemSettings(surprise=1)


def test_repo_invites_sessions_links_and_settings(tmp_path):
    repo = AccountsRepo(str(tmp_path / "a.db"))
    now = datetime.now(timezone.utc)
    uid = repo.create_user("a@b.com", "A", "user", hash_token("inv"), now + timedelta(hours=1))
    assert repo.find_user_by_invite(hash_token("inv"))["id"] == uid and repo.find_user_by_invite(hash_token("zzz")) is None
    assert "password_hash" not in repo.get_user(uid)  # secrets never in the public shape
    repo.set_password(uid, hash_password("correct horse battery"))
    u = repo.get_user(uid)
    assert u["status"] == "active" and repo.find_user_by_invite(hash_token("inv")) is None  # invite is single use
    expired = repo.create_user("e@b.com", "E", "user", hash_token("old"), now - timedelta(minutes=1))
    assert repo.find_user_by_invite(hash_token("old")) is None and expired

    repo.create_session(uid, hash_token("sess"), "csrf1", timedelta(hours=1))
    assert repo.get_session(hash_token("sess"))["csrf"] == "csrf1"
    repo.set_status(uid, "disabled")
    assert repo.get_session(hash_token("sess")) is None  # disabled users lose access immediately
    repo.set_status(uid, "active")
    repo.create_session(uid, hash_token("old"), "c", timedelta(seconds=-1))
    assert repo.get_session(hash_token("old")) is None
    repo.delete_user_sessions(uid)
    assert repo.get_session(hash_token("sess")) is None

    repo.create_link_code(uid, hash_token("CODE"), timedelta(minutes=5))
    assert repo.consume_link_code(hash_token("CODE")) == uid and repo.consume_link_code(hash_token("CODE")) is None
    repo.create_link_code(uid, hash_token("LATE"), timedelta(seconds=-1))
    assert repo.consume_link_code(hash_token("LATE")) is None
    repo.set_telegram(uid, 555)
    assert repo.get_user_by_telegram(555)["id"] == uid
    other = repo.create_user("o@b.com", "O", "user", None, None, password_hash="x", status="active")
    repo.set_telegram(other, 555)  # a chat can belong to one account only
    assert repo.get_user_by_telegram(555)["id"] == other

    assert repo.get_system_settings() == SystemSettings() and repo.get_user_settings(uid) == UserSettings()
    repo.set_user_settings(uid, UserSettings(risk_pct=0.2))
    assert repo.get_user_settings(uid).risk_pct == 0.2
    repo.upsert_broker(uid, "practice", "101-001-1-001", "ENC", "USD")
    b = repo.get_broker(uid)
    assert "token_enc" not in b and repo.get_broker(uid, include_token=True)["token_enc"] == "ENC"
    assert [r["user_id"] for r in repo.list_tradable_users()] == [uid]
