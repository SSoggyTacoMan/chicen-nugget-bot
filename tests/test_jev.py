import asyncio
from types import SimpleNamespace

from bot.ai.jev import Jev, parse_answers


def test_parse_noul_choice_and_score():
    payload = {
        "answers": {
            "is_urgent": {"type": "noul", "noul": 0.92},
            "category": {
                "type": "choice",
                "choice": "billing",
                "probabilities": {"billing": 0.87, "bug": 0.09, "other": 0.04},
                "confidence": 0.87,
            },
            "anger": {
                "type": "score",
                "score": 1.4,
                "confidence": 0.7,
                "probabilities": {"0": 0.1, "1": 0.4, "2": 0.5},
            },
        }
    }
    answers = parse_answers(payload)
    assert answers["is_urgent"].noul == 0.92
    assert answers["is_urgent"].probability == 0.92
    assert answers["category"].choice == "billing"
    assert answers["category"].confidence == 0.87
    assert answers["anger"].score == 1.4


def test_parse_skips_malformed_entries():
    payload = {
        "answers": {
            "bad_noul": {"type": "noul"},
            "bad_choice": {"type": "choice"},
            "unknown": {"type": "wat"},
            "not_a_dict": "nope",
            "good": {"type": "noul", "noul": 0.4},
        }
    }
    answers = parse_answers(payload)
    assert set(answers) == {"good"}


def test_parse_handles_garbage():
    assert parse_answers(None) == {}
    assert parse_answers({}) == {}
    assert parse_answers({"answers": []}) == {}


def test_parse_rejects_non_finite_numbers():
    nan = float("nan")
    inf = float("inf")
    payload = {
        "answers": {
            "nan_noul": {"type": "noul", "noul": nan},
            "inf_score": {"type": "score", "score": inf},
            "nan_conf": {"type": "choice", "choice": "yes", "confidence": nan},
            "probs": {
                "type": "noul",
                "noul": 0.5,
                "probabilities": {"a": nan, "b": inf, "c": 0.7},
            },
        }
    }
    answers = parse_answers(payload)
    # NaN/inf main values drop the whole entry; a NaN confidence fails closed to 0
    assert set(answers) == {"nan_conf", "probs"}
    assert answers["nan_conf"].confidence == 0.0
    assert answers["probs"].probabilities == {"c": 0.7}


def test_endpoint_defaults_to_gateway_path():
    settings = SimpleNamespace(
        ai_jev_url="", ai_base_url="https://ai.hackclub.com/proxy/v1"
    )
    assert Jev(settings).url == "https://ai.hackclub.com/proxy/v1/jev/systemone"


def test_endpoint_can_be_overridden():
    settings = SimpleNamespace(ai_jev_url="https://example.com/jev/", ai_base_url="ignored")
    assert Jev(settings).url == "https://example.com/jev"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _jev_settings():
    return SimpleNamespace(
        ai_jev_url="https://jev.test/systemone",
        ai_base_url="ignored",
        ai_gate_model="jev-latest",
        ai_api_key="test-key",
        ai_gate_timeout=1.0,
    )




class _StreamResp:
    """Async-CM stand-in for httpx's streaming response; awaits the fake post."""

    def __init__(self, client, url, headers, json):
        self._client = client
        self._url = url
        self._headers = headers
        self._json = json
        self.status_code = 0
        self.headers = {}

    async def __aenter__(self):
        response = await self._client.post(self._url, headers=self._headers, json=self._json)
        self.status_code = response.status_code
        self.headers = response.headers
        self._content = response.content
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        yield self._content


def _patch_post(monkeypatch, status, text="", headers=None):
    import httpx

    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append(url)
            return httpx.Response(
                status, text=text, headers=response_headers,
                request=httpx.Request("POST", url),
            )

        def stream(self, method, url, headers=None, json=None):
            return _StreamResp(self, url, headers, json)

    response_headers = headers or {}
    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    return calls


def test_billing_error_pauses_jev(monkeypatch):
    import asyncio

    calls = _patch_post(monkeypatch, 402, '{"detail":{"error_type":"billing_error"}}')
    clock = _Clock()
    jev = Jev(_jev_settings(), clock=clock)

    assert asyncio.run(jev.ask(state="s", questions={})) is None
    assert len(calls) == 1
    assert "402" in jev.paused_reason

    # Paused: no network call at all.
    assert asyncio.run(jev.ask(state="s", questions={})) is None
    assert len(calls) == 1

    clock.now += 301
    assert jev.paused_reason == ""
    asyncio.run(jev.ask(state="s", questions={}))
    assert len(calls) == 2


def test_rate_limit_uses_retry_after(monkeypatch):
    import asyncio

    _patch_post(monkeypatch, 429, "slow down", headers={"retry-after": "5"})
    clock = _Clock()
    jev = Jev(_jev_settings(), clock=clock)
    asyncio.run(jev.ask(state="s", questions={}))
    assert jev.paused_reason
    clock.now += 6
    assert jev.paused_reason == ""


