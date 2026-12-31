"""Each job runs on its configured provider, and the OpenAI-compatible
client sends what such a server expects and refuses a cut-off reply."""

import io
import json

import pytest

from config import settings as settings_mod
from config.settings import AIConfig, Settings
from export import commitments, llm, summarizer


@pytest.fixture
def ai(monkeypatch):
    ai = AIConfig(openai_base_url="http://model.test/v1/", openai_model="qwen-test",
                  openai_api_key_env="TEST_MODEL_KEY", tasks={"summary": "openai", "commitments": "openai"})
    monkeypatch.setattr(settings_mod, "_settings", Settings(ai=ai))
    monkeypatch.setenv("TEST_MODEL_KEY", "k-123")
    return ai


@pytest.fixture
def server(monkeypatch):
    """Stands in for the endpoint: records requests, answers with `reply`."""
    class Server:
        requests: list = []
        reply = {"choices": [{"finish_reason": "stop", "message": {"content": " hello ", "reasoning": "thinking"}}]}

        def open(self, req, timeout=None, context=None):
            self.requests.append(req)
            return io.BytesIO(json.dumps(self.reply).encode())
    s = Server()
    s.requests = []
    monkeypatch.setattr(llm.urllib.request, "urlopen", s.open)
    return s


def test_a_job_uses_its_own_provider_else_the_default(ai):
    assert [llm.provider_for(t) for t in ("summary", "commitments", "wiki")] == ["openai", "openai", "claude"]


def test_chat_sends_model_key_and_schema_and_returns_the_text(ai, server):
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    assert llm.openai_chat("hi", max_tokens=50, json_schema=schema) == "hello"
    req = server.requests[0]
    assert req.full_url == "http://model.test/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer k-123"
    body = json.loads(req.data)
    assert body["model"] == "qwen-test" and body["max_tokens"] == 50
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["response_format"]["json_schema"]["schema"] == schema


def test_a_cut_off_or_empty_reply_is_an_error(ai, server):
    server.reply = {"choices": [{"finish_reason": "length", "message": {"content": "half a rep"}}]}
    with pytest.raises(llm.Truncated):
        llm.openai_chat("hi", max_tokens=5)
    server.reply = {"choices": [{"finish_reason": "stop", "message": {"content": None, "reasoning": "only thought"}}]}
    with pytest.raises(RuntimeError, match="empty reply"):
        llm.openai_chat("hi", max_tokens=5)


def test_an_unset_endpoint_says_what_to_set(ai):
    ai.openai_base_url = ""
    with pytest.raises(RuntimeError, match="openai_base_url"):
        llm.openai_chat("hi", max_tokens=5)


def test_the_day_summary_runs_on_the_configured_model(ai, server, monkeypatch):
    monkeypatch.setattr(summarizer, "_build_activity_summary", lambda summary: "ACTIVITY")
    assert summarizer.generate_summary(None) == "hello"
    assert "ACTIVITY" in json.loads(server.requests[0].data)["messages"][0]["content"]


def test_the_commitment_scan_runs_on_the_configured_model(ai, server, monkeypatch):
    server.reply = {"choices": [{"finish_reason": "stop",
                                 "message": {"content": '{"commitments": [], "completed": []}'}}]}
    assert commitments.run_model("units") == {"commitments": [], "completed": []}
    assert json.loads(server.requests[0].data)["response_format"]["json_schema"]["schema"] == commitments.SCHEMA
    with pytest.raises(commitments.Stopped):
        commitments.run_model("units", should_stop=lambda: True)

    ai.tasks = {}
    monkeypatch.setattr(commitments, "run_claude", lambda text, should_stop: {"via": "claude"})
    assert commitments.run_model("units") == {"via": "claude"}
