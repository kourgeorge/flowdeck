"""Parse the backend's annotated vendor CSV into validated daily closes."""
import csv
import io
from datetime import date

from ai_engine.processing.numbers import to_positive_price


def parse_daily_closes(raw: str):
    body = '\n'.join(line for line in raw.splitlines() if line.strip() and not line.lstrip().startswith('#'))
    prices = {}
    for row in csv.DictReader(io.StringIO(body)):
        try:
            day = str(row.get('Date', row.get('date', '')))[:10]
            date.fromisoformat(day)
            close = to_positive_price(row.get('Close', row.get('close', '')))
            if close is not None:
                prices[day] = close
        except (TypeError, ValueError):
            continue
    return [{'Date': day, 'Close': prices[day]} for day in sorted(prices)]
