"""FallbackLLM без сети: основная и запасная модели — заглушки."""
import httpx
import openai
import pytest

from llm import FallbackLLM, Response

REQUEST = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")


class Ok:
    model = "ok-model"

    def generate(self, messages, tools=None):
        return Response(content="ok", model=self.model)


class Fails:
    model = "slow-model"

    def __init__(self, error):
        self.error = error

    def generate(self, messages, tools=None):
        raise self.error


def test_primary_answers():
    r = FallbackLLM(Ok(), Fails(AssertionError("must not be called"))).generate([])
    assert r.model == "ok-model" and not r.fallback


@pytest.mark.parametrize("error", [
    openai.APITimeoutError(request=REQUEST),
    openai.APIConnectionError(request=REQUEST),
])
def test_fallback_on_provider_failure(error):
    r = FallbackLLM(Fails(error), Ok()).generate([])
    assert r.fallback and r.model == "ok-model"


def test_bad_request_is_not_hidden():
    error = openai.BadRequestError("bad", response=httpx.Response(400, request=REQUEST), body=None)
    with pytest.raises(openai.BadRequestError):  # у запасной модели такой же запрос упал бы так же
        FallbackLLM(Fails(error), Ok()).generate([])