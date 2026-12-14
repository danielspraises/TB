import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tb.config import load_settings
from tb.dashboard import auth
from tb.dashboard.remote import (disable_remote, enable_remote, normalize_host,
                                 read_dashboard_section)
from tb.dashboard.server import DashboardApp, make_server
from tests.test_dashboard import CONFIG

ROOT = Path(__file__).resolve().parents[1]
GOOD = "correct horse battery"
LOCAL = {"Host": "127.0.0.1:8765"}


def basic(password, user="me"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(CONFIG)
    return p


@pytest.fixture
def pwfile(tmp_path):
    p = tmp_path / "dashboard_auth.json"
    auth.save_record(p, GOOD)
    return p


def app_for(tmp_path, cfg, pwfile, **kw):
    return DashboardApp(runtime_dir=tmp_path / "rt", config_path=cfg, password_file=pwfile,
                        pause_file=tmp_path / "PAUSE", kill_file=tmp_path / "KILL", **kw)


# ---- password storage --------------------------------------------------------

def test_password_is_hashed_not_stored_and_verifies(tmp_path, pwfile):
    raw = pwfile.read_text()
    assert GOOD not in raw and "salt" in raw
    rec = auth.load_record(pwfile)
    assert auth.check_password(GOOD, rec)
    assert not auth.check_password("correct horse batterz", rec)
    assert not auth.check_password("", rec)
    other = tmp_path / "other.json"
    auth.save_record(other, GOOD)
    assert json.loads(other.read_text())["salt"] != json.loads(raw)["salt"]  # fresh salt each time


@pytest.mark.parametrize("bad", ["short", "aaaaaaaaaaaa", "1234567890", "x"])
def test_weak_passwords_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        auth.save_record(tmp_path / "a.json", bad)
    assert not (tmp_path / "a.json").exists()


def test_broken_or_tampered_password_file_fails_closed(tmp_path, cfg):
    f = tmp_path / "dashboard_auth.json"
    f.write_text("{not json")
    app = app_for(tmp_path, cfg, f)
    assert app.has_password
    assert app.handle("GET", "/api/state", {**LOCAL, **basic("anything at all")})[0] == 401
    f.write_text(json.dumps({"salt": "00", "hash": "00", "iter": 1}))  # absurdly weak parameters
    assert app_for(tmp_path, cfg, f).handle("GET", "/api/state", {**LOCAL, **basic("")})[0] == 401


# ---- authentication on the server ---------------------------------------------

def test_password_required_and_accepted(tmp_path, cfg, pwfile):
    app = app_for(tmp_path, cfg, pwfile)
    assert app.handle("GET", "/api/state", LOCAL)[0] == 401
    assert app.handle("GET", "/api/state", {**LOCAL, **basic("wrong wrong wrong")})[0] == 401
    assert app.handle("GET", "/api/state", {**LOCAL, **basic(GOOD)})[0] == 200
    assert app.handle("GET", "/api/state", {**LOCAL, **basic(GOOD, user="anyone")})[0] == 200


def test_posts_still_need_the_page_token_even_with_the_right_password(tmp_path, cfg, pwfile):
    app = app_for(tmp_path, cfg, pwfile)
    h = {**LOCAL, **basic(GOOD), "Content-Type": "application/json"}
    assert app.handle("POST", "/api/pause", h, b"{}")[0] == 403
    assert app.handle("POST", "/api/pause", {**h, "X-TB-Token": app.token}, b"{}")[0] == 200


def test_lockout_after_repeated_wrong_passwords_even_for_the_right_one(tmp_path, cfg, pwfile):
    app = app_for(tmp_path, cfg, pwfile)
    for _ in range(5):
        assert app.handle("GET", "/api/state", {**LOCAL, **basic("nope nope nope")}, client="1.2.3.4")[0] == 401
    status, headers, _ = app.handle("GET", "/api/state", {**LOCAL, **basic(GOOD)}, client="1.2.3.4")
    assert status == 429 and int(headers["Retry-After"]) > 0
    # a different client is unaffected
    assert app.handle("GET", "/api/state", {**LOCAL, **basic(GOOD)}, client="5.6.7.8")[0] == 200


def test_lockout_clock_expires(monkeypatch):
    lock = auth.Lockout(max_fails=3, window=60, lock=60)
    for t in (0, 1, 2):
        lock.failed("c", now=t)
    assert lock.retry_after("c", now=10) > 0
    assert lock.retry_after("c", now=70) == 0
    lock.failed("c", now=71)          # the counter starts fresh after a lock
    assert lock.retry_after("c", now=72) == 0


def test_browsers_first_headerless_request_is_not_counted_as_a_wrong_guess(tmp_path, cfg, pwfile):
    app = app_for(tmp_path, cfg, pwfile)
    for _ in range(20):
        assert app.handle("GET", "/", LOCAL, client="9.9.9.9")[0] == 401
    assert app.handle("GET", "/api/state", {**LOCAL, **basic(GOOD)}, client="9.9.9.9")[0] == 200


def test_repeat_polls_do_not_redo_the_slow_hash(tmp_path, cfg, pwfile, monkeypatch):
    app = app_for(tmp_path, cfg, pwfile)
    calls = {"n": 0}
    real = auth.check_password

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(auth, "check_password", counting)
    for _ in range(10):
        assert app.handle("GET", "/api/state", {**LOCAL, **basic(GOOD)})[0] == 200
    assert calls["n"] == 1


def test_setting_a_password_while_running_takes_effect_immediately(tmp_path, cfg):
    f = tmp_path / "dashboard_auth.json"
    app = app_for(tmp_path, cfg, f)
    assert app.handle("GET", "/api/state", LOCAL)[0] == 200      # no password yet, local only
    auth.save_record(f, GOOD)
    assert app.handle("GET", "/api/state", LOCAL)[0] == 401


def test_env_password_still_works(tmp_path, cfg):
    app = DashboardApp(runtime_dir=tmp_path, config_path=cfg, password="envpassword1",
                       password_file=tmp_path / "none.json")
    assert app.handle("GET", "/api/state", {**LOCAL, **basic("envpassword1")})[0] == 200
    assert app.handle("GET", "/api/state", {**LOCAL, **basic("x")})[0] == 401


# ---- remote hosts ------------------------------------------------------------

def test_tailscale_host_accepted_others_refused(tmp_path, cfg, pwfile):
    app = app_for(tmp_path, cfg, pwfile, extra_hosts=("my-pc.tail1234.ts.net",))
    ok = {**basic(GOOD), "Host": "my-pc.tail1234.ts.net"}
    assert app.handle("GET", "/api/state", ok)[0] == 200
    assert app.handle("GET", "/api/state", {**basic(GOOD), "Host": "evil.example.com"})[0] == 403
    assert app.handle("GET", "/api/state", {**basic(GOOD), "Host": "my-pc.tail1234.ts.net.evil.com"})[0] == 403


def test_remote_hosts_cannot_start_without_a_password(tmp_path, cfg):
    app = DashboardApp(runtime_dir=tmp_path, config_path=cfg, password_file=tmp_path / "none.json",
                       extra_hosts=("my-pc.tail1234.ts.net",))
    with pytest.raises(SystemExit, match="no dashboard password"):
        make_server(app, "127.0.0.1", 0)


def test_remote_hosts_start_fine_with_a_password(tmp_path, cfg, pwfile):
    srv = make_server(app_for(tmp_path, cfg, pwfile, extra_hosts=("my-pc.tail1234.ts.net",)), "127.0.0.1", 0)
    srv.server_close()


def test_run_dashboard_script_refuses_public_binding_without_password(tmp_path, cfg):
    (tmp_path / "config.toml").write_text(CONFIG)
    run = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_dashboard.py"), "--host", "0.0.0.0",
                          "--no-browser"], cwd=tmp_path, capture_output=True, text=True, timeout=30,
                         env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert run.returncode != 0 and "no dashboard password" in (run.stderr + run.stdout)


