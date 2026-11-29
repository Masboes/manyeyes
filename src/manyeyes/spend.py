"""Spend on the OpenAI API key of the synthesis, per credit period.

OpenAI shows no balance for some keys, so the server counts the spend itself:
the tokens of each synthesis (table `synth_runs`) times the price of its model
(`spend.prices`). A credit period starts on day `spend.period_day` of each month
(UTC). `spend.since` skips the runs before a date, for example runs that an
earlier key paid.

The spend is a list of sources, so a second spender of the same credit can be
added as one more source. Today there is one: the synthesis.

Alerts (to `alerts.url`): once per period when the spend reaches
`spend.warn_percent` of `spend.budget_usd`, and once when it reaches the
budget. Also when OpenAI refuses the key (HTTP 401) or the credit is used up:
manyeyes never falls back to another key, so a person must act.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import re
import time
import weakref
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings
    from .store.db import Store

log = logging.getLogger("manyeyes.spend")

_PRICE = re.compile(r"^([A-Za-z0-9][\w.:\-]*)=(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)$")

# The alert records (table alert_state) of this module.
SPEND_ALERT = "spend"
KEY_ALERT = ("synth", "key")


def parse_prices(entries: list[str]) -> dict[str, tuple[float, float, float]]:
    """`model=input/cached/output` (dollars per 1M tokens) -> {model: (in, cached, out)}."""
    out: dict[str, tuple[float, float, float]] = {}
    for e in entries:
        m = _PRICE.match(e.strip())
        if not m:
            raise ValueError(f"spend.prices: {e!r} is not model=input/cached/output")
        price = (float(m.group(2)), float(m.group(3)), float(m.group(4)))
        if not all(math.isfinite(x) for x in price):
            raise ValueError(f"spend.prices: {e!r} has a price that is too large")
        if m.group(1) in out:
            raise ValueError(f"spend.prices: {m.group(1)} has two prices")
        out[m.group(1)] = price
    return out


def parse_since(value: str) -> float | None:
    """`2026-11-29` -> the start of that day (UTC); empty -> None."""
    if not value:
        return None
    try:
        d = dt.date.fromisoformat(value.strip())
    except ValueError as e:
        raise ValueError(f"spend.since: {value!r} is not a date such as 2026-11-29") from e
    return dt.datetime(d.year, d.month, d.day, tzinfo=dt.UTC).timestamp()


def period(day: int, now: float) -> tuple[float, float]:
    """(start, end) of the credit period that holds `now`. It starts on `day` (1-28), UTC."""
    t = dt.datetime.fromtimestamp(now, dt.UTC)
    y, m = t.year, t.month
    if t.day < day:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    start = dt.datetime(y, m, day, tzinfo=dt.UTC)
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return start.timestamp(), dt.datetime(ny, nm, day, tzinfo=dt.UTC).timestamp()


def cost(price: tuple[float, float, float], input_tokens: int, cached: int, output: int) -> float:
    """Dollars. Cached input tokens are part of the input tokens; output includes reasoning."""
    p_in, p_cached, p_out = price
    cached = min(cached, input_tokens)
    return ((input_tokens - cached) * p_in + cached * p_cached + output * p_out) / 1e6


def synthesis_source(store: Store, prices: dict[str, tuple[float, float, float]],
                     since: float, until: float) -> dict[str, Any]:
    """The spend of the synthesis between two times."""
    models, usd, runs, unpriced = [], 0.0, 0, 0
    for r in store.synth_spend_rows(since, until):
        price = prices.get(r["model"])
        m_usd = (cost(price, r["input_tokens"] or 0, r["cached_input_tokens"] or 0,
                      r["output_tokens"] or 0) if price else None)
        models.append({**r, "usd": None if m_usd is None else round(m_usd, 4)})
        runs += r["runs"]
        if m_usd is None:
            unpriced += r["runs"]
        else:
            usd += m_usd
    return {"name": "synthesis", "label": "Synthesis (OpenAI API)", "usd": round(usd, 4),
            "_usd": usd, "runs": runs, "unpriced_runs": unpriced, "models": models}


_REFUSED = re.compile(r"^OpenAI API error: (AuthenticationError\b|\w+ \(HTTP 401\b)")
_NO_CREDIT = re.compile(
    r"^OpenAI API error: (\w+ \(HTTP \d+, (insufficient_quota|billing_hard_limit_reached)\)"
    # The form before 1.8.0: the SDK's own text, with the error body as a dict.
    # It was cut at 300 characters, so the `type` field (before `code`) decides.
    r"|RateLimitError: Error code: 429 - \{'error': \{[^{}]*'type': 'insufficient_quota')")


def key_problem(detail: str | None) -> str | None:
    """'refused' for a 401, 'no_credit' for a used-up credit, else None.

    Reads only the error type, the status and the error code at the start of the
    text, never the provider's message."""
    d = detail or ""
    if _REFUSED.match(d):
        return "refused"
    if _NO_CREDIT.match(d):
        return "no_credit"
    return None


def key_state(store: Store, since: float = 0.0) -> dict[str, Any]:
    """The key problem after the last successful synthesis (and after `since`).

    `problem` and `at` come from the newest key failure; `outage` is the time of the
    first one, which names the outage for the alert. A failure of another kind
    (a timeout) does not hide a key failure: only a run that OpenAI accepted (a
    success, or a reply with token usage) ends it.
    Runs before `since` (an earlier key) do not count."""
    first = last = None
    for r in store.synth_errors_since_success(since):   # oldest first
        problem = key_problem(r["failure_detail"])
        if problem:
            first = first or r
            last = (r, problem)
    if last is None:
        return {"problem": None, "at": None, "outage": None}
    return {"problem": last[1], "at": last[0]["created_at"], "outage": first["created_at"]}


