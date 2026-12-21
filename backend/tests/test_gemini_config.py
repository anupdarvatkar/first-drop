"""Gemini backend selection (D-011): Vertex AI with ADC, or a Gemini API key."""

from typing import Any

import pytest
from google.genai import types

from app.config import Settings
from app.llm import gemini
from app.llm.gemini import UnavailableLLM, describe_backend, make_genai_client
from app.main import _make_llm


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace genai.Client so no credentials or network are touched; record its kwargs."""
    calls: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(kwargs)

    monkeypatch.setattr(gemini.genai, "Client", FakeClient)
    return calls


def test_defaults_are_api_key_mode_in_us_central1() -> None:
    s = _settings()
    assert s.google_genai_use_vertexai is False
    assert s.google_cloud_location == "us-central1"


def test_nothing_configured_is_an_error() -> None:
    assert "GOOGLE_API_KEY" in (_settings().gemini_config_error() or "")


def test_api_key_mode_is_valid() -> None:
    assert _settings(google_api_key="k").gemini_config_error() is None


def test_vertex_requires_project() -> None:
    s = _settings(google_genai_use_vertexai=True)
    assert "GOOGLE_CLOUD_PROJECT" in (s.gemini_config_error() or "")


def test_vertex_requires_location() -> None:
    s = _settings(
        google_genai_use_vertexai=True, google_cloud_project="p", google_cloud_location=""
    )
    assert "GOOGLE_CLOUD_LOCATION" in (s.gemini_config_error() or "")


def test_vertex_does_not_need_api_key() -> None:
    s = _settings(google_genai_use_vertexai=True, google_cloud_project="p")
    assert s.gemini_config_error() is None


def test_vertex_client_gets_project_and_location(fake_client: list[dict[str, Any]]) -> None:
    make_genai_client(
        _settings(
            google_genai_use_vertexai=True,
            google_cloud_project="proj",
            google_cloud_location="europe-west1",
            google_api_key="ignored",
        )
    )
    assert fake_client == [{"vertexai": True, "project": "proj", "location": "europe-west1"}]


def test_api_key_client(fake_client: list[dict[str, Any]]) -> None:
    make_genai_client(_settings(google_api_key="k"))
    assert fake_client == [{"api_key": "k"}]


def test_make_client_refuses_bad_config(fake_client: list[dict[str, Any]]) -> None:
    with pytest.raises(ValueError):
        make_genai_client(_settings(google_genai_use_vertexai=True))
    assert fake_client == []


def test_describe_backend_has_no_secrets() -> None:
    assert describe_backend(_settings(google_api_key="secret")) == {"backend": "gemini-api"}
    vertex = _settings(google_genai_use_vertexai=True, google_cloud_project="p")
    assert describe_backend(vertex) == {
        "backend": "vertex",
        "project": "p",
        "location": "us-central1",
    }


def test_unconfigured_app_falls_back() -> None:
    assert isinstance(_make_llm(_settings()), UnavailableLLM)


def test_credential_failure_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**_: Any) -> None:
        raise RuntimeError("no application default credentials")

    monkeypatch.setattr(gemini.genai, "Client", boom)
    s = _settings(google_genai_use_vertexai=True, google_cloud_project="p")
    assert isinstance(_make_llm(s), UnavailableLLM)


def test_configured_app_uses_gemini(fake_client: list[dict[str, Any]]) -> None:
    llm = _make_llm(_settings(google_genai_use_vertexai=True, google_cloud_project="p"))
    assert isinstance(llm, gemini.GeminiClient)
    assert llm.model == "gemini-2.5-flash"


class _FakeModels:
    """Stands in for genai.Client().aio.models: streams one chunk, or fails."""

    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.calls = 0

    async def generate_content_stream(self, **_: Any) -> Any:
        self.calls += 1
        if self.fail:
            raise RuntimeError("503 unavailable")

        async def chunks() -> Any:
            yield types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(role="model", parts=[types.Part(text="Hi")])
                    )
                ]
            )

        return chunks()


def _gemini_with(models: _FakeModels) -> gemini.GeminiClient:
    client = type("Client", (), {})()
    client.aio = type("Aio", (), {"models": models})()
    return gemini.GeminiClient(client, model="m")


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        gemini, "log_event", lambda event, level=0, **f: recorded.append((event, f))
    )
    return recorded


async def test_warm_up_logs_success(events: list) -> None:
    models = _FakeModels(fail=False)
    await _gemini_with(models).warm_up()
    assert models.calls == 1
    warm = [f for e, f in events if e == "llm_warmup"]
    assert warm[0]["outcome"] == "ok" and warm[0]["ms"] >= 0


async def test_warm_up_failure_is_logged_not_raised(events: list) -> None:
    models = _FakeModels(fail=True)
    await _gemini_with(models).warm_up()  # must not raise
    assert models.calls == 2  # stream() retries once
    assert [f["outcome"] for e, f in events if e == "llm_warmup"] == ["failed"]


def test_app_startup_warms_gemini(events: list) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    models = _FakeModels(fail=False)
    with TestClient(create_app(_settings(), llm=_gemini_with(models))):
        pass
    assert models.calls == 1


def test_app_startup_skips_warm_up_without_gemini() -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(_settings(), llm=UnavailableLLM())) as client:
        assert client.get("/healthz").status_code == 200
