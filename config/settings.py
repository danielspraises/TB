"""Server environment (secrets and infrastructure only).

Behaviour (risk caps, pairs, models, live-trading permission) is NOT here: the superadmin edits it
in the web console and it is stored in the database.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from config import load_pairs  # noqa: F401  (re-exported for convenience)

LIVE_ARM_PHRASE = "YES_I_UNDERSTAND"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False)

    # Optional: only needed when the superadmin switches the AI mode to "claude" (paid API usage)
    anthropic_api_key: SecretStr = SecretStr("")
    # Fernet key that encrypts users' broker tokens at rest:  python main.py --generate-key
    app_encryption_key: SecretStr

    # Shared market-data feed (one OANDA account; read-only use, practice is fine)
    data_broker: Literal["oanda", "ctrader", "metaapi", "sim"] = "oanda"
    oanda_data_token: SecretStr = SecretStr("")
    oanda_data_account_id: str = ""
    oanda_data_env: Literal["practice", "live"] = "practice"

    # cTrader Open API app (registered by the superadmin at the Spotware Open API site) - also used for users' "Connect with cTrader"
    ctrader_client_id: str = ""
    ctrader_client_secret: SecretStr = SecretStr("")
    # MetaApi (cloud MT4/MT5). One token serves every user's MT account; accounts are billed to the MetaApi owner.
    metaapi_token: SecretStr = SecretStr("")
    # price feed when DATA_BROKER=metaapi (create with:  python main.py --metaapi-feed)
    metaapi_data_account_id: str = ""
    metaapi_data_env: Literal["practice", "live"] = "practice"
    # data feed login when DATA_BROKER=ctrader (create with:  python main.py --ctrader-token)
    ctrader_data_access_token: SecretStr = SecretStr("")
    ctrader_data_refresh_token: SecretStr = SecretStr("")
    ctrader_data_account_id: str = ""
    ctrader_data_env: Literal["practice", "live"] = "practice"

    telegram_bot_token: SecretStr = SecretStr("")
    telegram_bot_name: str = ""

    # Live (real-money) accounts are refused unless this equals YES_I_UNDERSTAND
    # AND the superadmin enables "allow live" in the console AND the user acknowledges.
    live_trading_armed: str = ""

    # Web console
    web_host: str = "127.0.0.1"
    web_port: int = Field(default=8080, ge=1, le=65535)
    public_base_url: str = "http://127.0.0.1:8080"  # used in invite links
    cookie_secure: bool = False  # set true behind HTTPS (strongly recommended for anything but localhost)

    pairs_file: str = "config/pairs.yaml"
    database_path: str = "data/fx_agent.db"
    econ_calendar_url: str = ""
    reconcile_interval_seconds: int = Field(default=60, ge=10)
    log_level: str = "INFO"

    @property
    def ctrader_configured(self) -> bool:
        return bool(self.ctrader_client_id and self.ctrader_client_secret.get_secret_value())

    @property
    def ctrader_redirect_uri(self) -> str:
        return self.public_base_url.rstrip("/") + "/api/ctrader/callback"

    @property
    def live_armed(self) -> bool:
        return self.live_trading_armed == LIVE_ARM_PHRASE


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
