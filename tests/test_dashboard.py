import base64
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from tb import settings_edit
from tb.config import load_settings
from tb.dashboard.server import DashboardApp as _RealApp
from tb.dashboard.server import make_server
from tb.status import StatusWriter
from tests.test_status import NOW, build

def DashboardApp(*args, **kwargs):  # noqa: N802 - never pick up a real password file from the cwd
    kwargs.setdefault("password_file", "no-such-dir/dashboard_auth.json")
    return _RealApp(*args, **kwargs)


CONFIG = """[bot]
mode = "auto"
symbols = ["EURUSD", "USDJPY"]
timeframe = "H4"
dry_run = true
allow_live = false
magic = 12345

[strategy]
ema_period = 200

[risk]
risk_per_trade = 0.005
max_open_risk = 0.03
daily_loss_limit = 0.02
max_drawdown = 0.10

[backtest]
spread = 0.0002
"""


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(CONFIG)
    return p


# ---- settings editor -------------------------------------------------------

def test_view_shows_effective_values_in_friendly_units(cfg):
    view = settings_edit.get_view(cfg)
    vals = {f["key"]: f["value"] for f in view["fields"]}
    assert vals["risk.risk_per_trade"] == 0.5          # percent, not 0.005
    assert vals["risk.max_drawdown"] == 10.0
    assert vals["bot.symbols"] == "EURUSD, USDJPY"
    assert vals["bot.mode"] == "auto" and vals["bot.dry_run"] is True
    assert vals["strategy.stop_atr"] == 2.0            # default filled in
    assert view["locked"] == {"allow_live": False}


def test_apply_saves_converts_units_and_preserves_everything_else(cfg):
    result = settings_edit.apply(cfg, {"risk.risk_per_trade": 0.25, "bot.mode": "manual",
                                       "bot.symbols": "eurusd, gbpusd"})
    assert result["ok"], result
    st = load_settings(cfg)
    assert st.risk.risk_per_trade == 0.0025 and st.mode == "manual"
    assert st.bot.symbols == ["EURUSD", "GBPUSD"]
    # untouched, non-editable values survive the rewrite
    assert st.magic == 12345 and st.allow_live is False and st.backtest.spread == 0.0002
    assert (cfg.parent / "config.toml.bak").read_text() == CONFIG
    assert not (cfg.parent / "config.toml.new").exists()


def test_allow_live_and_unknown_keys_cannot_be_changed(cfg):
    for key in ("bot.allow_live", "bot.magic", "backtest.spread", "bot.nonsense", "allow_live"):
        result = settings_edit.apply(cfg, {key: True})
        assert not result["ok"] and key in result["errors"], key
    assert load_settings(cfg).allow_live is False
    assert cfg.read_text() == CONFIG  # nothing was written


@pytest.mark.parametrize("key,value", [
    ("risk.risk_per_trade", 50),        # 50% per trade
    ("risk.risk_per_trade", -1),
    ("risk.risk_per_trade", "abc"),
    ("risk.risk_per_trade", float("nan")),
    ("risk.risk_per_trade", True),
    ("risk.max_positions", 2.5),
    ("bot.mode", "turbo"),
    ("bot.dry_run", "yes"),
    ("bot.symbols", ""),
    ("bot.symbols", "EUR USD!, <script>"),
    ("bot.symbols", "EURUSD, eurusd"),
])
def test_bad_values_are_rejected_with_a_reason_and_nothing_is_saved(cfg, key, value):
    result = settings_edit.apply(cfg, {key: value})
    assert not result["ok"] and result["errors"].get(key)
    assert cfg.read_text() == CONFIG


def test_cross_field_problems_are_caught_by_the_real_validator(cfg):
    # daily loss limit above the drawdown limit is rejected by load_settings
    result = settings_edit.apply(cfg, {"risk.daily_loss_limit": 9.0, "risk.max_drawdown": 5.0})
    assert not result["ok"] and "daily_loss_limit" in result["errors"]["_general"]
    assert cfg.read_text() == CONFIG


def test_apply_without_config_explains_what_to_do(tmp_path):
    result = settings_edit.apply(tmp_path / "config.toml", {"bot.mode": "auto"})
    assert not result["ok"] and "setup.bat" in result["errors"]["_general"]
    assert "setup.bat" in settings_edit.get_view(tmp_path / "config.toml")["error"]


def test_dump_toml_round_trips_every_editable_field(cfg):
    for f in settings_edit.FIELDS:
        view = {x["key"]: x["value"] for x in settings_edit.get_view(cfg)["fields"]}
        assert settings_edit.apply(cfg, {f.key: view[f.key]})["ok"], f.key


# ---- web server -------------------------------------------------------------

@pytest.fixture
def served(tmp_path, cfg):
    broker, bot, rt = build(tmp_path)
    bot.config_hash = settings_edit.config_hash(cfg)
    bot.step(datetime.now(timezone.utc))
    app = DashboardApp(runtime_dir=rt, config_path=cfg, pause_file=tmp_path / "PAUSE",
                       kill_file=tmp_path / "KILL")
    server = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{server.server_address[1]}", tmp_path
    server.shutdown(); server.server_close()