# ---- remote setup helpers ----------------------------------------------------

@pytest.mark.parametrize("typed,expected", [
    ("my-pc.tail1234.ts.net", "my-pc.tail1234.ts.net"),
    ("https://My-PC.tail1234.ts.net/", "my-pc.tail1234.ts.net"),
    ("  my-pc.tail1234.ts.net:443  ", "my-pc.tail1234.ts.net"),
    ("My-PC.Tail1234.ts.net.", "my-pc.tail1234.ts.net"),
])
def test_normalize_host_accepts_what_people_paste(typed, expected):
    assert normalize_host(typed) == expected


@pytest.mark.parametrize("typed", ["", "mypc", "localhost", "127.0.0.1", "0.0.0.0", "my pc.ts.net",
                                   "evil.com/../x", "-bad-.ts.net", "a..b.ts.net", "<script>.net"])
def test_normalize_host_rejects_nonsense(typed):
    with pytest.raises(ValueError):
        normalize_host(typed)


def test_wizard_only_accepts_tailscale_addresses_but_hand_edits_may_use_others(tmp_path, cfg):
    with pytest.raises(ValueError, match="ts.net"):
        normalize_host("example.com")
    with pytest.raises(ValueError, match="ts.net"):
        enable_remote(cfg, "example.com", tmp_path / "dashboard_auth.json", password=GOOD)
    assert normalize_host("example.com", tailscale_only=False) == "example.com"
    cfg.write_text(CONFIG + '\n[dashboard]\nallowed_hosts = ["Dash.Example.COM"]\n')
    assert read_dashboard_section(cfg)["allowed_hosts"] == ["dash.example.com"]


