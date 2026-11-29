from __future__ import annotations

import asyncio
import datetime as dt

import httpx
import pytest

from manyeyes import alerts
from manyeyes.config import ConfigError, validate
from manyeyes.engine.models import SynthRun, Usage
from manyeyes.spend import check, cost, key_problem, parse_prices, period, spend_view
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
    assert key_problem("OpenAI API error: APIStatusError (HTTP 401): x") == "refused"
    assert key_problem("OpenAI API error: RateLimitError (HTTP 429, insufficient_quota): x") == "no_credit"
    assert key_problem("OpenAI API error: APITimeoutError") is None
    assert key_problem("OpenAI API error: BadRequestError (HTTP 400, billing_hard_limit_reached): x") \
        == "no_credit"
    legacy = ("OpenAI API error: RateLimitError: Error code: 429 - {'error': {'message': 'You "
              "exceeded your current quota', 'type': 'insufficient_quota', 'param': None, "
              "'code': 'insufficient_quota'}}")
    assert key_problem(legacy) == "no_credit"
    long = ("OpenAI API error: RateLimitError: Error code: 429 - {'error': {'message': 'You "
            "exceeded your current quota, please check your plan and billing details. " + "x" * 120
            + "', 'type': 'insufficient_quota', 'param': None, 'co")   # cut at 300
    assert key_problem(long) == "no_credit"
    # The provider's message is never read.
    assert key_problem("OpenAI API error: NotFoundError (HTTP 404, model_not_found): "
                       "the model 'insufficient_quota' does not exist") is None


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


def _add(store, when, r):
    store.record_synth(None, r)
    store._write("UPDATE synth_runs SET created_at=? "
                 "WHERE rowid=(SELECT MAX(rowid) FROM synth_runs)", (when,))


def test_spend_alerts_once_per_level_per_period(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 8_500_000))])   # $85
    s = settings.with_layer("flag", {"alerts.url": URL, "spend.period_day": 2,
                                     "spend.budget_usd": 100})
    now = ts(2026, 11, 30)
    assert asyncio.run(check(store, s, now)) == 1
    assert asyncio.run(check(store, s, now)) == 0
    assert "of $100" in sent[0].headers["Title"]
    _add(store, ts(2026, 11, 29, 22), run(0, 2_000_000))   # $105
    assert asyncio.run(check(store, s, now)) == 1
    assert "budget $100 reached" in sent[1].headers["Title"]
    # A higher budget rearms the alerts, and so does the way back.
    s2 = s.with_layer("flag", {"spend.budget_usd": 110})
    assert asyncio.run(check(store, s2, now)) == 1 and "of $110" in sent[2].headers["Title"]
    assert asyncio.run(check(store, s, now)) == 1 and "reached" in sent[3].headers["Title"]
    # A new period: the records of the old one go, and nothing is spent yet.
    assert asyncio.run(check(store, s, ts(2026, 12, 3))) == 0
    assert not [k for k in store.alert_states() if k[0] == "spend"]


def test_a_jump_past_the_budget_sends_one_alert(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 12_000_000))])
    s = settings.with_layer("flag", {"alerts.url": URL, "spend.budget_usd": 100})
    assert asyncio.run(check(store, s, ts(2026, 11, 30))) == 1
    assert asyncio.run(check(store, s, ts(2026, 11, 30))) == 0
    assert "reached" in sent[0].headers["Title"]


def test_overlapping_checks_send_one_alert(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 12_000_000))])
    s = settings.with_layer("flag", {"alerts.url": URL, "spend.budget_usd": 100})

    async def both():
        return await asyncio.gather(*(check(store, s, ts(2026, 11, 30)) for _ in range(3)))
    assert sum(asyncio.run(both())) == 1 and len(sent) == 1


def test_compare_before_rounding(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 99_999))])   # $0.99999
    s = settings.with_layer("flag", {"alerts.url": URL, "spend.budget_usd": 1,
                                     "spend.warn_percent": 0})
    assert spend_view(store, s, now=ts(2026, 11, 30))["level"] == "ok"
    assert asyncio.run(check(store, s, ts(2026, 11, 30))) == 0


def test_no_budget_no_spend_alert(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 50_000_000))])
    s = settings.with_layer("flag", {"alerts.url": URL})
    assert asyncio.run(check(store, s, ts(2026, 11, 30))) == 0
    assert spend_view(store, s, now=ts(2026, 11, 30))["level"] == "none"


REFUSED = "OpenAI API error: AuthenticationError (HTTP 401): Error code: 401 - bad key"


