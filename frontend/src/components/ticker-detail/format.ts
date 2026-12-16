export const formatNumber = (value: number | null | undefined, decimals = 2): string => {
  if (value == null) return 'N/A';
  const absValue = Math.abs(value);
  const sign = value < 0 ? '-' : '';
  if (absValue >= 1e12) return `${sign}$${(absValue / 1e12).toFixed(decimals)}T`;
  if (absValue >= 1e9) return `${sign}$${(absValue / 1e9).toFixed(decimals)}B`;
  if (absValue >= 1e6) return `${sign}$${(absValue / 1e6).toFixed(decimals)}M`;
  if (absValue >= 1e3) return `${sign}$${(absValue / 1e3).toFixed(decimals)}K`;
  return `${sign}$${absValue.toFixed(decimals)}`;
};
export const formatSignedPercent = (value: number | null | undefined): string => {
  if (value == null) return 'N/A';
  return `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`;
};
export const formatRatio = (value: number | null | undefined): string => value == null ? 'N/A' : value.toFixed(2);
export const formatPercent = (value: number | null | undefined): string => value == null ? 'N/A' : `${(value * 100).toFixed(2)}%`;

export interface FilingAfterReport {
  form: string;
  filingDate: string;
  accessionNumber: string | null;
  /** Filed on the report's own date, so the report may or may not have seen it. */
  sameDay: boolean;
}

const DATE_KEY = /^\d{4}-\d{2}-\d{2}$/;

/**
 * SEC filings dated on or after the report date, newest first.
 *
 * Returns null, never [], when we cannot tell: no report date, or no usable filings
 * list (still loading, SEC outage, not an SEC filer). The caller must show nothing
 * then, so a failed load never reads as "no new filings". Dates are compared as
 * YYYY-MM-DD strings, so time zones cannot shift a filing across the report day.
 */
export function filingsAfter(
  filings: ReadonlyArray<{ form?: unknown; filing_date?: unknown; accession_number?: unknown }> | null | undefined,
  reportDateKey: string | null | undefined,
): FilingAfterReport[] | null {
  if (!reportDateKey || !DATE_KEY.test(reportDateKey)) return null;
  if (!Array.isArray(filings) || filings.length === 0) return null;
  const out: FilingAfterReport[] = [];
  for (const f of filings) {
    const filingDate = typeof f?.filing_date === 'string' ? f.filing_date.slice(0, 10) : '';
    if (!DATE_KEY.test(filingDate) || filingDate < reportDateKey) continue;
    out.push({
      form: typeof f.form === 'string' && f.form ? f.form : 'filing',
      filingDate,
      accessionNumber: typeof f.accession_number === 'string' ? f.accession_number : null,
      sameDay: filingDate === reportDateKey,
    });
  }
  return out.sort((a, b) => (a.filingDate < b.filingDate ? 1 : a.filingDate > b.filingDate ? -1 : 0));
}

// "An 8-K", "an S-1", but "a 10-Q", "a 20-F": the article follows how the form is said.
const withArticle = (form: string): string => (/^(8|11|18|[AEFHILMNORSX])/i.test(form) ? `An ${form}` : `A ${form}`);

/** One plain sentence about filings that came out after the report, or null for nothing to say. */
export function describeFilingsAfter(list: FilingAfterReport[] | null, reportDateKey: string | null | undefined): string | null {
  if (!list || list.length === 0 || !reportDateKey) return null;
  const after = list.filter((f) => !f.sameDay);
  const sameDay = list.filter((f) => f.sameDay);
  const sameDayNote = sameDay.length === 0 ? ''
    : sameDay.length === 1 ? ` ${withArticle(sameDay[0].form)} was also filed the same day as this report.`
      : ` ${sameDay.length} more were filed the same day as this report.`;
  if (after.length === 0) {
    return sameDay.length === 1
      ? `${withArticle(sameDay[0].form)} was filed the same day as this report (${reportDateKey}).`
      : `${sameDay.length} SEC filings were filed the same day as this report (${reportDateKey}).`;
  }
  if (after.length === 1) {
    return `${withArticle(after[0].form)} was filed on ${after[0].filingDate}, after this report (${reportDateKey}).${sameDayNote}`;
  }
  const latest = after[0];
  return `${after.length} SEC filings came out after this report (${reportDateKey}); the latest, ${withArticle(latest.form).replace(/^A/, 'a')}, on ${latest.filingDate}.${sameDayNote}`;
}