def test_enable_remote_requires_a_password_first(tmp_path, cfg):
    with pytest.raises(ValueError, match="password first"):
        enable_remote(cfg, "my-pc.tail1234.ts.net", tmp_path / "dashboard_auth.json")
    assert "dashboard" not in cfg.read_text()


def test_enable_remote_sets_password_and_host_and_keeps_every_other_setting(tmp_path, cfg):
    pw = tmp_path / "dashboard_auth.json"
    out = enable_remote(cfg, "https://My-PC.tail1234.ts.net", pw, password=GOOD)
    assert out["hosts"] == ["my-pc.tail1234.ts.net"]
    assert auth.check_password(GOOD, auth.load_record(pw))
    st = load_settings(cfg)                                   # still a valid bot config
    assert st.magic == 12345 and st.bot.symbols == ["EURUSD", "USDJPY"] and st.allow_live is False
    assert read_dashboard_section(cfg)["allowed_hosts"] == ["my-pc.tail1234.ts.net"]
    assert (cfg.parent / "config.toml.bak").read_text() == CONFIG
    enable_remote(cfg, "second.tail1234.ts.net", pw)
    enable_remote(cfg, "second.tail1234.ts.net", pw)          # no duplicates
    assert read_dashboard_section(cfg)["allowed_hosts"] == ["my-pc.tail1234.ts.net", "second.tail1234.ts.net"]


def test_disable_remote_clears_hosts(tmp_path, cfg):
    enable_remote(cfg, "my-pc.tail1234.ts.net", tmp_path / "dashboard_auth.json", password=GOOD)
    disable_remote(cfg)
    assert read_dashboard_section(cfg)["allowed_hosts"] == []
    assert load_settings(cfg).magic == 12345


def test_dashboard_section_reader_never_raises(tmp_path):
    assert read_dashboard_section(tmp_path / "missing.toml") == {"allowed_hosts": [], "port": 8765}
    bad = tmp_path / "bad.toml"
    bad.write_text("[dashboard\nnope")
    assert read_dashboard_section(bad)["allowed_hosts"] == []
    odd = tmp_path / "odd.toml"
    odd.write_text('[dashboard]\nallowed_hosts = ["localhost"]\nport = 80\n')
    assert read_dashboard_section(odd) == {"allowed_hosts": [], "port": 8765}


def test_dashboard_edits_never_touch_the_remote_section_or_password(tmp_path, cfg):
    from tb import settings_edit
    enable_remote(cfg, "my-pc.tail1234.ts.net", tmp_path / "dashboard_auth.json", password=GOOD)
    assert settings_edit.apply(cfg, {"risk.risk_per_trade": 0.3})["ok"]
    assert read_dashboard_section(cfg)["allowed_hosts"] == ["my-pc.tail1234.ts.net"]  # survives a save
    for key in ("dashboard.allowed_hosts", "dashboard.port"):
        assert not settings_edit.apply(cfg, {key: "x"})["ok"]                         # not editable there
