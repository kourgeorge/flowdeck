import type { FilingAfterReport } from './format';

// Shown when sec.gov (or our backend) could not be reached. Same wording as the
// filing modal, so both places read the same during an outage (T-285).
export const SEC_EDGAR_OUTAGE_MESSAGE = 'SEC EDGAR is temporarily unavailable. Try again shortly.';

interface SecFilingsTabProps {
  isLoading: boolean;
  error: string | null;
  filings: any;
  onSelectFiling: (filing: any) => void;
  /** The last fetch failed with a 503 or a network error, so a retry may succeed. */
  outage?: boolean;
  onRetry?: () => void;
  /** Filings on or after the report being read; null when that is unknown. */
  filingsAfterReport?: FilingAfterReport[] | null;
}

export default function SecFilingsTab({ isLoading, error, filings, onSelectFiling, outage = false, onRetry, filingsAfterReport = null }: SecFilingsTabProps) {
  const afterByAccession = new Map(
    (filingsAfterReport ?? []).filter((f) => f.accessionNumber).map((f) => [f.accessionNumber as string, f]),
  );
  // The backend cuts heavy 6-K filers at the newest 20 and says so in truncated_forms
  // (T-503); without this note the list reads as every 6-K the company filed.
  const cutNotes = Object.keys(filings?.truncated_forms ?? {}).map((form) => {
    const kept = (filings?.filings ?? []).filter((f: any) => f.form === form).length;
    return `Only the newest ${kept} ${form} filings are listed.`;
  });

  return (
      <div className="bg-gray-800 rounded-lg border border-gray-700 p-4">
        <h3 className="text-lg font-semibold text-white mb-2">SEC EDGAR Filings</h3>
        <p className="text-xs text-gray-400 mb-4">Periodic reports filed with the U.S. Securities and Exchange Commission: annual (10-K) and quarterly (10-Q) for U.S. companies, annual (20-F, 40-F) and interim (6-K, most recent 20) for foreign issuers.</p>
        {isLoading ? (
          <div className="animate-pulse"><div className="h-5 bg-gray-700 rounded w-48 mb-3" /><div className="h-48 bg-gray-700 rounded" /></div>
        ) : outage ? (
          <div className="flex flex-wrap items-center gap-3">
            <p className="text-amber-400 text-sm">{error || SEC_EDGAR_OUTAGE_MESSAGE}</p>
            {onRetry && (
              <button
                type="button"
                onClick={onRetry}
                className="px-3 py-1 text-sm rounded border border-gray-600 text-gray-200 hover:bg-gray-700"
              >
                Try again
              </button>
            )}
          </div>
        ) : error ? (
          <p className="text-amber-400 text-sm">{error}</p>
        ) : filings && filings.filings.length > 0 ? (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead><tr className="border-b border-gray-600 text-gray-400"><th className="py-2 pr-4 font-medium">Form</th><th className="py-2 pr-4 font-medium">Filing Date</th><th className="py-2 font-medium">Filing</th></tr></thead>
              <tbody>
                {filings.filings.map((f: any) => (
                  <tr key={f.accession_number} className="border-b border-gray-700">
                    <td className="py-2.5 pr-4"><span className="font-medium text-white">{f.form}</span>
                      {afterByAccession.get(f.accession_number)?.sameDay === false && (
                        <span className="ml-2 px-1.5 py-0.5 rounded text-xs bg-amber-900/40 text-amber-300 border border-amber-700/50">New since report</span>
                      )}
                      {afterByAccession.get(f.accession_number)?.sameDay === true && (
                        <span className="ml-2 px-1.5 py-0.5 rounded text-xs bg-gray-700 text-gray-300 border border-gray-600">Same day as report</span>
                      )}
                    </td>
                    <td className="py-2.5 pr-4 text-gray-300">{f.filing_date}</td>
                    <td className="py-2.5">
                      <div className="flex items-center gap-3">
                        <button type="button" onClick={() => onSelectFiling(f)} className="text-blue-400 hover:text-blue-300 underline">Read</button>
                        {f.url && <a href={f.url} target="_blank" rel="noopener noreferrer" className="text-gray-400 hover:text-gray-300 underline">View on SEC.gov</a>}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {cutNotes.map((note) => (
              <p key={note} className="mt-3 text-xs text-gray-400">{note}</p>
            ))}
          </div>
        ) : (
          <p className="text-gray-400 text-sm">No SEC filings found for this symbol.</p>
        )}
      </div>
  );
}
