import httpx
import pytest

from app.config import settings
from app.services.conversational import conversational_engine

@pytest.mark.asyncio
async def test_gemini_timeout_falls_through_to_next_model(monkeypatch):
    calls = []

    async def fake_post(self, url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow model")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Hi there."}]}}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")

    reply = await conversational_engine._query_external_llm("hi", [], "prompt", 0.5)
    assert reply == "Hi there."
    assert len(calls) == 2  # stalled flash-lite is retried once


@pytest.mark.asyncio
async def test_research_answer_uses_llm_and_falls_back_to_headlines(monkeypatch):
    from app.services.tech_intelligence.classifier import tech_classifier
    from app.services.tech_intelligence.orchestrator import tech_orchestrator
    from app.services.tech_intelligence.search.base import SearchResult

    sources = [SearchResult(title="Python 3.14 released", url="https://python.org", snippet="New release.", publisher="python.org")]
    seen = {}

    async def llm(query, history, prompt, temperature):
        seen["prompt"] = prompt
        return "Python 3.14 is the latest release."

    monkeypatch.setattr(conversational_engine, "_query_external_llm", llm)
    assert await tech_orchestrator._llm_research_answer("latest python?", sources, None) == "Python 3.14 is the latest release."
    assert "Python 3.14 released" in seen["prompt"]

    async def no_llm(*args):
        return None

    monkeypatch.setattr(conversational_engine, "_query_external_llm", no_llm)
    assert await tech_orchestrator._llm_research_answer("latest python?", sources, None) is None
    fallback = tech_orchestrator._synthesize_research_answer("latest python?", sources, tech_classifier.classify("latest python?"))
    assert "Python 3.14 released" in fallback
