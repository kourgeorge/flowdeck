"""
A failed LLM call (or a failed company lookup) must not pin the weaker fallback
keyword list on a ticker for 24h: the fallback is cached only briefly, a run
without company_info skips the LLM and is not cached, and a real LLM list is cached for 24h.
"""

from services import polymarket_keyword_generator as gen

COMPANY = {"name": "NVIDIA", "sector": "Technology"}
LLM_LIST = ["Nvidia", "GPU", "Jensen Huang"]


class _MemStore:
    """In-memory TTL store with a fake clock (advance `now` to expire entries)."""

    def __init__(self):
        self.now = 0.0
        self.data = {}  # key -> (value, expires_at)
        self.sets = []  # (key, value, ttl)

    def get(self, key):
        entry = self.data.get(key)
        if entry is None or self.now >= entry[1]:
            return None
        return entry[0]

    def set(self, key, value, ttl_seconds):
        self.sets.append((key, value, ttl_seconds))
        self.data[key] = (value, self.now + ttl_seconds)


class _FakeLLM:
    """Fails for the first `fail_times` calls, then returns LLM_LIST."""

    def __init__(self, fail_times=0):
        self.calls = 0
        self.fail_times = fail_times

    def __call__(self, ticker_upper, company_info, limit):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("LLM down")
        return list(LLM_LIST)


def _setup(monkeypatch, fail_times=0):
    store = _MemStore()
    llm = _FakeLLM(fail_times)
    monkeypatch.setattr(gen, "_get_store", lambda: store)
    monkeypatch.setattr(gen, "_cache_enabled", lambda: True)
    monkeypatch.setattr(gen, "_generate_via_llm", llm)
    monkeypatch.setattr(
        gen.polymarket_narrative_mapper,
        "map_ticker_to_narratives",
        lambda ticker, info: ["semiconductor"],
    )
    return store, llm


def test_llm_failure_then_recovery_uses_llm_again(monkeypatch):
    store, llm = _setup(monkeypatch, fail_times=1)

    first = gen.generate_search_keywords("NVDA", COMPANY)
    assert first == ["semiconductor"]

    # Past the short fallback TTL but far inside the 24h one.
    store.now += 301
    second = gen.generate_search_keywords("NVDA", COMPANY)
    assert llm.calls == 2
    assert "Jensen Huang" in second and "NVDA" in second


def test_fallback_cached_for_at_most_five_minutes(monkeypatch):
    store, _ = _setup(monkeypatch, fail_times=99)

    gen.generate_search_keywords("NVDA", COMPANY)

    assert len(store.sets) == 1
    key, value, ttl = store.sets[0]
    assert key == "polymarket_keywords:NVDA"
    assert value == ["semiconductor"]
    assert 0 < ttl <= 300


def test_no_company_info_is_not_cached_and_skips_llm(monkeypatch):
    store, llm = _setup(monkeypatch)

    first = gen.generate_search_keywords("NVDA", None)
    second = gen.generate_search_keywords("NVDA", {})

    assert first == second == ["semiconductor"]
    assert store.sets == []
    assert llm.calls == 0


def test_llm_success_cached_for_24h(monkeypatch):
    store, llm = _setup(monkeypatch)

    first = gen.generate_search_keywords("NVDA", COMPANY)
    second = gen.generate_search_keywords("NVDA", COMPANY)

    assert first == second
    assert llm.calls == 1
    assert [ttl for _, _, ttl in store.sets] == [86400]


def test_cache_failure_does_not_break_endpoint(monkeypatch):
    _, llm = _setup(monkeypatch)

    def _boom():
        raise RuntimeError("cache down")

    monkeypatch.setattr(gen, "_get_store", _boom)

    assert "Jensen Huang" in gen.generate_search_keywords("NVDA", COMPANY)
    assert llm.calls == 1
