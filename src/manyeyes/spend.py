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

import datetime as dt
import logging
import re
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings
    from .engine.models import SynthRun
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
        out[m.group(1)] = (float(m.group(2)), float(m.group(3)), float(m.group(4)))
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
            "runs": runs, "unpriced_runs": unpriced, "models": models}


def key_problem(detail: str | None) -> str | None:
    """'refused' for a 401, 'no_credit' for a used-up credit, else None."""
    d = detail or ""
    if "AuthenticationError" in d or "Error code: 401" in d:
        return "refused"
    if "insufficient_quota" in d:
        return "no_credit"
    return None


def spend_view(store: Store, settings: Settings, now: float | None = None) -> dict[str, Any]:
    """The spend of this credit period, for the API and the alerts."""
    now = time.time() if now is None else now
    start, end = period(int(settings["spend.period_day"]), now)
    since = parse_since(settings["spend.since"])
    counted_from = max(start, since) if since else start
    sources = [synthesis_source(store, parse_prices(settings["spend.prices"]),
                                counted_from, end)]
    total = round(sum(s["usd"] for s in sources), 4)
    budget = float(settings["spend.budget_usd"])
    warn = int(settings["spend.warn_percent"])
    level = "none"
    if budget > 0:
        level = ("over" if total >= budget else
                 "warn" if warn and total >= budget * warn / 100 else "ok")
    last = store.last_synth()
    problem = key_problem(last["failure_detail"]) if last and last["outcome"] != "success" else None
    return {"period": {"start": start, "end": end, "counted_from": counted_from},
            "budget_usd": budget, "warn_percent": warn, "total_usd": total, "level": level,
            "sources": sources,
            "key": {"problem": problem, "at": last["created_at"] if problem else None}}


def _period_label(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d")


async def spend_alerts(store: Store, settings: Settings, now: float | None = None) -> int:
    """Alert once per period at the warn level and once at the budget. Returns the alerts sent."""
    from .alerts import send
    if not settings["alerts.url"] or float(settings["spend.budget_usd"]) <= 0:
        return 0
    v = spend_view(store, settings, now)
    label = _period_label(v["period"]["start"])
    states = store.alert_states()
    for key in states:   # records of earlier periods
        if key[0] == SPEND_ALERT and not key[2].startswith(label):
            store.clear_alert(*key)
    budget, total = v["budget_usd"], v["total_usd"]
    steps = [("warn", budget * v["warn_percent"] / 100)] if v["warn_percent"] else []
    steps.append(("over", budget))
    sent = 0
    for name, line in steps:
        key = (SPEND_ALERT, "total", f"{label} {name}")
        if total < line or key in states:
            continue
        if name == "warn" and total >= budget:   # the budget alert says more
            store.set_alert(*key, None)
            continue
        title = (f"manyeyes: synthesis spend ${total:.2f}, budget ${budget:.0f} reached"
                 if name == "over" else
                 f"manyeyes: synthesis spend ${total:.2f} of ${budget:.0f}")
        body = (f"The synthesis spent ${total:.2f} in the credit period that started "
                f"{label} (budget ${budget:.2f}). The period ends "
                f"{_period_label(v['period']['end'])}. manyeyes does not stop at the budget.")
        if await send(settings, title, body):
            store.set_alert(*key, None)
            sent += 1
    return sent


async def key_alert(store: Store, settings: Settings, synth: SynthRun | None) -> bool:
    """Alert when OpenAI refuses the key or the credit is used up; once, until a success."""
    from .alerts import send
    if synth is None or synth.outcome == "skipped":
        return False
    states = store.alert_states()
    if synth.outcome == "success":
        for key in states:
            if key[:2] == KEY_ALERT:
                store.clear_alert(*key)
        return False
    problem = key_problem(synth.failure_detail)
    if problem is None or not settings["alerts.url"] or (*KEY_ALERT, problem) in states:
        return False
    if problem == "refused":
        title = "manyeyes: OpenAI refused the synthesis key (401)"
        body = ("Reviews finish without a synthesis. Put a new key in "
                "MANYEYES_SYNTH_OPENAI_API_KEY and restart the server. "
                "manyeyes does not fall back to another key.")
    else:
        title = "manyeyes: the synthesis credit is used up"
        body = ("OpenAI answered insufficient_quota. Reviews finish without a synthesis "
                "until the credit renews or is topped up.")
    if not await send(settings, title, body):
        return False
    store.set_alert(*KEY_ALERT, problem, None)
    return True
