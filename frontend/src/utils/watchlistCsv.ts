import type { TickerWidget } from '../services/types';
import { hasChange } from './dailyChange';

export const WATCHLIST_CSV_HEADER = [
  'ticker',
  'name',
  'price',
  'currency',
  'daily_change_percent',
  'recommendation',
  'confidence',
  'report_date',
  'event_count',
  'dominant_events',
] as const;

/** RFC 4180: quote a field holding a comma, quote, CR or LF, and double any quotes inside it. */
export function escapeCsvField(value: string): string {
  if (/[",\r\n]/.test(value)) return `"${value.replace(/"/g, '""')}"`;
  return value;
}

function num(v: number | null | undefined): string {
  return v != null && Number.isFinite(v) ? String(v) : '';
}

function text(v: string | null | undefined): string {
  return v ?? '';
}

/**
 * One CSV row per widget. Unknown values stay blank on purpose: a spreadsheet that reads
 * "HOLD" for a ticker with no report, "0" for an unknown day's change (T-186/T-189) or
 * "0 events" when the event summary failed would look like a real call/number.
 */
export function widgetToCsvRow(w: TickerWidget, fallbackName?: string): string[] {
  // The sidebar shows "—" for a non-positive price: the quote failed, it is not a real price.
  const price = w.current_price > 0 ? num(w.current_price) : '';
  // Only a report carries an AI call; the sidebar hides the badge otherwise, so do the same.
  const hasCall = w.has_report;
  // events_available null = not fetched yet, false = failed; neither means "no events".
  const eventsKnown = w.events_available === true;
  return [
    w.ticker,
    text(w.name || fallbackName),
    price,
    text(w.currency),
    hasChange(w.daily_change_percent) ? String(w.daily_change_percent) : '',
    hasCall ? text(w.recommendation?.toUpperCase()) : '',
    hasCall ? num(w.confidence) : '',
    text(w.report_date),
    eventsKnown ? num(w.event_count) : '',
    eventsKnown ? (w.dominant_events ?? []).join('; ') : '',
  ];
}

/** Build the whole CSV (header + rows, CRLF line endings per RFC 4180). */
export function buildWatchlistCsv(
  widgets: TickerWidget[],
  tickerToName: Record<string, string> = {},
): string {
  const lines = [WATCHLIST_CSV_HEADER as readonly string[]]
    .concat(widgets.map((w) => widgetToCsvRow(w, tickerToName[w.ticker])))
    .map((fields) => fields.map(escapeCsvField).join(','));
  return lines.join('\r\n') + '\r\n';
}
