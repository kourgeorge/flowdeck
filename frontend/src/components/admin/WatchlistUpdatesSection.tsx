import { useEffect, useState } from 'react';
import { type AdminWatchlistUpdate, adminApi } from '../../services/adminApi';
import { formatDate } from './adminUtils';

const PAGE_SIZE = 25;
const STATUSES = ['pending', 'researching', 'skipped', 'failed', 'sending', 'sent', 'delivery_unknown'];

// Failures must be impossible to miss; skipped is the normal quiet day.
function rowTone(status: string): string {
  if (status === 'failed') return 'bg-red-900/30 hover:bg-red-900/40';
  if (status === 'delivery_unknown') return 'bg-amber-900/30 hover:bg-amber-900/40';
  if (status === 'skipped') return 'text-gray-500 hover:bg-gray-700/20';
  return 'hover:bg-gray-700/30';
}

function statusBadge(status: string): string {
  if (status === 'failed') return 'bg-red-600/40 text-red-200 font-semibold';
  if (status === 'delivery_unknown') return 'bg-amber-600/40 text-amber-200 font-semibold';
  if (status === 'sent') return 'bg-green-700/30 text-green-300';
  return 'bg-gray-700/50 text-gray-400';
}

export default function WatchlistUpdatesSection() {
  const [collapsed, setCollapsed] = useState(true);
  const [rows, setRows] = useState<AdminWatchlistUpdate[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [status, setStatus] = useState('');
  const [user, setUser] = useState('');
  const [date, setDate] = useState('');
  const [hideSkipped, setHideSkipped] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<AdminWatchlistUpdate | null>(null);

  useEffect(() => {
    if (collapsed) return;
    let current = true;
    setLoading(true);
    adminApi
      .getWatchlistUpdates({
        status: status || undefined,
        user: user.trim() || undefined,
        date: date || undefined,
        limit: PAGE_SIZE,
        offset,
      })
      .then((res) => {
        if (!current) return;
        setRows(res.updates);
        setTotal(res.total);
        setError(null);
      })
      .catch(() => {
        if (current) setError('Could not load watchlist updates.');
      })
      .finally(() => {
        if (current) setLoading(false);
      });
    return () => {
      current = false;
    };
  }, [collapsed, status, user, date, offset]);

  const visible = hideSkipped ? rows.filter((r) => r.status !== 'skipped') : rows;
  const input = 'rounded border border-gray-600 bg-gray-800 px-2 py-1 text-sm text-white';

  return (
    <section className="mb-10">
      <button
        type="button"
        onClick={() => setCollapsed((v) => !v)}
        className="group mb-4 flex w-full items-center gap-3 text-left"
        aria-expanded={!collapsed}
      >
        <h2 className="text-lg font-semibold text-white">Morning watchlist updates</h2>
        <span className="h-px flex-1 bg-gray-700" />
        <span className="text-sm text-gray-300">{collapsed ? 'Show' : 'Hide'}</span>
      </button>
      {!collapsed && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-3">
            <input type="date" value={date} onChange={(e) => { setOffset(0); setDate(e.target.value); }} className={input} aria-label="Date" />
            <input type="text" placeholder="User id or email" value={user} onChange={(e) => { setOffset(0); setUser(e.target.value); }} className={input} aria-label="User" />
            <select value={status} onChange={(e) => { setOffset(0); setStatus(e.target.value); }} className={input} aria-label="Status">
              <option value="">All statuses</option>
              {STATUSES.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
            <label className="flex items-center gap-2 text-sm text-gray-300">
              <input type="checkbox" checked={hideSkipped} onChange={(e) => setHideSkipped(e.target.checked)} />
              Hide skipped
            </label>
            <span className="text-sm text-gray-400">{total} total</span>
          </div>
          {error && <p className="text-sm text-red-400">{error}</p>}
          <div className="overflow-x-auto max-h-96 overflow-y-auto rounded-lg border border-gray-700 bg-gray-800/80">
            <table className="w-full min-w-[600px] text-left text-sm">
              <thead className="sticky top-0 bg-gray-800 z-10">
                <tr className="border-b border-gray-700 text-gray-400">
                  <th className="px-4 py-3 font-medium">Date</th>
                  <th className="px-4 py-3 font-medium">User</th>
                  <th className="px-4 py-3 font-medium">Status</th>
                  <th className="px-4 py-3 font-medium">Tickers moved</th>
                  <th className="px-4 py-3 font-medium">Sent</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((r) => (
                  <tr
                    key={r.id}
                    className={`border-b border-gray-700/50 cursor-pointer transition-colors ${rowTone(r.status)}`}
                    role="button"
                    tabIndex={0}
                    onClick={() => setSelected(r)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        setSelected(r);
                      }
                    }}
                  >
                    <td className="px-4 py-3">{r.local_date}</td>
                    <td className="px-4 py-3">{r.email}</td>
                    <td className="px-4 py-3">
                      <span className={`rounded px-2 py-0.5 text-xs ${statusBadge(r.status)}`}>{r.status}</span>
                      {r.attempts > 1 && <span className="ml-2 text-xs text-gray-500">x{r.attempts}</span>}
                    </td>
                    <td className="px-4 py-3">
                      {r.moves.length
                        ? r.moves
                            .map((m) => {
                              const pct = typeof m.change_percent === 'number'
                                ? ` ${m.change_percent > 0 ? '+' : ''}${m.change_percent.toFixed(1)}%`
                                : '';
                              return `${m.ticker ?? '?'}${pct}`;
                            })
                            .join(', ')
                        : '—'}
                    </td>
                    <td className="px-4 py-3">{formatDate(r.sent_at, true)}</td>
                  </tr>
                ))}
                {!loading && visible.length === 0 && (
                  <tr><td colSpan={5} className="px-4 py-6 text-center text-gray-500">No watchlist updates found.</td></tr>
                )}
              </tbody>
            </table>
          </div>
          <div className="flex items-center gap-3 text-sm text-gray-300">
            <button type="button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))} className="rounded border border-gray-600 px-3 py-1 disabled:opacity-40">Previous</button>
            <button type="button" disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)} className="rounded border border-gray-600 px-3 py-1 disabled:opacity-40">Next</button>
          </div>
          {selected && (
            <div className="rounded-lg border border-gray-700 bg-gray-800/80 p-5 space-y-3">
              <div className="flex items-start justify-between gap-3">
                <div className="text-sm text-gray-400">{selected.email} · {selected.local_date} · {selected.status}</div>
                <button type="button" onClick={() => setSelected(null)} className="text-sm text-gray-300 hover:text-white">Close</button>
              </div>
              {selected.error_message && (
                <pre className="whitespace-pre-wrap rounded bg-red-900/30 p-3 text-xs text-red-200">{selected.error_message}</pre>
              )}
              {selected.article ? (
                <article className="space-y-3 text-sm text-gray-200">
                  <h3 className="text-lg font-semibold text-white">{selected.article.headline}</h3>
                  <p>{selected.article.introduction}</p>
                  {(selected.article.sections ?? []).map((s, i) => (
                    <div key={i}>
                      <h4 className="font-semibold text-white">{s.heading}</h4>
                      <p className="whitespace-pre-line">{s.body}</p>
                    </div>
                  ))}
                  {selected.article.watch_next && (
                    <div>
                      <h4 className="font-semibold text-white">What to watch</h4>
                      <p>{selected.article.watch_next}</p>
                    </div>
                  )}
                  {(selected.article.sources ?? []).length > 0 && (
                    <div>
                      <h4 className="font-semibold text-white">Sources</h4>
                      <ul className="list-disc pl-5">
                        {(selected.article.sources ?? []).map((s, i) => (
                          <li key={i}>
                            {s.url
                              ? <a href={s.url} target="_blank" rel="noopener noreferrer" className="text-blue-400 hover:underline">{s.title || s.url}</a>
                              : s.title}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </article>
              ) : (
                <p className="text-sm text-gray-500">No article was saved for this row.</p>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
