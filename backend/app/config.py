"""Application settings (SPEC section 15), loaded from env and the repo-root .env file.

Phase 0: every field is optional so the app starts without a filled-in .env.
Strict validation (e.g. voice/provider allowlist, SPEC 5.3) is added in Phase 1.
"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    public_base_url: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_phone_number: str = ""
    twilio_api_key_sid: str = ""
    twilio_api_key_secret: str = ""
    twilio_twiml_app_sid: str = ""
    google_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    courier_tts_provider: str = "ElevenLabs"
    courier_voice: str = ""
    recipient_tts_provider: str = "ElevenLabs"
    recipient_voice: str = ""
    demo_recipient_phone: str = ""
    allowed_outbound_numbers: str = ""
    dashboard_token: str = ""
    high_value_eur: int = 500
    ring_timeout_s: int = 25
    recipient_leg_max_s: int = 90
    courier_wait_update_s: int = 10
    max_courier_wait_s: int = 120
    judge_calls_per_number_per_day: int = 3
    judge_calls_global_per_hour: int = 20
    judge_calls_global_per_day: int = 100

    @property
    def allowed_outbound_list(self) -> list[str]:
        return [n.strip() for n in self.allowed_outbound_numbers.split(",") if n.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
