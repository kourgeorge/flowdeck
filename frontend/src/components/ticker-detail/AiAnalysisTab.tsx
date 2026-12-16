import { useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router-dom';
import type { AnalysisStatus, TickerPageData } from '../../services/types';
import ReportTabs, { OVERVIEW_TAB_KEY } from '../ReportTabs';
import ReportViewer from '../ReportViewer';
import HierarchicalMindMap from '../HierarchicalMindMap';
import { TpsLevelsSummary } from '../TpsPlanCard';
import AIAnalysisLoadingView from '../AIAnalysisLoadingView';
import { parseReportDate } from '../../utils/date';
import AspectSpiderChart, { getAnalysisScoreEntries } from '../AspectSpiderChart';
import ReturnScenarioBar from '../ReturnScenarioBar';
import { describeFilingsAfter, type FilingAfterReport } from './format';

// Mirrors backend RunComparison (TickerPageData.run_comparison). Null for a
// first run or while generating; the backend leaves out any score missing in
// either run, so every arrow shown here compares two real scores.
interface RunComparison {
  previous_run_id: number | null;
  previous_date: string | null;
  previous_call: string | null;
  current_call: string | null;
  call_changed: boolean;
  call_unchanged: boolean;
  score_changes: { report_type: string; name: string; previous: number; current: number }[];
  new_reports: { report_type: string; name: string }[];
  dropped_reports: { report_type: string; name: string }[];
}

function RunChanges({ comparison }: { comparison: RunComparison }) {
  const { previous_call, current_call, previous_date, call_changed, call_unchanged, score_changes, new_reports, dropped_reports } = comparison;
  const since = previous_date ? ` on ${previous_date}` : '';
  return (
    <div className="mt-1 text-xs text-gray-400 space-y-0.5">
      {/* A run with no call (structured answer failed) must not read as "same call". */}
      {previous_call && (call_changed || call_unchanged || !current_call) && (
        <div>
          {call_changed
            ? `Was ${previous_call}${since}`
            : call_unchanged
              ? `Same call as${since || ' last run'}`
              : `No call in this run (was ${previous_call}${since})`}
        </div>
      )}
      {score_changes.map((c) => (
        <div key={c.report_type}>
          {c.name} {c.previous} <span className={c.current > c.previous ? 'text-green-400' : 'text-red-400'}>{'\u2192'}</span> {c.current}
        </div>
      ))}
      {new_reports.map((r) => <div key={`new-${r.report_type}`}>{r.name}: new</div>)}
      {dropped_reports.map((r) => <div key={`gone-${r.report_type}`}>{r.name}: not in this run</div>)}
    </div>
  );
}

interface AiAnalysisTabProps {
  stockData: TickerPageData;
  quote: TickerPageData['quote'] | null | undefined;
  companyInfo: { name: string } | null;
  canAccessGuestPreviewContent: boolean;
  onRequireSignIn: () => void;
  analysisError: string | null;
  setAnalysisError: (value: string | null) => void;
  selectedRunId: number | null;
  activeReportsSource: any;
  analysisReferencePriceFromMetadata: number | null | undefined;
  analysisReferencePrice: number | null;
  activeAnalysisDate: string | null | undefined;
  modelsUsed: any;
  activeRecommendation: string | null;
  runSelectorRef: RefObject<HTMLDivElement>;
  runDropdownRef: RefObject<HTMLDivElement>;
  runDropdownPosition: { top: number; left: number; width: number } | null;
  runSelectorOpen: boolean;
  setRunSelectorOpen: (update: boolean | ((open: boolean) => boolean)) => void;
  isLoadingHistoricalRun: boolean;
  historicalReportsData: Record<string, any> | null;
  handleSelectHistoricalRun: (analysisRunId: number | null) => void | Promise<void>;
  handleGenerateReport: (source?: 'fresh' | 'generate') => void | Promise<void>;
  isSignedIn: boolean;
  /** From GET /api/me; null when unknown (signed out, or the request failed). */
  tokenBalance: number | null;
  analysisCost: number | null;
  isStartingAnalysis: boolean;
  availableReports: string[];
  selectedReport: string | null;
  handleSelectReport: (reportType: string) => void;
  reportScores: Record<string, { score: number | null; score_label: string | null }>;
  currentReportContent: any;
  currentReportScore: any;
  currentReportScoreLabel: any;
  currentReportData: any;
  analysisProgress: AnalysisStatus | null;
  /** SEC filings on or after the shown report's date; null when unknown (show nothing). */
  filingsAfterReport?: FilingAfterReport[] | null;
  /** YYYY-MM-DD of the report picked in the run picker. */
  activeAnalysisDateKey?: string | null;
}

export default function AiAnalysisTab({
  stockData, quote, companyInfo, canAccessGuestPreviewContent, onRequireSignIn,
  analysisError, setAnalysisError, selectedRunId, activeReportsSource,
  analysisReferencePriceFromMetadata, analysisReferencePrice, activeAnalysisDate, modelsUsed,
  activeRecommendation, runSelectorRef, runDropdownRef, runDropdownPosition, runSelectorOpen,
  setRunSelectorOpen, isLoadingHistoricalRun, historicalReportsData, handleSelectHistoricalRun,
  handleGenerateReport, isSignedIn, tokenBalance, analysisCost, isStartingAnalysis, availableReports, selectedReport, handleSelectReport,
  reportScores, currentReportContent, currentReportScore, currentReportScoreLabel,
  currentReportData, analysisProgress, filingsAfterReport = null, activeAnalysisDateKey = null,
}: AiAnalysisTabProps) {
  const newerFilingsNote = describeFilingsAfter(filingsAfterReport, activeAnalysisDateKey);
  const runComparison = (stockData as TickerPageData & { run_comparison?: RunComparison | null }).run_comparison ?? null;
  // Only this tab uses these two, so they live here rather than in the shell.
  const [shareCopied, setShareCopied] = useState(false);
  const [confirmSource, setConfirmSource] = useState<'fresh' | 'generate' | null>(null);
  // Only block when both numbers are known; otherwise the backend's 402 decides.
  const cannotAfford = isSignedIn && tokenBalance != null && analysisCost != null && tokenBalance < analysisCost;
  const costSuffix = isSignedIn && analysisCost != null ? ` · ${analysisCost.toLocaleString()} tokens` : '';
  const todaysReportTime = isSignedIn ? todaysCompletedReportTime(stockData) : null;
  // A second run on the same day costs the full price again and rarely changes
  // much, so ask first. Any completed report counts, whoever started it.
  const requestRun = (source: 'fresh' | 'generate') => {
    if (cannotAfford) return;
    if (todaysReportTime) { setConfirmSource(source); return; }
    void handleGenerateReport(source);
  };
  const [showModelNames, setShowModelNames] = useState(() => {
    try {
      return localStorage.getItem('flowdeck_show_model_names') === 'true';
    } catch {
      return false;
    }
  });

  return (
      <div className="space-y-4">
        {!canAccessGuestPreviewContent ? (
          <div className="flex flex-col items-center justify-center py-16 rounded-lg border border-gray-700 bg-gray-800/60">
            <svg className="w-10 h-10 text-gray-400 mb-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z" />
            </svg>
            <h3 className="text-lg font-semibold text-white mb-2">Sign in to view AI Analysis</h3>
            <p className="text-gray-400 text-sm mb-5 text-center max-w-xs">Create a free account to access AI-powered stock analysis reports.</p>
            <button onClick={() => onRequireSignIn()}
              className="px-6 py-2.5 bg-blue-600 hover:bg-blue-700 text-white font-semibold rounded-lg transition-colors">Sign In / Register</button>
          </div>
        ) : (
          <>
            {analysisError && (
              <div className="flex items-center gap-3 rounded-lg border border-red-800 bg-red-950/50 px-4 py-3 text-red-200" role="alert">
                <svg className="h-5 w-5 shrink-0 text-red-400" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                <span>{analysisError}</span>
                <button type="button" onClick={() => setAnalysisError(null)} className="ml-auto rounded p-1 text-red-300 hover:bg-red-900/50" aria-label="Dismiss">
                  <svg className="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" /></svg>
                </button>
              </div>
            )}
            {stockData.has_reports && (stockData.report_date || selectedRunId != null) && (() => {
              const summaryScoreEntries = getAnalysisScoreEntries(activeReportsSource ?? null);
              const activeConfidence = selectedRunId ? null : stockData.recommendation?.confidence ?? null;
              const planReport = activeReportsSource?.investment_plan;
              // A scenario with no fair value is null (the valuation refused to compute): hide it,
              // and hide the whole bar when the base is missing, rather than show a made-up level.
              const finiteOrNull = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null);
              const activeExpected = finiteOrNull(selectedRunId ? planReport?.expected_return_pct : stockData.expected_return_pct);
              const activeBear = finiteOrNull(selectedRunId ? planReport?.bear_case_return_pct : stockData.bear_case_return_pct);
              const activeBull = finiteOrNull(selectedRunId ? planReport?.bull_case_return_pct : stockData.bull_case_return_pct);
              const activeReferencePrice = analysisReferencePriceFromMetadata ?? analysisReferencePrice;
              const activeCurrency = planReport?.currency ?? quote?.currency ?? stockData.quote?.currency ?? null;
              const hasReturnScenarios = activeExpected != null;
              return (
              <>
              <div className="bg-gradient-to-r from-blue-900/50 to-purple-900/50 rounded-lg border border-blue-700/50 p-5">
                <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3">
                  <div className="flex-1">
                    <div className="text-sm text-gray-400 mb-0.5">
                      {stockData.is_generating ? 'Status' : 'Last Analysis Date'}
                    </div>
                    <div className="text-lg font-semibold text-white flex items-center gap-2 flex-wrap">
                      {stockData.is_generating ? (
                        <span className="inline-flex items-center gap-1.5 text-amber-400">
                          <svg className="w-4 h-4 animate-spin shrink-0" fill="none" viewBox="0 0 24 24">
                            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                          </svg>
                          Running…
                        </span>
                      ) : (
                        parseReportDate(activeAnalysisDate)?.toLocaleDateString('en-US', { year: 'numeric', month: 'long', day: 'numeric' }) ?? 'N/A'
                      )}
                    </div>
                    {!stockData.is_generating && newerFilingsNote && (
                      <div className="text-xs text-amber-300 mt-0.5">{newerFilingsNote}</div>
                    )}
                    {/* Only opens chat with ticker questions; nothing is sent or charged until the user asks. */}
                    <Link
                      to={`/chat?ticker=${encodeURIComponent(stockData.ticker)}`}
                      className="inline-flex items-center gap-1 mt-1 text-xs text-blue-300 hover:text-blue-200 underline"
                    >
                      Ask the assistant about {stockData.ticker}
                    </Link>
                    {modelsUsed && (modelsUsed.provider || modelsUsed.deep_think || modelsUsed.quick_think) && (
                      <div className="text-xs text-gray-400 mt-0.5 space-y-0.5">
                        {showModelNames ? (
                          <>
                            {modelsUsed.provider && <div>Provider: {modelsUsed.provider}</div>}
                            {(modelsUsed.deep_think || modelsUsed.quick_think) && (
                              <div>
                                {modelsUsed.deep_think && <span>Deep: {modelsUsed.deep_think}</span>}
                                {modelsUsed.deep_think && modelsUsed.quick_think && <span className="mx-1">·</span>}
                                {modelsUsed.quick_think && <span>Fast: {modelsUsed.quick_think}</span>}
                              </div>
                            )}
                            <button type="button" onClick={() => { setShowModelNames(false); try { localStorage.setItem('flowdeck_show_model_names', 'false'); } catch {} }} className="text-gray-500 hover:text-gray-300 underline">Hide model names</button>
                          </>
                        ) : (
                          <button type="button" onClick={() => { setShowModelNames(true); try { localStorage.setItem('flowdeck_show_model_names', 'true'); } catch {} }} className="text-gray-500 hover:text-gray-300 underline">Show model names</button>
                        )}
                        {!selectedRunId && stockData.report_days_ago != null && stockData.report_days_ago > 7 && <div className="text-amber-400/90">Consider re-running for fresh insights.</div>}
                      </div>
                    )}
                  </div>
                  {/* Radar chart + decision */}
                  <div className="flex items-center gap-4 shrink-0">
                    {summaryScoreEntries.length >= 3 && (
                      <AspectSpiderChart scoreEntries={summaryScoreEntries} size={80} />
                    )}
                    <div className="text-right">
                      <div className="text-sm text-gray-400 mb-0.5">AI Decision</div>
                      <div className={`text-2xl font-bold ${activeRecommendation === 'BUY' ? 'text-green-400' : activeRecommendation === 'SELL' ? 'text-red-400' : activeRecommendation === 'HOLD' ? 'text-yellow-400' : 'text-white'}`}>
                        {activeRecommendation || 'N/A'}
                      </div>
                      {activeConfidence != null && <div className="text-sm text-gray-400 mt-0.5">Confidence: {(activeConfidence * 100).toFixed(0)}%</div>}
                      {/* Only for the latest run: the comparison is latest vs the run before it. */}
                      {!selectedRunId && runComparison && <RunChanges comparison={runComparison} />}
                    </div>
                  </div>
                </div>
                <div className="mt-3 pt-3 border-t border-gray-600/50 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
                  <div className="flex-1">
                    {hasReturnScenarios && (
                      <ReturnScenarioBar
                        expected={activeExpected}
                        bear={activeBear}
                        bull={activeBull}
                        referencePrice={activeReferencePrice}
                        currency={activeCurrency}
                        compact
                      />
                    )}
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    {stockData.share_url && !selectedRunId && (
                      <button
                        type="button"
                        onClick={() => {
                          if (stockData.share_url) {
                            navigator.clipboard.writeText(stockData.share_url);
                            setShareCopied(true);
                            setTimeout(() => setShareCopied(false), 2000);
                          }
                        }}
                        className="flex items-center gap-1.5 px-3 py-2 rounded-lg border border-gray-500 text-gray-300 hover:bg-gray-700/80 hover:text-white transition-colors text-sm"
                        title="Copy shareable link (viewable without login)"
                      >
                        {shareCopied ? (
                          <span className="text-green-400">Copied!</span>
                        ) : (
                          <>
                            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8.684 13.342C8.886 12.938 9 12.482 9 12c0-.482-.114-.938-.316-1.342m0 2.684a3 3 0 110-2.684m0 2.684l6.632 3.316m-6.632-6l6.632-3.316m0 0a3 3 0 105.367-2.684 3 3 0 00-5.367 2.684zm0 9.316a3 3 0 105.368 2.684 3 3 0 00-5.368-2.684z" /></svg>
                            <span>Share</span>
                          </>
                        )}
                      </button>
                    )}
                  <div className="flex flex-col items-end gap-1">
                  <div ref={runSelectorRef} className="relative flex items-stretch w-fit max-w-full rounded-lg border border-blue-500 bg-blue-600 hover:bg-blue-700 transition-colors">
                      <button
                        type="button"
                        onClick={() => requestRun('fresh')}
                        disabled={isStartingAnalysis || stockData.is_generating || cannotAfford}
                        className={`flex items-center gap-2 px-4 py-2 text-white font-medium transition-colors ${isStartingAnalysis || stockData.is_generating || cannotAfford ? 'bg-blue-500/60 cursor-default opacity-80' : ''} ${(stockData.historical_analyses?.length ?? 0) > 1 ? 'pr-2 rounded-l-lg' : 'rounded-lg'}`}
                      >
                        {isStartingAnalysis ? (
                          <svg className="w-4 h-4 animate-spin shrink-0" fill="none" viewBox="0 0 24 24">
                            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                          </svg>
                        ) : stockData.is_generating ? (
                          <svg className="w-4 h-4 animate-spin shrink-0" fill="none" viewBox="0 0 24 24">
                            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                          </svg>
                        ) : (
                          <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" /></svg>
                        )}
                        {isStartingAnalysis ? 'Starting...' : stockData.is_generating ? 'Running…' : `Run Fresh Analysis${costSuffix}`}
                      </button>
                      {stockData.has_reports && (stockData.historical_analyses?.length ?? 0) > 1 && (
                        <>
                          <div className="w-px bg-white/20 shrink-0" aria-hidden />
                          <button
                            type="button"
                            disabled={isLoadingHistoricalRun}
                            onClick={() => setRunSelectorOpen((o) => !o)}
                            className="flex items-center justify-center px-2 py-2 text-white/90 hover:bg-white/10 transition-colors disabled:opacity-50 rounded-r-lg"
                            title="Previous analysis runs"
                            aria-label="Previous analysis runs"
                          >
                            {isLoadingHistoricalRun ? (
                              <svg className="w-4 h-4 animate-spin shrink-0" fill="none" viewBox="0 0 24 24">
                                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                              </svg>
                            ) : (
                              <svg className={`w-4 h-4 transition-transform ${runSelectorOpen ? 'rotate-180' : ''}`} fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
                              </svg>
                            )}
                          </button>
                          {runSelectorOpen && runDropdownPosition && createPortal(
                            <div
                              ref={runDropdownRef}
                              className="min-w-[200px] bg-gray-900 border border-gray-600 rounded-lg shadow-xl overflow-hidden"
                              style={{
                                position: 'fixed',
                                top: runDropdownPosition.top,
                                left: runDropdownPosition.left,
                                width: runDropdownPosition.width,
                                zIndex: 9999,
                              }}
                            >
                              <div className="px-3 py-1.5 border-b border-gray-700">
                                <span className="text-xs text-gray-400 font-medium uppercase tracking-wide">Analysis runs</span>
                              </div>
                              <ul className="max-h-52 overflow-y-auto py-1">
                                <li>
                                  <button
                                    type="button"
                                    onClick={() => { handleSelectHistoricalRun(null); setRunSelectorOpen(false); }}
                                    className={`w-full text-left px-3 py-2 text-xs flex items-center justify-between gap-2 transition-colors ${
                                      !selectedRunId ? 'bg-blue-900/50 text-blue-200' : 'text-gray-300 hover:bg-gray-800 hover:text-white'
                                    }`}
                                  >
                                    <span className="font-medium">Latest</span>
                                    <span className="text-gray-500 shrink-0">{stockData.report_date ?? ''}</span>
                                  </button>
                                </li>
                                {stockData.historical_analyses.slice(1).map((h) => (
                                  <li key={h.analysis_run_id}>
                                    <button
                                      type="button"
                                      onClick={() => { handleSelectHistoricalRun(h.analysis_run_id); setRunSelectorOpen(false); }}
                                      className={`w-full text-left px-3 py-2 text-xs flex items-center justify-between gap-2 transition-colors ${
                                        selectedRunId === h.analysis_run_id ? 'bg-blue-900/50 text-blue-200' : 'text-gray-300 hover:bg-gray-800 hover:text-white'
                                      }`}
                                    >
                                      <span>{h.date}</span>
                                      {h.recommendation && (
                                        <span className={`shrink-0 font-semibold ${
                                          h.recommendation === 'BUY' ? 'text-green-400' :
                                          h.recommendation === 'SELL' ? 'text-red-400' :
                                          h.recommendation === 'HOLD' ? 'text-yellow-400' : 'text-gray-400'
                                        }`}>{h.recommendation}</span>
                                      )}
                                    </button>
                                  </li>
                                ))}
                              </ul>
                            </div>,
                            document.body
                          )}
                        </>
                      )}
                    </div>
                    <RunCostNote isSignedIn={isSignedIn} tokenBalance={tokenBalance} cannotAfford={cannotAfford} analysisCost={analysisCost} />
                  </div>
                  </div>
                </div>
              </div>
              </>
              );
            })()}
            <div className="bg-gray-800 rounded-lg border border-gray-700 p-4">
              {((stockData.has_reports && !stockData.is_generating) || (selectedRunId && historicalReportsData)) && (
                <div>
                  <div className="flex items-center justify-between gap-3 mb-3 pb-2 border-b border-gray-700">
                    <span className="text-sm text-amber-400/90">For informational purposes only. Not investment advice.</span>
                    {stockData.share_url && !selectedRunId && (
                      <button
                        type="button"
                        onClick={() => {
                          if (stockData.share_url) {
                            navigator.clipboard.writeText(stockData.share_url);
                            setShareCopied(true);
                            setTimeout(() => setShareCopied(false), 2000);
                          }
                        }}
                        className="flex items-center gap-2 text-sm text-gray-400 hover:text-white transition-colors"
                        title="Copy link — anyone with the link can view this report without signing in"
                      >
                        {shareCopied ? (
                          <span className="text-green-400">Link copied!</span>
                        ) : (
                          <>
                            <svg className="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8.684 13.342C8.886 12.938 9 12.482 9 12c0-.482-.114-.938-.316-1.342m0 2.684a3 3 0 110-2.684m0 2.684l6.632 3.316m-6.632-6l6.632-3.316m0 0a3 3 0 105.367-2.684 3 3 0 00-5.367 2.684zm0 9.316a3 3 0 105.368 2.684 3 3 0 00-5.368-2.684z" /></svg>
                            <span>Copy share link</span>
                          </>
                        )}
                      </button>
                    )}
                  </div>
                  <ReportTabs
                    availableReports={availableReports}
                    selectedReport={selectedReport}
                    onSelectReport={handleSelectReport}
                    reportScores={reportScores}
                    showOverviewTab
                  />
                  <div className="mt-4">
                    {(selectedReport === null || selectedReport === OVERVIEW_TAB_KEY) && availableReports.length > 0 ? (
                      (availableReports.includes('investment_plan') || availableReports.includes('final_trade_decision')) ? (
                        <HierarchicalMindMap
                          ticker={stockData.ticker}
                          companyName={companyInfo?.name ?? null}
                          recommendation={activeRecommendation}
                          reports={activeReportsSource ?? {}}
                          onOpenReport={handleSelectReport}
                        />
                      ) : (
                        <div className="bg-gray-800 rounded-lg border border-gray-700 p-8 text-center">
                          <p className="text-gray-300 mb-4">
                            The overview is available only when the full analysis has completed. Please re-run the analysis to see the overview.
                          </p>
                          <button
                            type="button"
                            onClick={() => requestRun('fresh')}
                            disabled={isStartingAnalysis || stockData.is_generating || cannotAfford}
                            className="inline-flex items-center gap-2 px-5 py-2.5 text-white font-semibold rounded-lg bg-blue-600 hover:bg-blue-700 disabled:opacity-70 disabled:cursor-not-allowed transition-colors"
                          >
                            {isStartingAnalysis || stockData.is_generating ? (
                              <>
                                <svg className="w-4 h-4 animate-spin shrink-0" fill="none" viewBox="0 0 24 24">
                                  <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                                  <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                                </svg>
                                {stockData.is_generating ? 'Running…' : 'Starting...'}
                              </>
                            ) : (
                              `Run Fresh Analysis${costSuffix}`
                            )}
                          </button>
                          <div className="mt-2 flex justify-center">
                            <RunCostNote isSignedIn={isSignedIn} tokenBalance={tokenBalance} cannotAfford={cannotAfford} analysisCost={analysisCost} />
                          </div>
                        </div>
                      )
                    ) : (
                      <>
                      {/* Plain-words plan and where the live quote sits against it; only with a
                          published plan, so a withheld plan shows just the withheld notice. */}
                      {selectedReport === 'trader_investment_plan' && !!currentReportData?.tps_plan?.trim() && (
                        <div className="mb-4">
                          <TpsLevelsSummary
                            levels={currentReportData?.tps_levels ?? null}
                            currentPrice={quote?.current_price ?? stockData.quote?.current_price ?? null}
                          />
                        </div>
                      )}
                      <ReportViewer content={currentReportContent} score={currentReportScore} scoreLabel={currentReportScoreLabel}
                        keyTakeaways={currentReportData?.key_takeaways}
                        analysisDate={currentReportData?.analysis_date ?? activeAnalysisDate}
                        reportType={selectedReport}
                        bullViewpoint={currentReportData?.bull_viewpoint} bearViewpoint={currentReportData?.bear_viewpoint}
                        riskyViewpoint={currentReportData?.risky_viewpoint} safeViewpoint={currentReportData?.safe_viewpoint}
                        neutralViewpoint={currentReportData?.neutral_viewpoint}
                        tpsPlan={currentReportData?.tps_plan}
                        resources={currentReportData?.resources ?? null}
                        agentSteps={currentReportData?.agent_steps ?? null}
                        valuationBridge={currentReportData?.valuation_bridge ?? null}
                        valuationSensitivity={currentReportData?.valuation_sensitivity ?? null} />
                      </>
                    )}
                  </div>
                </div>
              )}
              {!stockData.has_reports && !stockData.is_generating && (
                <div className="text-center py-8">
                  <p className="text-gray-400 mb-4">No analysis reports available yet.</p>
                  <button
                    type="button"
                    onClick={() => requestRun('generate')}
                    disabled={isStartingAnalysis || cannotAfford}
                    className={`px-6 py-3 text-white font-semibold rounded-lg transition-colors ${
                      isStartingAnalysis || cannotAfford ? 'bg-blue-500/60 cursor-default opacity-80' : 'bg-blue-600 hover:bg-blue-700'
                    }`}
                  >
                    {isStartingAnalysis ? 'Starting Analysis...' : `Generate Analysis Report${costSuffix} →`}
                  </button>
                  <div className="mt-2 flex justify-center">
                    <RunCostNote isSignedIn={isSignedIn} tokenBalance={tokenBalance} cannotAfford={cannotAfford} analysisCost={analysisCost} />
                  </div>
                </div>
              )}
              {stockData.is_generating && !(selectedRunId && historicalReportsData) && (
                <AIAnalysisLoadingView
                  status={analysisProgress?.status}
                  existingReportKeys={Object.keys(stockData.reports || {})}
                  agentStatuses={analysisProgress?.agent_statuses ?? null}
                  currentAgent={analysisProgress?.current_agent ?? null}
                  currentAgents={analysisProgress?.current_agents ?? null}
                  liveActivities={analysisProgress?.live_activities ?? null}
                  liveTrace={analysisProgress?.live_trace ?? null}
                />
              )}
            </div>
          </>
        )}
        {confirmSource && todaysReportTime && createPortal(
          <div className="fixed inset-0 z-[10000] flex items-center justify-center bg-black/60 px-4" role="dialog" aria-modal="true" aria-labelledby="same-day-run-title">
            <div className="w-full max-w-sm rounded-lg border border-gray-600 bg-gray-900 p-5 shadow-xl">
              <p id="same-day-run-title" className="text-white">
                There is already a report from today ({todaysReportTime}).{' '}
                {analysisCost != null ? `Spend ${analysisCost.toLocaleString()} tokens on a new one?` : 'Spend tokens on a new one?'}
              </p>
              <div className="mt-4 flex justify-end gap-2">
                <button type="button" onClick={() => setConfirmSource(null)}
                  className="px-4 py-2 rounded-lg border border-gray-500 text-gray-300 hover:bg-gray-800 hover:text-white text-sm">Cancel</button>
                <button type="button"
                  onClick={() => { const source = confirmSource; setConfirmSource(null); void handleGenerateReport(source); }}
                  className="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-medium text-sm">Run new analysis</button>
              </div>
            </div>
          </div>,
          document.body
        )}
      </div>
  );
}