def call(url, method="GET", body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def post(app, base, path, body, token=True, ctype="application/json", host=None):
    headers = {"Content-Type": ctype}
    if token:
        headers["X-TB-Token"] = app.token
    if host:
        headers["Host"] = host
    return call(base + path, "POST", body, headers)


def test_page_is_served_with_token_and_strict_headers(served):
    app, base, _ = served
    status, body, headers = call(base + "/")
    page = body.decode()
    assert status == 200 and app.token in page and "__TOKEN__" not in page
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY"


def test_state_endpoint_reports_a_running_bot(served):
    _, base, _ = served
    status, body, _ = call(base + "/api/state")
    state = json.loads(body)
    assert status == 200 and state["status"]["state"] == "running"
    assert state["status"]["account"]["equity"] == 10_000
    assert state["events"] and state["config_changed"] is False


def test_config_change_is_flagged_until_restart(served, cfg):
    app, base, _ = served
    r = post(app, base, "/api/settings", {"values": {"risk.risk_per_trade": 0.3}})
    assert r[0] == 200 and json.loads(r[1])["restart_needed"] is True
    assert json.loads(call(base + "/api/state")[1])["config_changed"] is True


def test_post_without_token_or_json_is_refused(served):
    app, base, tmp = served
    assert post(app, base, "/api/pause", {}, token=False)[0] == 403
    assert post(app, base, "/api/pause", {}, ctype="text/plain")[0] == 400
    assert not (tmp / "PAUSE").exists()


def test_foreign_host_header_is_refused_dns_rebinding(served):
    app, base, _ = served
    assert call(base + "/api/state", headers={"Host": "evil.example.com"})[0] == 403
    assert post(app, base, "/api/pause", {}, host="evil.example.com")[0] == 403
    assert call(base + "/api/state", headers={"Host": "localhost:8765"})[0] == 200


def test_pause_resume_and_kill_controls(served):
    app, base, tmp = served
    s = json.loads(post(app, base, "/api/pause", {})[1])
    assert (tmp / "PAUSE").exists() and s["pause_requested"] is True
    s = json.loads(post(app, base, "/api/resume", {})[1])
    assert not (tmp / "PAUSE").exists() and s["pause_requested"] is False
    assert post(app, base, "/api/kill", {})[0] == 400            # no confirmation
    assert not (tmp / "KILL").exists()
    s = json.loads(post(app, base, "/api/kill", {"confirm": True})[1])
    assert (tmp / "KILL").exists() and s["kill_pending"] is True


def test_settings_endpoint_returns_errors_as_422(served):
    app, base, _ = served
    status, body, _ = post(app, base, "/api/settings", {"values": {"bot.allow_live": True}})
    assert status == 422 and "bot.allow_live" in json.loads(body)["errors"]


def test_password_protects_everything(tmp_path, cfg):
    app = DashboardApp(runtime_dir=tmp_path / "rt", config_path=cfg, password="s3cret")
    ok = "Basic " + base64.b64encode(b"me:s3cret").decode()
    bad = "Basic " + base64.b64encode(b"me:wrong").decode()
    host = {"Host": "127.0.0.1:8765"}
    assert app.handle("GET", "/api/state", host)[0] == 401
    assert app.handle("GET", "/api/state", {**host, "Authorization": bad})[0] == 401
    assert app.handle("GET", "/api/state", {**host, "Authorization": ok})[0] == 200


def test_refuses_to_listen_publicly_without_a_password(tmp_path, cfg):
    with pytest.raises(SystemExit):
        make_server(DashboardApp(runtime_dir=tmp_path, config_path=cfg), "0.0.0.0", 0)
    srv = make_server(DashboardApp(runtime_dir=tmp_path, config_path=cfg, password="x"), "0.0.0.0", 0)
    srv.server_close()


def test_hostile_text_in_events_stays_data_not_markup(tmp_path, cfg):
    rt = tmp_path / "rt"
    StatusWriter(rt).event("error", "<img src=x onerror=alert(1)>", now=NOW)
    app = DashboardApp(runtime_dir=rt, config_path=cfg)
    status, _, body = app.handle("GET", "/api/state", {"Host": "localhost"})
    assert json.loads(body)["events"][0]["msg"] == "<img src=x onerror=alert(1)>"
    page = app.handle("GET", "/", {"Host": "localhost"})[2].decode()
    assert "innerHTML" not in page  # the page never builds markup from data


def test_stale_bot_is_reported_through_the_api(tmp_path, cfg):
    _, bot, rt = build(tmp_path)
    bot.step(datetime.now(timezone.utc) - timedelta(hours=1))
    app = DashboardApp(runtime_dir=rt, config_path=cfg)
    state = json.loads(app.handle("GET", "/api/state", {"Host": "localhost"})[2])
    assert state["status"]["state"] == "stale" and state["status"]["heartbeat_age"] >= 3600
