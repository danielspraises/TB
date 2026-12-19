import pytest

from accounts.repo import AccountsRepo
from accounts.security import verify_password
from main import create_superadmin


def test_create_superadmin_and_rerun_resets(tmp_path):
    repo = AccountsRepo(str(tmp_path / "m.db"))
    assert create_superadmin(repo, "Boss@x.com", "correct horse battery") == "created"
    u = repo.get_user_by_email("boss@x.com", include_secret=True)
    assert u["role"] == "superadmin" and u["status"] == "active" and verify_password("correct horse battery", u["password_hash"])
    assert create_superadmin(repo, "boss@x.com", "another long passphrase") == "updated" and repo.count_superadmins() == 1
    with pytest.raises(ValueError):
        create_superadmin(repo, "boss@x.com", "short")