/**
 * Local time of the latest completed report when it is from today, else null.
 * report_date is "YYYY-MM-DD HH:MM" in UTC (from Execution.created_at), and the
 * backend's "today" for analysis_date is the UTC day, so compare in UTC.
 * Anything else ("Generating...", a bare date) gets no prompt rather than a guess.
 */
function todaysCompletedReportTime(stockData: TickerPageData): string | null {
  if (!stockData.has_reports || stockData.is_generating) return null;
  const m = /^(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2})/.exec(stockData.report_date ?? '');
  if (!m || m[1] !== new Date().toISOString().slice(0, 10)) return null;
  const when = new Date(`${m[1]}T${m[2]}:${m[3]}:00Z`);
  if (Number.isNaN(when.getTime())) return null;
  return when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function RunCostNote({ isSignedIn, tokenBalance, cannotAfford, analysisCost }: {
  isSignedIn: boolean;
  tokenBalance: number | null;
  cannotAfford: boolean;
  analysisCost: number | null;
}) {
  if (!isSignedIn || tokenBalance == null) return null;
  return (
    <div className={`text-xs ${cannotAfford ? 'text-amber-300' : 'text-gray-400'}`}>
      Balance: {tokenBalance.toLocaleString()} tokens
      {cannotAfford && analysisCost != null && (
        <>
          {' '}· need {analysisCost.toLocaleString()}.{' '}
          <Link to="/profile#overview" className="underline text-blue-300 hover:text-blue-200">Buy tokens</Link>
        </>
      )}
    </div>
  );
}
