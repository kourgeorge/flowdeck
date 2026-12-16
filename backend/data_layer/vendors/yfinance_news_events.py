from typing import Annotated
from datetime import datetime

import yfinance_setup  # noqa: F401
import yfinance as yf

from ai_engine.processing.numbers import to_finite_float
from .yf_session import close_orphaned_price_history_session, get_yf_session
from .yfinance_fundamentals import _is_fund_like

import sys

_ORIGINAL_get_yf_session = get_yf_session
_ORIGINAL_close_orphaned_price_history_session = close_orphaned_price_history_session


def _get_yf_session():
    facade = sys.modules.get(__package__ + ".y_finance")
    configured = getattr(facade, "get_yf_session", _ORIGINAL_get_yf_session)
    if configured is not _ORIGINAL_get_yf_session:
        return configured()
    return get_yf_session()


def _close_orphaned_price_history_session(ticker_obj):
    facade = sys.modules.get(__package__ + ".y_finance")
    configured = getattr(
        facade,
        "close_orphaned_price_history_session",
        _ORIGINAL_close_orphaned_price_history_session,
    )
    if configured is not _ORIGINAL_close_orphaned_price_history_session:
        return configured(ticker_obj)
    return close_orphaned_price_history_session(ticker_obj)
def _to_date(value):
    if value is None:
        return None
    if hasattr(value, "tz_localize") and getattr(value, "tzinfo", None) is not None:
        value = value.tz_localize(None)
    if isinstance(value, datetime):
        return value.date()
    if hasattr(value, "date") and callable(value.date):
        try:
            return value.date()
        except TypeError:
            pass
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None

def _calendar_earnings_event(calendar, today):
    """Build the next earnings event from Ticker.calendar, or None if it has no future date.

    Yahoo gives one 'Earnings Date' when the company confirmed it and two when it is
    only an estimated window; the first date is used and the label says "est.".
    A window counts as upcoming until its last date has passed: dropping it once the
    first date slipped by left a stock mid-window with no upcoming earnings at all.
    """
    # yfinance 0.2.63 returns a dict; anything else carries no usable date.
    if not isinstance(calendar, dict):
        return None
    raw = calendar.get("Earnings Date")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    dates = [d for d in (_to_date(x) for x in raw) if d is not None]
    if not dates:
        return None
    dates.sort()
    first, last = dates[0], dates[-1]
    if last < today:
        return None
    eps_val = to_finite_float(calendar.get("Earnings Average"))
    parts = []
    if last != first:
        end = str(last.day) if last.month == first.month else f"{last:%b} {last.day}"
        parts.append(f"est. {first:%b} {first.day}-{end}")
    if eps_val is not None:
        parts.append(f"EPS est. ${eps_val:.2f}")
    label = f"Earnings ({'; '.join(parts)})" if parts else "Earnings"
    event_date = max(first, today)
    return {"date": event_date.strftime("%Y-%m-%d"), "type": "earnings", "label": label, "eps_estimate": eps_val}

def get_future_events(ticker: str) -> dict:
    """Get upcoming earnings and ex-dividend dates from yfinance.

    Raises when Yahoo can't be reached. An empty ``events`` list means Yahoo answered
    and there really is nothing scheduled.
    """
    from datetime import timezone

    ticker = ticker.upper()
    today = datetime.now().date()
    events = []
    # Failures are not swallowed here: a Yahoo timeout used to come back as
    # {"events": [], "count": 0}, which got cached for an hour and read everywhere
    # (ticker page, event score, Daily Brief) as "nothing coming up".
    try:
        t = yf.Ticker(ticker, session=_get_yf_session())
        info = t.info or {}
    except Exception as exc:
        raise RuntimeError(f"Upcoming events could not be loaded: {type(exc).__name__}: {exc}") from exc
    ex_ts = info.get("exDividendDate")
    if ex_ts is not None:
        try:
            ex_date = datetime.fromtimestamp(ex_ts, tz=timezone.utc).date()
        except Exception:
            ex_date = datetime.fromtimestamp(ex_ts).date()
        if ex_date >= today:
            events.append({"date": ex_date.strftime("%Y-%m-%d"), "type": "ex_dividend", "label": "Ex-dividend date"})
    if _is_fund_like(info):
        return {"ticker": ticker, "events": events, "count": len(events)}
    # Ticker.calendar first: as of yfinance 0.2.63 get_earnings_dates only holds
    # history (AAPL/MSFT/NVDA all ended in 2025), so reading it alone left every
    # stock with "no upcoming earnings" and earnings_upcoming never fired.
    try:
        cal_event = _calendar_earnings_event(t.calendar, today)
    except Exception as exc:
        raise RuntimeError(f"Upcoming earnings dates could not be loaded: {type(exc).__name__}: {exc}") from exc
    if cal_event is not None:
        events.append(cal_event)
        return {"ticker": ticker, "events": events, "count": len(events)}
    try:
        ed = t.get_earnings_dates(limit=12)
        if ed is not None and not ed.empty:
            for idx, row in ed.iterrows():
                d = _to_date(idx)
                if d is None or d < today:
                    continue
                date_str = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)
                eps_val = to_finite_float(row.get("EPS Estimate"))
                label = f"Earnings (EPS est. ${eps_val:.2f})" if eps_val is not None else "Earnings"
                events.append({"date": date_str, "type": "earnings", "label": label, "eps_estimate": eps_val})
    except Exception as exc:
        # Returning just the ex-dividend date here would read as "no earnings
        # scheduled" and silently drop the earnings signal from the event score.
        raise RuntimeError(f"Upcoming earnings dates could not be loaded: {type(exc).__name__}: {exc}") from exc
    return {"ticker": ticker, "events": events, "count": len(events)}

def get_yfinance_news(
    ticker: Annotated[str, "ticker symbol of the company"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """Search recent Yahoo news, filtered to the requested dates."""
    import json
    from .yahoo_news import get_ticker_news

    return json.dumps(get_ticker_news(ticker, start_date=start_date, end_date=end_date))

def get_news_app_format(ticker: str, lookback_days: int = 7) -> dict:
    """Return app-format Yahoo search results; failures propagate past the cache."""
    from .yahoo_news import get_ticker_news

    return get_ticker_news(ticker, lookback_days=lookback_days)
