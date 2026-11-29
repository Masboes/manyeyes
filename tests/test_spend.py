from __future__ import annotations

import asyncio
import datetime as dt

import httpx
import pytest

from manyeyes import alerts
from manyeyes.config import ConfigError, validate
from manyeyes.engine.models import SynthRun, Usage
from manyeyes.spend import cost, key_alert, key_problem, parse_prices, period, spend_alerts, spend_view
from manyeyes.store.db import Store

URL = "https://ntfy.example/topic-abc"


def ts(*a) -> float:
    return dt.datetime(*a, tzinfo=dt.UTC).timestamp()


def run(inp, out, cached=None, model="gpt-6.2-sol", outcome="success", detail=""):
    return SynthRun(model, outcome, text="x", failure_detail=detail,
                    usage=Usage(input_tokens=inp, cached_input_tokens=cached, output_tokens=out))


def test_period_starts_on_the_day():
    assert period(2, ts(2026, 11, 29, 20)) == (ts(2026, 11, 2), ts(2026, 12, 2))
    assert period(2, ts(2026, 12, 1, 23)) == (ts(2026, 11, 2), ts(2026, 12, 2))
    assert period(2, ts(2026, 12, 2, 0)) == (ts(2026, 12, 2), ts(2027, 1, 2))
    assert period(2, ts(2026, 1, 1)) == (ts(2025, 12, 2), ts(2026, 1, 2))


def test_cost_prices_cached_tokens_lower():
    price = (2.0, 0.1, 10.0)
    assert cost(price, 1_000_000, 0, 0) == pytest.approx(2.0)
    assert cost(price, 1_000_000, 1_000_000, 0) == pytest.approx(0.1)
    assert cost(price, 7571, 0, 1904) == pytest.approx(0.03418, abs=1e-5)


def test_prices_parse_and_bad_ones_are_refused(settings):
    assert parse_prices(["m-1.2=2/0.1/10"]) == {"m-1.2": (2.0, 0.1, 10.0)}
    for bad in ({"spend.prices": ["gpt=2/10"]}, {"spend.since": "29-11-2026"},
                {"spend.period_day": 29}, {"spend.budget_usd": -1}, {"spend.warn_percent": 101}):
        with pytest.raises(ConfigError):
            validate(settings.with_layer("flag", bad))


def _store(tmp_path, rows):
    store = Store(tmp_path / "a.db")
    for when, r in rows:
        store.record_synth(None, r)
        store._write("UPDATE synth_runs SET created_at=? "
                     "WHERE rowid=(SELECT MAX(rowid) FROM synth_runs)", (when,))
    return store


def test_spend_counts_this_period_from_since(settings, tmp_path):
    store = _store(tmp_path, [
        (ts(2026, 11, 1), run(1_000_000, 0)),             # an earlier period
        (ts(2026, 11, 20), run(1_000_000, 0)),            # before spend.since
        (ts(2026, 11, 29, 21), run(1_000_000, 100_000)),  # $2 + $1
        (ts(2026, 11, 29, 22), run(500_000, 0, cached=500_000)),   # $0.05
        (ts(2026, 11, 29, 22), run(1000, 0, model="other")),       # no price
        (ts(2026, 11, 29, 23), run(None, None, outcome="error", detail="x")),  # no tokens
    ])
    s = settings.with_layer("flag", {"spend.period_day": 2, "spend.since": "2026-11-29",
                                     "spend.budget_usd": 100})
    v = spend_view(store, s, now=ts(2026, 11, 30))
    assert v["period"]["counted_from"] == ts(2026, 11, 29)
    src = v["sources"][0]
    assert src["usd"] == pytest.approx(3.05) and src["runs"] == 3 and src["unpriced_runs"] == 1
    assert v["total_usd"] == pytest.approx(3.05) and v["level"] == "ok"
    v = spend_view(store, s.with_layer("flag", {"spend.since": ""}), now=ts(2026, 11, 30))
    assert v["total_usd"] == pytest.approx(5.05)


def test_key_problems_are_named():
    assert key_problem("OpenAI API error: AuthenticationError: Error code: 401 - x") == "refused"
    assert key_problem("OpenAI API error: RateLimitError: ... 'insufficient_quota' ...") == "no_credit"
    assert key_problem("OpenAI API error: APITimeoutError") is None


def _recorder():
    got: list[httpx.Request] = []

    def handle(req):
        got.append(req)
        return httpx.Response(200)
    return got, httpx.MockTransport(handle)


@pytest.fixture
def sent(monkeypatch):
    got, tr = _recorder()
    real = alerts.send

    async def send(settings, title, body, **kw):
        return await real(settings, title, body, transport=tr, retry_gap_s=0)
    monkeypatch.setattr(alerts, "send", send)
    return got


def test_spend_alerts_once_per_level_per_period(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 8_500_000))])   # $85
    s = settings.with_layer("flag", {"alerts.url": URL, "spend.period_day": 2,
                                     "spend.budget_usd": 100})
    now = ts(2026, 11, 30)
    assert asyncio.run(spend_alerts(store, s, now)) == 1
    assert asyncio.run(spend_alerts(store, s, now)) == 0
    assert "of $100" in sent[0].headers["Title"]
    store.record_synth(None, run(0, 2_000_000))   # $105
    assert asyncio.run(spend_alerts(store, s, now)) == 1
    assert "budget $100 reached" in sent[1].headers["Title"]
    # A new period: the records of the old one go, and nothing is spent yet.
    assert asyncio.run(spend_alerts(store, s, ts(2026, 12, 3))) == 0
    assert not [k for k in store.alert_states() if k[0] == "spend"]


def test_a_jump_past_the_budget_sends_one_alert(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 12_000_000))])
    s = settings.with_layer("flag", {"alerts.url": URL, "spend.budget_usd": 100})
    assert asyncio.run(spend_alerts(store, s, ts(2026, 11, 30))) == 1
    assert asyncio.run(spend_alerts(store, s, ts(2026, 11, 30))) == 0
    assert "reached" in sent[0].headers["Title"]


def test_no_budget_no_spend_alert(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 50_000_000))])
    s = settings.with_layer("flag", {"alerts.url": URL})
    assert asyncio.run(spend_alerts(store, s, ts(2026, 11, 30))) == 0
    assert spend_view(store, s, now=ts(2026, 11, 30))["level"] == "none"


def test_key_alert_once_until_a_success(settings, tmp_path, sent):
    store = Store(tmp_path / "a.db")
    s = settings.with_layer("flag", {"alerts.url": URL})
    bad = run(None, None, outcome="error",
              detail="OpenAI API error: AuthenticationError: Error code: 401 - bad key")
    store.record_synth(None, bad)
    assert asyncio.run(key_alert(store, s, bad))
    assert not asyncio.run(key_alert(store, s, bad))
    assert "401" in sent[0].headers["Title"]
    assert spend_view(store, s)["key"]["problem"] == "refused"
    ok = run(10, 10)
    store.record_synth(None, ok)
    assert not asyncio.run(key_alert(store, s, ok))
    assert spend_view(store, s)["key"]["problem"] is None
    assert asyncio.run(key_alert(store, s, bad))   # refused again: a new alert
    assert len(sent) == 2
