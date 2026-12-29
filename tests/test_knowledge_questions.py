from unittest.mock import Mock

import pytest

from app.services import knowledge_questions as service


@pytest.mark.parametrize("first", [
    service.LLMClientError("provider response has empty message content"),
    service.LLMClientError("provider returned HTTP 503"),
    "bad json",
    '["没有问号"]',
])
def test_retry_once(monkeypatch, first):
    call = Mock(side_effect=[first, '["下雨咋办？","下雨咋办？","降雨有啥影响？","一直下雨要改期吗？"]'])
    monkeypatch.setattr(service, "generate_text_or_raise", call)
    draft = service.QuestionDraft(content="持续降雨优先改期")
    assert service.suggest_questions(draft) == ["下雨咋办？", "降雨有啥影响？", "一直下雨要改期吗？"]
    assert call.call_count == 2
    for attempt in call.call_args_list:
        assert attempt.kwargs["max_tokens"] == 2048
        assert attempt.kwargs["user_prompt"] == draft.model_dump_json()


@pytest.mark.parametrize("error, attempts", [("provider returned HTTP 401", 1), ("timeout", 2)])
def test_bound_failures(monkeypatch, error, attempts):
    call = Mock(side_effect=service.LLMClientError(error))
    monkeypatch.setattr(service, "generate_text_or_raise", call)
    with pytest.raises(ValueError, match="unavailable"):
        service.suggest_questions(service.QuestionDraft(content="测试"))
    assert call.call_count == attempts