def test_server_error_does_not_pause(monkeypatch):
    import asyncio

    calls = _patch_post(monkeypatch, 503, "upstream down")
    jev = Jev(_jev_settings(), clock=_Clock())
    asyncio.run(jev.ask(state="s", questions={}))
    asyncio.run(jev.ask(state="s", questions={}))
    assert jev.paused_reason == ""
    assert len(calls) == 2


def test_jev_resumes_by_itself_after_the_pause(monkeypatch):
    import asyncio

    import httpx

    responses = [
        httpx.Response(402, text="no credits"),
        httpx.Response(200, json={"answers": {"safe": {"type": "noul", "noul": 0.9}}}),
    ]
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append(url)
            response = responses.pop(0)
            response.request = httpx.Request("POST", url)
            return response

        def stream(self, method, url, headers=None, json=None):
            return _StreamResp(self, url, headers, json)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    clock = _Clock()
    jev = Jev(_jev_settings(), clock=clock)
    assert asyncio.run(jev.ask(state="s", questions={})) is None
    assert jev.paused_reason
    clock.now += 301
    result = asyncio.run(jev.ask(state="s", questions={}))
    assert result is not None and result.answers["safe"].noul == 0.9
    assert jev.paused_reason == ""
    assert len(calls) == 2


def _chain_settings(**extra):
    return SimpleNamespace(
        ai_jev_url="https://hc.test/jev/systemone",
        ai_base_url="ignored",
        ai_gate_model="jev-latest",
        ai_api_key="hc-key",
        ai_gate_timeout=8.0,
        ai_router_base_url="https://router.test/v1",
        ai_router_api_key="router-key",
        ai_jev_fallback_models=(),
        **extra,
    )


def _patch_routes(monkeypatch, routes):
    """routes: {(url, model): status}; records (url, model) per call."""
    import httpx

    calls = []
    ok = {"answers": {"safe": {"type": "noul", "noul": 0.9}}, "model": "served"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append((url, json["model"]))
            status = routes.get((url, json["model"]), 200)
            return httpx.Response(
                status,
                json=ok if status == 200 else {"error": "x"},
                request=httpx.Request("POST", url),
            )

        def stream(self, method, url, headers=None, json=None):
            return _StreamResp(self, url, headers, json)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    return calls


def test_jev_falls_back_to_oc_then_openrouter(monkeypatch):
    import asyncio

    hc = ("https://hc.test/jev/systemone", "jev-latest")
    oc = ("https://router.test/v1/systemone", "oc/jev-1.13-free")
    orr = ("https://router.test/v1/systemone", "openrouter/typesafe/jev-1.13")

    calls = _patch_routes(monkeypatch, {hc: 402})
    jev = Jev(_chain_settings(), clock=_Clock())
    assert asyncio.run(jev.ask(state="s", questions={})) is not None
    assert calls == [hc, oc]
    # HC is paused; the next call goes straight to the fallback.
    asyncio.run(jev.ask(state="s", questions={}))
    assert calls[2:] == [oc]
    assert jev.paused_reason == ""

    calls = _patch_routes(monkeypatch, {hc: 503, oc: 503})
    jev = Jev(_chain_settings(), clock=_Clock())
    assert asyncio.run(jev.ask(state="s", questions={})) is not None
    assert calls == [hc, oc, orr]

    calls = _patch_routes(monkeypatch, {hc: 503, oc: 503, orr: 503})
    jev = Jev(_chain_settings(), clock=_Clock())
    assert asyncio.run(jev.ask(state="s", questions={})) is None


def test_jev_fallback_off_without_router_or_when_skipped(monkeypatch):
    import asyncio

    from bot.ai.providers import jev_fallbacks

    hc = ("https://hc.test/jev/systemone", "jev-latest")
    base = _chain_settings()
    assert [m for _, _, m in jev_fallbacks(base)] == [
        "oc/jev-1.13-free",
        "openrouter/typesafe/jev-1.13",
    ]
    assert jev_fallbacks(_chain_settings().__class__(**{**vars(base), "ai_router_api_key": ""})) == []
    custom = _chain_settings()
    custom.ai_jev_fallback_models = ("oc/jev-x",)
    assert [m for _, _, m in jev_fallbacks(custom)] == ["oc/jev-x"]

    class Db:
        def kv_get(self, key):
            return {"config:ai_jev_fallback_models": "skip"}.get(key)

    assert jev_fallbacks(base, Db()) == []
    calls = _patch_routes(monkeypatch, {hc: 503})
    from bot.runtime import runtime

    saved = runtime.db
    runtime.db = Db()
    try:
        assert asyncio.run(Jev(base, clock=_Clock()).ask(state="s", questions={})) is None
    finally:
        runtime.db = saved
    assert calls == [hc]


def test_jev_caps_oversized_fallback_response(monkeypatch):
    import httpx

    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append(url)
            return httpx.Response(
                200,
                content=b'{"answers": ' + b"x" * (2_000_000),
                request=httpx.Request("POST", url),
            )

        def stream(self, method, url, headers=None, json=None):
            return _StreamResp(self, url, headers, json)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    jev = Jev(_jev_settings(), clock=_Clock())
    # truncated body is not valid json -> the turn fails closed, never buffers 2MB+
    assert asyncio.run(jev.ask(state="s", questions={})) is None
    assert calls