def spend_view(store: Store, settings: Settings, now: float | None = None) -> dict[str, Any]:
    """The spend of this credit period, for the API and the alerts.

    `total_usd` is rounded for display; `_total` (not for the API) is exact."""
    now = time.time() if now is None else now
    start, end = period(int(settings["spend.period_day"]), now)
    since = parse_since(settings["spend.since"])
    counted_from = max(start, since) if since else start
    sources = [synthesis_source(store, parse_prices(settings["spend.prices"]),
                                counted_from, end)]
    total = sum(s["_usd"] for s in sources)
    budget = float(settings["spend.budget_usd"])
    warn = int(settings["spend.warn_percent"])
    level = "none"
    if budget > 0:
        level = ("over" if _reached(total, budget) else
                 "warn" if warn and _reached(total, budget * warn / 100) else "ok")
    k = key_state(store, since or 0.0)
    return {"period": {"start": start, "end": end, "counted_from": counted_from},
            "budget_usd": budget, "warn_percent": warn, "total_usd": round(total, 4),
            "level": level, "sources": [{k: v for k, v in s.items() if k != "_usd"}
                                        for s in sources],
            "key": {"problem": k["problem"], "at": k["at"]}, "_total": total}


def _reached(total: float, line: float) -> bool:
    """`total >= line`, with room for float error in a sum of many small costs."""
    return total >= line * (1 - 1e-9)


def public_view(store: Store, settings: Settings) -> dict[str, Any]:
    return {k: v for k, v in spend_view(store, settings).items() if not k.startswith("_")}


def _period_label(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d")


# One check at a time: two jobs that end together must not both send an alert.
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary())


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if loop not in _locks:
        _locks[loop] = asyncio.Lock()
    return _locks[loop]


async def check(store: Store, settings: Settings, now: float | None = None) -> int:
    """Send the key and spend alerts that the database calls for. Returns the alerts sent.

    It reads all it needs from the database, so it can run after each job and again
    on a timer (a restart or a failed send loses nothing)."""
    async with _lock():
        return await _key_alert(store, settings) + await _spend_alerts(store, settings, now)


async def _spend_alerts(store: Store, settings: Settings, now: float | None) -> int:
    """Once per period at the warn level and once at the budget. A new budget rearms both."""
    from .alerts import send
    if float(settings["spend.budget_usd"]) <= 0:   # off: setting it again rearms
        for key in store.alert_states():
            if key[0] == SPEND_ALERT:
                store.clear_alert(*key)
        return 0
    if not settings["alerts.url"]:
        return 0
    v = spend_view(store, settings, now)
    label = _period_label(v["period"]["start"])
    budget, total, shown = v["budget_usd"], v["_total"], v["total_usd"]
    current = f"{label} budget={budget!r} "
    states = store.alert_states()
    for key in list(states):   # records of earlier periods or of another budget
        if key[0] == SPEND_ALERT and not key[2].startswith(current):
            store.clear_alert(*key)
            del states[key]
    steps = [("warn", budget * v["warn_percent"] / 100)] if v["warn_percent"] else []
    steps.append(("over", budget))
    sent = 0
    for name, line in steps:
        key = (SPEND_ALERT, "total", current + name)
        if not _reached(total, line) or key in states:
            continue
        if name == "warn" and _reached(total, budget):   # the budget alert says more
            store.set_alert(*key, None)
            continue
        title = (f"manyeyes: synthesis spend ${shown:.2f}, budget ${budget:g} reached"
                 if name == "over" else
                 f"manyeyes: synthesis spend ${shown:.2f} of ${budget:g}")
        body = (f"The synthesis spent about ${shown:.2f} in the credit period that started "
                f"{label} (budget ${budget:.2f}). The period ends "
                f"{_period_label(v['period']['end'])}. manyeyes does not stop at the budget.")
        if await send(settings, title, body):
            store.set_alert(*key, None)
            sent += 1
    return sent


async def _key_alert(store: Store, settings: Settings) -> int:
    """Once per outage: from the first key failure after a success, until a success.
    A switch between a refused key and a used-up credit in one outage sends nothing new."""
    from .alerts import send
    k = key_state(store, parse_since(settings["spend.since"]) or 0.0)
    problem = k["problem"]
    window = f"outage {k['outage']!r}" if problem else None
    states = store.alert_states()
    for key in states:   # a success ended the outage, or a new one began
        if key[:2] == KEY_ALERT and key[2] != window:
            store.clear_alert(*key)
    if problem is None or not settings["alerts.url"] or (*KEY_ALERT, window) in states:
        return 0
    if problem == "refused":
        title = "manyeyes: OpenAI refused the synthesis key (401)"
        body = ("Reviews finish without a synthesis. Put a new key in "
                "MANYEYES_SYNTH_OPENAI_API_KEY and restart the server. "
                "manyeyes does not fall back to another key.")
    else:
        title = "manyeyes: the synthesis credit is used up"
        body = ("OpenAI says the credit or the spend limit is used up. Reviews finish without a synthesis "
                "until the credit renews or is topped up.")
    if not await send(settings, title, body):
        return 0
    store.set_alert(*KEY_ALERT, window, None)
    return 1
