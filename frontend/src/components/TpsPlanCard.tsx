import { useState } from 'react';

interface TpsPlanCardProps {
  tpsPlan?: string | null;
  title?: string;
  // Why the Trader held the plan back (no live price, or stop/target pointing the wrong
  // way). Shown instead of an empty card so a missing plan is not mistaken for "no trade".
  withheldReason?: string | null;
}

function formatTpsPlan(tpsPlan: string): string {
  try {
    return JSON.stringify(JSON.parse(tpsPlan), null, 2);
  } catch {
    return tpsPlan;
  }
}

// Mirrors backend ReportData.tps_levels (trader.tps_levels): any level the backend
// could not read as a positive price is null and is simply left out of the sentence.
export interface TpsLevels {
  side: 'long' | 'short' | null;
  entry: number | null;
  stop: number | null;
  tp1: number | null;
}

const isPrice = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v > 0;
const fmt = (v: number) => v.toFixed(2);
const pctFrom = (level: number, entry: number | null) => {
  if (!isPrice(entry)) return '';
  const pct = ((level - entry) / entry) * 100;
  return ` (${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%)`;
};

// Where today's price sits against the plan. Never says "the stop was hit": the page
// only has the live quote, not the path the price took since the plan was made.
function wherePriceSits(levels: TpsLevels, price: number): string | null {
  const { side, entry, stop, tp1 } = levels;
  if (side !== 'long' && side !== 'short') return null;
  const long = side === 'long';
  const s = isPrice(stop) ? stop : null;
  const t = isPrice(tp1) ? tp1 : null;
  const e = isPrice(entry) ? entry : null;
  if (s != null && (long ? price < s : price > s)) return long ? 'below the stop' : 'above the stop';
  if (t != null && (long ? price > t : price < t)) return long ? 'above the first target' : 'below the first target';
  if (e != null && t != null && (long ? price >= e : price <= e)) return 'between entry and first target';
  if (e != null && s != null && (long ? price < e : price > e)) return 'between stop and entry';
  if (s != null && t != null) return 'between the stop and the first target';
  return null;
}

export function TpsLevelsSummary({ levels, currentPrice }: { levels?: TpsLevels | null; currentPrice?: number | null }) {
  if (!levels) return null;
  const parts: string[] = [];
  if (isPrice(levels.entry)) parts.push(`Entry about ${fmt(levels.entry)}`);
  if (isPrice(levels.stop)) parts.push(`stop ${fmt(levels.stop)}${pctFrom(levels.stop, levels.entry)}`);
  if (isPrice(levels.tp1)) parts.push(`first target ${fmt(levels.tp1)}${pctFrom(levels.tp1, levels.entry)}`);
  const sideWord = levels.side === 'long' ? 'Long' : levels.side === 'short' ? 'Short' : null;
  if (!sideWord && parts.length === 0) return null;
  let sentence = sideWord ? `${sideWord}.` : '';
  if (parts.length) {
    const body = parts.join(', ');
    sentence += `${sentence ? ' ' : ''}${sideWord ? body : body.charAt(0).toUpperCase() + body.slice(1)}.`;
  }
  const where = isPrice(currentPrice) ? wherePriceSits(levels, currentPrice) : null;
  return (
    <div className="rounded-lg border border-indigo-700/60 bg-indigo-950/30 px-4 py-3 text-sm text-slate-200 space-y-1">
      <div>{sentence}</div>
      {where && (
        <div className="text-slate-400">Now {fmt(currentPrice as number)}: {where}</div>
      )}
    </div>
  );
}

export default function TpsPlanCard({ tpsPlan, title = 'TPS v0.1', withheldReason }: TpsPlanCardProps) {
  const [copied, setCopied] = useState(false);
  const hasPlan = !!tpsPlan && tpsPlan.trim().length > 0;
  const displayText = hasPlan ? formatTpsPlan(tpsPlan) : '';

  if (!hasPlan) {
    const reason = withheldReason?.replace(/^\s*Trade plan withheld:\s*/i, '').trim();
    if (!reason) return null;
    return (
      <div className="rounded-lg border border-amber-700/60 bg-amber-950/20 px-4 py-3 text-sm text-amber-200">
        <span className="font-semibold">Trade plan withheld:</span> {reason}
      </div>
    );
  }

  const handleCopy = () => {
    if (!navigator?.clipboard?.writeText) return;
    navigator.clipboard.writeText(displayText).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }).catch(() => {});
  };

  return (
    <div className="rounded-lg border border-indigo-700/60 bg-indigo-950/30 overflow-hidden">
      <div className="flex items-center justify-between px-4 py-2.5 border-b border-indigo-700/40 bg-indigo-900/30">
        <div className="flex items-center gap-2">
          <svg className="w-4 h-4 text-indigo-400 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2" />
          </svg>
          <span className="text-xs font-semibold uppercase tracking-widest text-indigo-300">
            {title}
          </span>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-xs text-indigo-500 font-mono">JSON</span>
          <button
            type="button"
            onClick={handleCopy}
            className={`inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs font-medium transition-colors ${
              copied
                ? 'border-emerald-500/70 bg-emerald-500/10 text-emerald-300'
                : 'border-indigo-500/40 text-indigo-200 hover:bg-indigo-500/10'
            }`}
            title={copied ? 'Copied!' : 'Copy JSON plan'}
            aria-label="Copy JSON plan"
          >
            {copied ? (
              <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
              </svg>
            ) : (
              <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
              </svg>
            )}
            <span>{copied ? 'Copied!' : 'Copy JSON'}</span>
          </button>
        </div>
      </div>
      <div className="p-4">
        <pre className="bg-slate-900 rounded-lg p-4 overflow-x-auto text-sm font-mono leading-relaxed whitespace-pre">
          {displayText.split('\n').map((line, i) => {
            const keyMatch = line.match(/^(\s*)("[\w_]+")(\s*:\s*)(.*)$/);
            if (keyMatch) {
              const [, indent, key, colon, val] = keyMatch;
              const isString = val.startsWith('"');
              const isNumber = /^-?\d/.test(val.trim());
              const isBool = val.trim() === 'true' || val.trim() === 'false';
              const isNull = val.trim() === 'null';
              return (
                <span key={i}>
                  {indent}
                  <span className="text-sky-300">{key}</span>
                  <span className="text-slate-400">{colon}</span>
                  <span className={
                    isString ? 'text-amber-300' :
                    isNumber ? 'text-green-300' :
                    isBool || isNull ? 'text-purple-300' :
                    'text-slate-300'
                  }>{val}</span>
                  {'\n'}
                </span>
              );
            }
            return <span key={i} className="text-slate-400">{line}{'\n'}</span>;
          })}
        </pre>
      </div>
    </div>
  );
}
