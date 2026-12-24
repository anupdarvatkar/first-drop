"""Application settings (SPEC section 15), loaded from env and the repo-root .env file.

Secrets are optional so the app starts without a filled-in .env; anything that needs them
fails closed (e.g. Twilio signature checks reject every request without an auth token).
Voice configuration is validated at startup (SPEC 5.3): see `voice_config_errors`.
"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]

# Conversation Relay TTS providers and the voices we have checked against Twilio's voice
# configuration docs. An invalid provider/voice pair ends the call with error 64101, so
# anything not listed here is refused at startup. Empty voice = Twilio's default voice.
# ElevenLabs voice strings may carry model/tuning suffixes (VOICE_ID-MODEL-SPEED_STAB_SIM);
# only the VOICE_ID part is checked.
VOICE_ALLOWLIST: dict[str, set[str]] = {
    "ElevenLabs": {"UgBBYS2sOqTuMpoF3BR0", "21m00Tcm4TlvDq8ikWAM"},
    "Google": {"en-US-Chirp3-HD-Aoede"},
    "Amazon": {"Joanna-Neural"},
}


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
    # Gemini auth (D-011): Vertex AI with Application Default Credentials when
    # GOOGLE_GENAI_USE_VERTEXAI is true, otherwise the Gemini Developer API with GOOGLE_API_KEY.
    google_genai_use_vertexai: bool = False
    google_cloud_project: str = ""
    google_cloud_location: str = "us-central1"
    google_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    # 0 = no thinking (lowest latency); -1 = leave the model's default.
    gemini_thinking_budget: int = 0
    courier_tts_provider: str = "ElevenLabs"
    courier_voice: str = ""
    recipient_tts_provider: str = "ElevenLabs"
    recipient_voice: str = ""
    # SQLite file (D-014); relative paths are resolved from the repo root.
    database_path: str = "backend/firstdrop.db"
    demo_recipient_phone: str = ""
    allowed_outbound_numbers: str = ""
    dashboard_token: str = ""
    high_value_eur: int = 500
    ring_timeout_s: float = 25
    recipient_leg_max_s: float = 90
    # Under 10 s so a progress line plus its playback keeps courier silence below 10 s.
    courier_wait_update_s: float = 8
    max_courier_wait_s: float = 120
    judge_calls_per_number_per_day: int = 3
    judge_calls_global_per_hour: int = 20
    judge_calls_global_per_day: int = 100

    @property
    def database_file(self) -> Path:
        path = Path(self.database_path)
        return path if path.is_absolute() else REPO_ROOT / path

    @property
    def allowed_outbound_list(self) -> list[str]:
        return [n.strip() for n in self.allowed_outbound_numbers.split(",") if n.strip()]

    @property
    def base_url(self) -> str:
        return self.public_base_url.rstrip("/")

    def public_url(self, path: str, query: str = "") -> str:
        """Absolute public URL for a path, as Twilio sees it (used for signatures)."""
        url = f"{self.base_url}{path}"
        return f"{url}?{query}" if query else url

    @property
    def ws_relay_url(self) -> str:
        base = self.base_url
        if base.startswith("https://"):
            base = "wss://" + base.removeprefix("https://")
        elif base.startswith("http://"):
            base = "ws://" + base.removeprefix("http://")
        return f"{base}/ws/relay"

    def gemini_config_error(self) -> str | None:
        """Why Gemini can't be used with this config, or None if it can."""
        if self.google_genai_use_vertexai:
            if not self.google_cloud_project:
                return "GOOGLE_GENAI_USE_VERTEXAI is true but GOOGLE_CLOUD_PROJECT is not set"
            if not self.google_cloud_location:
                return "GOOGLE_GENAI_USE_VERTEXAI is true but GOOGLE_CLOUD_LOCATION is not set"
            return None
        if not self.google_api_key:
            return "set GOOGLE_API_KEY, or GOOGLE_GENAI_USE_VERTEXAI=true with GOOGLE_CLOUD_PROJECT"
        return None

    def voice_config_errors(self) -> list[str]:
        errors = []
        for leg, provider, voice in (
            ("courier", self.courier_tts_provider, self.courier_voice),
            ("recipient", self.recipient_tts_provider, self.recipient_voice),
        ):
            allowed = VOICE_ALLOWLIST.get(provider)
            if allowed is None:
                errors.append(f"{leg}: unknown TTS provider {provider!r}")
                continue
            if not voice:
                continue
            voice_id = voice.split("-", 1)[0] if provider == "ElevenLabs" else voice
            if voice_id not in allowed:
                errors.append(f"{leg}: voice {voice!r} not in allowlist for {provider}")
        return errors


@lru_cache
def get_settings() -> Settings:
    return Settings()
