import { formatPrice } from './currency';

/**
 * The backend sends daily_change / daily_change_percent as null when the real previous
 * close is unknown (e.g. a ticker with a single daily bar). Show "n/a" in a neutral color
 * rather than a fake "+0.00%" flat day.
 */
export const CHANGE_NA = 'n/a';

export function hasChange(pct: number | null | undefined): pct is number {
  return pct != null && Number.isFinite(pct);
}

export function formatChangePercent(pct: number | null | undefined): string {
  if (!hasChange(pct)) return CHANGE_NA;
  return `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
}

/** "<price change> (<+pct%>)", or "n/a" when either part is unknown. */
export function formatChangeWithPercent(
  change: number | null | undefined,
  pct: number | null | undefined,
  currency?: string | null,
): string {
  if (!hasChange(change) || !hasChange(pct)) return CHANGE_NA;
  return `${formatPrice(change, currency)} (${formatChangePercent(pct)})`;
}

/** Keep only items whose daily change is known, so counts, averages and best/worst skip "n/a". */
export function withKnownChange<T extends { daily_change_percent: number | null }>(
  items: T[],
): Array<T & { daily_change_percent: number }> {
  return items.filter((w): w is T & { daily_change_percent: number } => hasChange(w.daily_change_percent));
}

/** Pick an up / down / neutral class for a change that may be unknown. */
export function changeTone<T>(pct: number | null | undefined, up: T, down: T, neutral: T): T {
  if (!hasChange(pct)) return neutral;
  return pct >= 0 ? up : down;
}