def test_key_alert_once_until_a_success(settings, tmp_path, sent):
    store = Store(tmp_path / "a.db")
    s = settings.with_layer("flag", {"alerts.url": URL})
    bad = run(None, None, outcome="error", detail=REFUSED)
    _add(store, 100.0, bad)
    assert asyncio.run(check(store, s)) == 1
    assert asyncio.run(check(store, s)) == 0
    assert "401" in sent[0].headers["Title"]
    assert spend_view(store, s)["key"]["problem"] == "refused"
    # A timeout after the refusal does not hide it.
    _add(store, 200.0, run(None, None, outcome="timeout", detail="synthesis timed out"))
    assert spend_view(store, s)["key"] == {"problem": "refused", "at": 100.0}
    _add(store, 300.0, run(10, 10))
    assert asyncio.run(check(store, s)) == 0
    assert spend_view(store, s)["key"]["problem"] is None
    _add(store, 400.0, bad)
    assert asyncio.run(check(store, s)) == 1   # refused again after a success: a new alert
    assert len(sent) == 2
    # A used-up credit in the same outage sends nothing new.
    _add(store, 500.0, run(None, None, outcome="error",
                           detail="OpenAI API error: RateLimitError (HTTP 429, insufficient_quota): x"))
    assert asyncio.run(check(store, s)) == 0
    assert spend_view(store, s)["key"]["problem"] == "no_credit"


def test_a_new_outage_between_checks_sends_an_alert(settings, tmp_path, sent):
    store = Store(tmp_path / "a.db")
    s = settings.with_layer("flag", {"alerts.url": URL})
    bad = run(None, None, outcome="error", detail=REFUSED)
    _add(store, 100.0, bad)
    assert asyncio.run(check(store, s)) == 1
    _add(store, 200.0, run(10, 10))   # a success and a new refusal before the next check
    _add(store, 300.0, bad)
    assert asyncio.run(check(store, s)) == 1


def test_many_timeouts_do_not_hide_a_refusal(settings, tmp_path):
    store = Store(tmp_path / "a.db")
    _add(store, 100.0, run(None, None, outcome="error", detail=REFUSED))
    for i in range(150):
        _add(store, 200.0 + i, run(None, None, outcome="timeout", detail="timed out"))
    assert spend_view(store, settings)["key"]["problem"] == "refused"


def test_a_refusal_before_spend_since_is_an_old_key(settings, tmp_path):
    store = Store(tmp_path / "a.db")
    _add(store, ts(2026, 11, 29, 20), run(None, None, outcome="error", detail=REFUSED))
    s = settings.with_layer("flag", {"spend.since": "2026-11-30"})
    assert spend_view(store, s, now=ts(2026, 11, 30, 1))["key"]["problem"] is None


def test_used_up_credit_is_named_from_the_error_code():
    assert key_problem("OpenAI API error: RateLimitError (HTTP 429, insufficient_quota): "
                       + "x" * 300) == "no_credit"


def test_non_finite_budget_or_price_is_refused(settings):
    for bad in ({"spend.budget_usd": "nan"}, {"spend.budget_usd": "inf"},
                {"spend.prices": ["m=" + "9" * 400 + "/1/1"]}):
        with pytest.raises(ConfigError):
            validate(settings.with_layer("flag", bad))


def test_an_accepted_reply_ends_an_outage(settings, tmp_path):
    store = Store(tmp_path / "a.db")
    _add(store, 100.0, run(None, None, outcome="error", detail=REFUSED))
    _add(store, 200.0, run(500, 0, outcome="error", detail="empty reply"))
    assert spend_view(store, settings)["key"]["problem"] is None


def test_tiny_budget_and_budget_off(settings, tmp_path, sent):
    store = _store(tmp_path, [(ts(2026, 11, 29, 21), run(0, 12_000_000))])
    s = settings.with_layer("flag", {"alerts.url": URL, "spend.budget_usd": 100})
    now = ts(2026, 11, 30)
    assert asyncio.run(check(store, s, now)) == 1
    assert asyncio.run(check(store, s.with_layer("flag", {"spend.budget_usd": 0}), now)) == 0
    assert asyncio.run(check(store, s, now)) == 1   # set again: rearmed
    empty = Store(tmp_path / "b.db")
    assert spend_view(empty, s.with_layer("flag", {"spend.budget_usd": 1e-12}), now=now)["level"] == "ok"


def test_duplicate_price_is_refused():
    with pytest.raises(ValueError):
        parse_prices(["m=1/1/1", "m=2/2/2"])
