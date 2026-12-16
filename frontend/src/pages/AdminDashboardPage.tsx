import { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { Link, Navigate, useSearchParams } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import PageHeader from '../components/PageHeader';
import {
  adminApi,
  type AdminStats,
  type AdminUserItem,
  type AdminReportItem,
  type AdminReportDetail,
  type AdminAnalysisItem,
  type AdminSubscriptionItem,
  type AdminAccuracyResponse,
  type AnalysisDailyCount,
  type ViewsDailyCount,
  type AdminReportViewRunItem,
  type AdminReportViewItem,
  type MissionControlTickerItem,
  type RunningAnalysisItem,
} from '../services/adminApi';
import {
  formatDate,
  compareNullableNumber,
  compareNullableString,
  quoteTypeSortRank,
  summarizeMissionRunResult,
} from '../components/admin/adminUtils';
import VersionBadge from '../components/admin/VersionBadge';
import JsonViewer from '../components/admin/JsonViewer';
import OverviewTab from '../components/admin/OverviewTab';
import MissionControlTab from '../components/admin/MissionControlTab';
import UsersTab from '../components/admin/UsersTab';
import AnalyticsTab from '../components/admin/AnalyticsTab';
import Pagination from '../components/admin/Pagination';

type AdminTab = 'overview' | 'mission-control' | 'users' | 'analytics' | 'accuracy';
const ADMIN_TAB_IDS: AdminTab[] = ['overview', 'mission-control', 'users', 'analytics', 'accuracy'];
type MissionSortKey = 'ticker' | 'company' | 'type' | 'market_cap' | 'sector' | 'industry' | 'last_completed' | 'reports' | 'status' | 'priority' | 'subscriptions';
type MissionSortDirection = 'asc' | 'desc';
type ViewRunsSortKey = 'ticker' | 'analysis_run_id' | 'unique_views' | 'viewed';
type ViewRunsSortDirection = 'asc' | 'desc';

export function AdminDashboardContent() {
  const { user } = useAuth();
  const [searchParams, setSearchParams] = useSearchParams();
  const [activeTab, setActiveTab] = useState<AdminTab>('overview');
  const [stats, setStats] = useState<AdminStats | null>(null);
  const [users, setUsers] = useState<AdminUserItem[]>([]);
  const [usersTotal, setUsersTotal] = useState(0);
  const [reports, setReports] = useState<AdminReportItem[]>([]);
  const [reportsTotal, setReportsTotal] = useState(0);
  const [selectedReport, setSelectedReport] = useState<AdminReportItem | null>(null);
  const [selectedReportDetail, setSelectedReportDetail] = useState<AdminReportDetail | null>(null);
  const [loadingReportDetail, setLoadingReportDetail] = useState(false);
  const [reportDetailError, setReportDetailError] = useState<string | null>(null);
  const [downloadingAnalysisIds, setDownloadingAnalysisIds] = useState<Set<number>>(new Set());
  const [analyses, setAnalyses] = useState<AdminAnalysisItem[]>([]);
  const [analysesTotal, setAnalysesTotal] = useState(0);
  const [analysisTickerFilter, setAnalysisTickerFilter] = useState('');
  const [analysisCreatorFilter, setAnalysisCreatorFilter] = useState('');
  const [loadingMoreAnalyses, setLoadingMoreAnalyses] = useState(false);
  const analysesContainerRef = useRef<HTMLDivElement>(null);
  const [subscriptions, setSubscriptions] = useState<AdminSubscriptionItem[]>([]);
  const [subscriptionsTotal, setSubscriptionsTotal] = useState(0);
  const [viewRuns, setViewRuns] = useState<AdminReportViewRunItem[]>([]);
  const [viewRunsTotal, setViewRunsTotal] = useState(0);
  const [viewsByRun, setViewsByRun] = useState<Record<string, AdminReportViewItem[]>>({});
  const [expandedViewRunKeys, setExpandedViewRunKeys] = useState<Set<string>>(new Set());
  const [loadingRunViewKeys, setLoadingRunViewKeys] = useState<Set<string>>(new Set());
  const [viewRunsSort, setViewRunsSort] = useState<{
    key: ViewRunsSortKey;
    direction: ViewRunsSortDirection;
  }>({
    key: 'analysis_run_id',
    direction: 'desc',
  });
  const [dailyAnalyses, setDailyAnalyses] = useState<AnalysisDailyCount[]>([]);
  const [dailyViews, setDailyViews] = useState<ViewsDailyCount[]>([]);
  const [analyticsDays, setAnalyticsDays] = useState(30);
  const [accuracyDays, setAccuracyDays] = useState(30);
  const [accuracyData, setAccuracyData] = useState<AdminAccuracyResponse | null>(null);
  const [accuracyLoading, setAccuracyLoading] = useState(false);
  const [accuracyError, setAccuracyError] = useState<string | null>(null);

  const [missionItems, setMissionItems] = useState<MissionControlTickerItem[]>([]);
  const [selectedMissionTickers, setSelectedMissionTickers] = useState<string[]>([]);
  const [missionLoading, setMissionLoading] = useState(false);
  const [runningAnalyses, setRunningAnalyses] = useState<RunningAnalysisItem[]>([]);
  const [runningAnalysesLoading, setRunningAnalysesLoading] = useState(false);
  const [stoppingRunId, setStoppingRunId] = useState<number | null>(null);
  const [missionError, setMissionError] = useState<string | null>(null);
  const [missionActionError, setMissionActionError] = useState<string | null>(null);
  const [missionActionInfo, setMissionActionInfo] = useState<string | null>(null);
  const [missionRunningForTicker, setMissionRunningForTicker] = useState<string | null>(null);
  const [missionBulkRunning, setMissionBulkRunning] = useState(false);
  const [missionForceRerun, setMissionForceRerun] = useState(false);
  const [missionTickerFilter, setMissionTickerFilter] = useState('');
  const [missionSort, setMissionSort] = useState<{
    key: MissionSortKey;
    direction: MissionSortDirection;
  }>({
    key: 'market_cap',
    direction: 'desc',
  });

  const filteredAnalyses = useMemo(() => {
    // Running/failed runs float to the top so they stay visible; everything
    // else keeps the incoming (newest-first) order via a stable sort.
    const statusRank = (status: string) => {
      if (status === 'running') return 0;
      if (status === 'failed') return 1;
      return 2;
    };
    return analyses
      .filter((a) => {
        const tickerOk =
          !analysisTickerFilter ||
          a.ticker.toLowerCase().includes(analysisTickerFilter.trim().toLowerCase());
        const creatorOk =
          !analysisCreatorFilter ||
          a.creator_email.toLowerCase().includes(analysisCreatorFilter.trim().toLowerCase());
        return tickerOk && creatorOk;
      })
      .map((a, index) => ({ a, index }))
      .sort((x, y) => statusRank(x.a.status) - statusRank(y.a.status) || x.index - y.index)
      .map(({ a }) => a);
  }, [analyses, analysisTickerFilter, analysisCreatorFilter]);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [addingForUserId, setAddingForUserId] = useState<number | null>(null);
  const [addTokensError, setAddTokensError] = useState<string | null>(null);
  const [addAmountByUser, setAddAmountByUser] = useState<Record<number, string>>({});
  const [latestReportsCollapsed, setLatestReportsCollapsed] = useState(true);
  const [expandedSubscriptionUserIds, setExpandedSubscriptionUserIds] = useState<Set<number>>(new Set());
  const reportDetailsRef = useRef<Record<number, AdminReportDetail>>({});
  const reportDetailRequestRef = useRef(0);
  const [usersLoading, setUsersLoading] = useState(false);
  const [usersError, setUsersError] = useState<string | null>(null);
  const [usersRevision, setUsersRevision] = useState(0);
  const [usersOffset, setUsersOffset] = useState(0);
  const [usersSearch, setUsersSearch] = useState('');
  const [subscriptionsOffset, setSubscriptionsOffset] = useState(0);
  const [viewRunsOffset, setViewRunsOffset] = useState(0);
  const [analysesOffset, setAnalysesOffset] = useState(0);
  const [dashboardRevision, setDashboardRevision] = useState(0);
  const missionRequestRef = useRef(0);
  const runningRequestRef = useRef(0);


  // Sync URL -> tab state (reload / back restores tab)
  useEffect(() => {
    const tabParam = searchParams.get('tab');
    if (tabParam && ADMIN_TAB_IDS.includes(tabParam as AdminTab)) {
      setActiveTab(tabParam as AdminTab);
    }
  }, [searchParams]);

  const handleAdminTabChange = useCallback((tab: AdminTab) => {
    setActiveTab(tab);
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.set('tab', tab);
      return next;
    }, { replace: false });
  }, [setSearchParams]);

  const subscriptionsByUser = useMemo(() => {
    const byUser = new Map<number, { user_email: string; subscriptions: AdminSubscriptionItem[] }>();
    for (const s of subscriptions) {
      const existing = byUser.get(s.user_id);
      if (existing) {
        existing.subscriptions.push(s);
      } else {
        byUser.set(s.user_id, { user_email: s.user_email, subscriptions: [s] });
      }
    }
    return [...byUser.entries()]
      .map(([user_id, { user_email, subscriptions: subs }]) => ({ user_id, user_email, subscriptions: subs }))
      .sort((a, b) => a.user_email.localeCompare(b.user_email, undefined, { sensitivity: 'base' }));
  }, [subscriptions]);

  const filteredMissionItems = useMemo(() => {
    const query = missionTickerFilter.trim().toLowerCase();
    if (!query) return missionItems;
    return missionItems.filter((item) => {
      const tickerMatches = item.ticker.toLowerCase().includes(query);
      const companyMatches = String(item.name ?? '').toLowerCase().includes(query);
      return tickerMatches || companyMatches;
    });
  }, [missionItems, missionTickerFilter]);

  const sortedMissionItems = useMemo(
    () =>
      [...filteredMissionItems].sort((a, b) => {
        let cmp = 0;
        switch (missionSort.key) {
          case 'ticker':
            cmp = a.ticker.localeCompare(b.ticker, undefined, { sensitivity: 'base' });
            break;
          case 'company':
            cmp = compareNullableString(a.name, b.name);
            break;
          case 'type': {
            const rankDiff = quoteTypeSortRank(a.quote_type) - quoteTypeSortRank(b.quote_type);
            cmp = rankDiff !== 0 ? rankDiff : compareNullableString(a.quote_type, b.quote_type);
            break;
          }
          case 'market_cap':
            cmp = compareNullableNumber(a.market_cap, b.market_cap);
            break;
          case 'sector':
            cmp = compareNullableString(a.sector, b.sector);
            break;
          case 'industry':
            cmp = compareNullableString(a.industry, b.industry);
            break;
          case 'last_completed': {
            const aTime = a.last_completed_at ? new Date(a.last_completed_at).getTime() : null;
            const bTime = b.last_completed_at ? new Date(b.last_completed_at).getTime() : null;
            cmp = compareNullableNumber(aTime, bTime);
            break;
          }
          case 'reports':
            cmp = compareNullableNumber(a.report_count, b.report_count);
            break;
          case 'status':
            cmp = Number(a.is_running) - Number(b.is_running);
            break;
          case 'priority':
            cmp = (a.priority_score ?? 0) - (b.priority_score ?? 0);
            break;
          case 'subscriptions':
            cmp = (a.subscription_count ?? 0) - (b.subscription_count ?? 0);
            break;
          default:
            cmp = 0;
        }
        if (missionSort.direction === 'desc') cmp *= -1;
        if (cmp !== 0) return cmp;
        return a.ticker.localeCompare(b.ticker);
      }),
    [filteredMissionItems, missionSort],
  );

  const sortedViewRuns = useMemo(
    () =>
      [...viewRuns].sort((a, b) => {
        let cmp = 0;
        switch (viewRunsSort.key) {
          case 'ticker':
            cmp = a.ticker.localeCompare(b.ticker, undefined, { sensitivity: 'base' });
            break;
          case 'analysis_run_id':
            cmp = a.analysis_run_id - b.analysis_run_id;
            break;
          case 'unique_views':
            cmp = a.unique_views - b.unique_views;
            break;
          case 'viewed': {
            const aTime = a.last_viewed_at ? new Date(a.last_viewed_at).getTime() : null;
            const bTime = b.last_viewed_at ? new Date(b.last_viewed_at).getTime() : null;
            cmp = compareNullableNumber(aTime, bTime);
            break;
          }
          default:
            cmp = 0;
        }
        if (viewRunsSort.direction === 'desc') cmp *= -1;
        if (cmp !== 0) return cmp;

        const byRunIdDesc = b.analysis_run_id - a.analysis_run_id;
        if (byRunIdDesc !== 0) return byRunIdDesc;
        return a.ticker.localeCompare(b.ticker, undefined, { sensitivity: 'base' });
      }),
    [viewRuns, viewRunsSort],
  );

  const selectedMissionTickerSet = new Set(selectedMissionTickers);
  const allMissionTickers = sortedMissionItems.map((item) => item.ticker);
  const allMissionSelected =
    sortedMissionItems.length > 0 && allMissionTickers.every((ticker) => selectedMissionTickerSet.has(ticker));

  const toggleMissionSort = (key: MissionSortKey) => {
    setMissionSort((prev) => {
      if (prev.key === key) {
        return { key, direction: prev.direction === 'asc' ? 'desc' : 'asc' };
      }
      const defaultDirection: MissionSortDirection =
        key === 'market_cap' || key === 'last_completed' || key === 'reports' || key === 'status' || key === 'priority' || key === 'subscriptions' ? 'desc' : 'asc';
      return { key, direction: defaultDirection };
    });
  };

  const sortIndicator = (key: MissionSortKey): string =>
    missionSort.key === key ? (missionSort.direction === 'asc' ? '↑' : '↓') : '↕';

  const toggleViewRunsSort = (key: ViewRunsSortKey) => {
    setViewRunsSort((prev) => {
      if (prev.key === key) {
        return { key, direction: prev.direction === 'asc' ? 'desc' : 'asc' };
      }
      const defaultDirection: ViewRunsSortDirection =
        key === 'unique_views' || key === 'viewed' || key === 'analysis_run_id' ? 'desc' : 'asc';
      return { key, direction: defaultDirection };
    });
  };

  const viewRunsSortIndicator = (key: ViewRunsSortKey): string =>
    viewRunsSort.key === key ? (viewRunsSort.direction === 'asc' ? '↑' : '↓') : '↕';

  const getSortedRunViews = (runViews: AdminReportViewItem[]): AdminReportViewItem[] => {
    if (runViews.length <= 1) return runViews;
    const sorted = [...runViews];
    if (viewRunsSort.key === 'viewed') {
      sorted.sort((a, b) => new Date(a.viewed_at).getTime() - new Date(b.viewed_at).getTime());
      if (viewRunsSort.direction === 'desc') sorted.reverse();
      return sorted;
    }
    sorted.sort((a, b) => new Date(b.viewed_at).getTime() - new Date(a.viewed_at).getTime());
    return sorted;
  };

  const loadViewsForRun = async (analysisRunId: number, runKey: string) => {
    if (viewsByRun[runKey] || loadingRunViewKeys.has(runKey)) {
      return;
    }
    setLoadingRunViewKeys((prev) => {
      const next = new Set(prev);
      next.add(runKey);
      return next;
    });
    try {
      const res = await adminApi.getViewsForRun(analysisRunId, 5000, 0);
      setViewsByRun((prev) => ({ ...prev, [runKey]: res.views }));
    } catch {
      setUsersError('Could not load report viewers. Collapse and expand the run to retry.');
    } finally {
      setLoadingRunViewKeys((prev) => {
        const next = new Set(prev);
        next.delete(runKey);
        return next;
      });
    }
  };

  const toggleRunExpanded = (ticker: string, analysisRunId: number) => {
    const runKey = `${ticker}::${analysisRunId}`;
    const isExpanded = expandedViewRunKeys.has(runKey);
    if (!isExpanded && !viewsByRun[runKey]) {
      void loadViewsForRun(analysisRunId, runKey);
    }
    setExpandedViewRunKeys((prev) => {
      const next = new Set(prev);
      if (next.has(runKey)) {
        next.delete(runKey);
      } else {
        next.add(runKey);
      }
      return next;
    });
  };

  const refreshRunningAnalyses = async () => {
    const request = ++runningRequestRef.current;
    setRunningAnalysesLoading(true);
    try {
      const list = await adminApi.getRunningAnalyses();
      if (request !== runningRequestRef.current) return;
      setRunningAnalyses(list);
      setMissionError(null);
    } catch {
      if (request === runningRequestRef.current) setMissionError('Could not refresh running analyses. The last known list is shown.');
    } finally {
      if (request === runningRequestRef.current) setRunningAnalysesLoading(false);
    }
  };

  const handleStopRunningAnalysis = async (runId: number) => {
    setStoppingRunId(runId);
    try {
      await adminApi.stopRunningAnalysis(runId);
      await Promise.all([refreshRunningAnalyses(), refreshMissionControl()]);
    } catch (err: unknown) {
      const ax = err as { response?: { data?: { detail?: string } } };
      setMissionActionError(ax.response?.data?.detail ?? 'Could not stop analysis. Please retry.');
    } finally {
      setStoppingRunId(null);
    }
  };

  const refreshMissionControl = async () => {
    const request = ++missionRequestRef.current;
    const runningRequest = ++runningRequestRef.current;
    setMissionLoading(true);
    setMissionError(null);
    try {
      const [res, running] = await Promise.all([
        adminApi.getMissionControl(),
        adminApi.getRunningAnalyses(),
      ]);
      if (request !== missionRequestRef.current) return;
      setMissionItems(res.items);
      if (runningRequest === runningRequestRef.current) setRunningAnalyses(running);
      setSelectedMissionTickers((prev) => {
        const valid = new Set(res.items.map((item) => item.ticker));
        return prev.filter((ticker) => valid.has(ticker));
      });
    } catch (err: unknown) {
      const ax = err as { response?: { data?: { detail?: string } } };
      if (request === missionRequestRef.current) setMissionError(ax.response?.data?.detail ?? 'Failed to load mission control');
    } finally {
      if (request === missionRequestRef.current) setMissionLoading(false);
    }
  };

  const closeReportDetail = useCallback(() => {
    reportDetailRequestRef.current += 1;
    setSelectedReport(null);
    setSelectedReportDetail(null);
    setReportDetailError(null);
    setLoadingReportDetail(false);
  }, []);

  const openReportDetail = useCallback(async (report: AdminReportItem) => {
    const requestId = reportDetailRequestRef.current + 1;
    reportDetailRequestRef.current = requestId;

    setSelectedReport(report);
    setSelectedReportDetail(null);
    setReportDetailError(null);

    const cached = reportDetailsRef.current[report.id];
    if (cached) {
      setSelectedReportDetail(cached);
      setLoadingReportDetail(false);
      return;
    }

    setLoadingReportDetail(true);
    try {
      const detail = await adminApi.getReport(report.id);
      if (reportDetailRequestRef.current !== requestId) return;
      reportDetailsRef.current[report.id] = detail;
      setSelectedReportDetail(detail);
    } catch (err: unknown) {
      if (reportDetailRequestRef.current !== requestId) return;
      const ax = err as { response?: { data?: { detail?: string } } };
      setReportDetailError(ax.response?.data?.detail ?? 'Failed to load report details');
    } finally {
      if (reportDetailRequestRef.current === requestId) {
        setLoadingReportDetail(false);
      }
    }
  }, []);

  const downloadAnalysis = useCallback(async (analysisRunId: number) => {
    setDownloadingAnalysisIds((prev) => {
      const next = new Set(prev);
      next.add(analysisRunId);
      return next;
    });
    try {
      const { blob, filename } = await adminApi.downloadAnalysisReportsZip(analysisRunId);
      const url = window.URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (err: unknown) {
      const ax = err as { response?: { data?: { detail?: string } } };
      window.alert(ax.response?.data?.detail ?? 'Failed to download analysis reports');
    } finally {
      setDownloadingAnalysisIds((prev) => {
        const next = new Set(prev);
        next.delete(analysisRunId);
        return next;
      });
    }
  }, []);

  const selectedReportPayload = useMemo(() => {
    if (!selectedReportDetail) return null;
    return {
      id: selectedReportDetail.id,
      ticker: selectedReportDetail.ticker,
      analysis_run_id: selectedReportDetail.analysis_run_id,
      report_type: selectedReportDetail.report_type,
      created_at: selectedReportDetail.created_at,
      input_tokens: selectedReportDetail.input_tokens ?? null,
      output_tokens: selectedReportDetail.output_tokens ?? null,
      total_tokens: selectedReportDetail.total_tokens ?? null,
      cost_usd: selectedReportDetail.cost_usd ?? null,
      metadata: selectedReportDetail.metadata ?? null,
      ...(selectedReportDetail.metadata == null && selectedReportDetail.metadata_raw
        ? { metadata_raw: selectedReportDetail.metadata_raw }
        : {}),
    };
  }, [selectedReportDetail]);

  const runMissionForTickers = async (tickers: string[], forceOverride?: boolean) => {
    if (tickers.length === 0) return;
    setMissionActionError(null);
    setMissionActionInfo(null);
    try {
      const force = forceOverride ?? missionForceRerun;
      const result = await adminApi.runMissionControl(tickers, force);
      setMissionActionInfo(summarizeMissionRunResult(result));
      if (result.failed.length > 0) {
        const failures = result.failed.map((item) => `${item.ticker}: ${item.error}`).join(' | ');
        setMissionActionError(failures);
      }
      const today = new Date().toISOString().slice(0, 10);
      const fromRun = [
        ...result.triggered,
        ...result.already_running,
      ].map((item) => ({
        analysis_run_id: item.analysis_run_id,
        ticker: item.ticker,
        date: today,
        status: 'running',
        agent_statuses: {},
        current_agent: null,
        current_agents: [],
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      }));
      setRunningAnalyses((prev) => {
        const byId = new Map(prev.map((r) => [r.analysis_run_id, r]));
        fromRun.forEach((r) => byId.set(r.analysis_run_id, r));
        return Array.from(byId.values());
      });
      setMissionItems((prev) =>
        prev.map((item) => {
          const run = fromRun.find((r) => r.ticker === item.ticker);
          if (!run) return item;
          return { ...item, is_running: true, running_analysis_id: run.analysis_run_id };
        }),
      );
      await refreshMissionControl();
    } catch (err: unknown) {
      const ax = err as { response?: { data?: { detail?: string } } };
      setMissionActionError(ax.response?.data?.detail ?? 'Failed to run mission control action');
    }
  };

  useEffect(() => {
    let current = true;
    setLoading(true);
    setError(null);
    void Promise.allSettled([
      adminApi.getStats(), adminApi.getReports(50),
      adminApi.getAnalysesDaily(30), adminApi.getViewsDaily(30),
    ]).then(([summary, recent, activity, views]) => {
      if (!current) return;
      if (summary.status === 'fulfilled') setStats(summary.value);
      if (recent.status === 'fulfilled') { setReports(recent.value.reports); setReportsTotal(recent.value.total); }
      if (activity.status === 'fulfilled') setDailyAnalyses(activity.value.data);
      if (views.status === 'fulfilled') setDailyViews(views.value.data);
      if ([summary, recent, activity, views].some(result => result.status === 'rejected')) {
        setError('Some dashboard data could not be loaded. Retry to refresh it.');
      }
      setLoading(false);
    });
    return () => { current = false; };
  }, [dashboardRevision]);

  useEffect(() => {
    if (activeTab !== 'overview') return;
    let current = true;
    setLoadingMoreAnalyses(true);
    setAnalyses([]);
    void adminApi.getAnalyses(50, analysesOffset, analysisTickerFilter, analysisCreatorFilter).then(result => {
      if (!current) return;
      setAnalyses(result.analyses);
      setAnalysesTotal(result.total);
      if (analysesOffset && analysesOffset >= result.total) setAnalysesOffset(Math.max(0, Math.floor((result.total - 1) / 50) * 50));
    }).catch(() => { if (current) setError('Could not load analyses. Please retry.'); })
      .finally(() => { if (current) setLoadingMoreAnalyses(false); });
    return () => { current = false; };
  }, [activeTab, analysesOffset, analysisTickerFilter, analysisCreatorFilter, dashboardRevision]);

  useEffect(() => {
    if (activeTab !== 'users') return;
    let current = true;
    setUsersLoading(true);
    setUsersError(null);
    setUsers([]); setSubscriptions([]); setViewRuns([]);
    void Promise.allSettled([
      adminApi.getUsers(50, usersOffset, usersSearch),
      adminApi.getSubscriptions(50, subscriptionsOffset),
      adminApi.getViewRuns(50, viewRunsOffset),
    ]).then(([accounts, subs, views]) => {
      if (!current) return;
      if (accounts.status === 'fulfilled') {
        setUsers(accounts.value.users); setUsersTotal(accounts.value.total);
        if (usersOffset && usersOffset >= accounts.value.total) setUsersOffset(Math.max(0, Math.floor((accounts.value.total - 1) / 50) * 50));
      }
      if (subs.status === 'fulfilled') {
        setSubscriptions(subs.value.subscriptions); setSubscriptionsTotal(subs.value.total);
      }
      if (views.status === 'fulfilled') {
        setViewRuns(views.value.runs); setViewRunsTotal(views.value.total_runs_with_views);
      }
      const failed = [accounts.status === 'rejected' && 'users', subs.status === 'rejected' && 'subscriptions', views.status === 'rejected' && 'report views'].filter(Boolean);
      if (failed.length) setUsersError(`Could not load ${failed.join(', ')}. Please retry.`);
      setUsersLoading(false);
    });
    return () => { current = false; };
  }, [activeTab, usersOffset, usersSearch, subscriptionsOffset, viewRunsOffset, usersRevision]);

  useEffect(() => {
    if (activeTab !== 'accuracy') return;
    let current = true;
    setAccuracyLoading(true); setAccuracyError(null); setAccuracyData(null);
    void adminApi.getAnalysisAccuracy(accuracyDays).then(result => {
      if (current) setAccuracyData(result);
    }).catch(() => { if (current) setAccuracyError('Could not load analysis accuracy. Change period or reopen the tab to retry.'); })
      .finally(() => { if (current) setAccuracyLoading(false); });
    return () => { current = false; };
  }, [activeTab, accuracyDays]);

  useEffect(() => {
    if (activeTab !== 'mission-control') return;
    void refreshMissionControl();
    const interval = setInterval(() => { void refreshRunningAnalyses(); }, 10000);
    return () => { clearInterval(interval); ++missionRequestRef.current; ++runningRequestRef.current; };
  }, [activeTab]);

  if (!user) {
    return (
      <div className="min-h-screen p-8">
        <div className="max-w-lg mx-auto text-center text-gray-400">
          <p className="mb-4">Please log in to access the admin dashboard.</p>
          <Link to="/" className="text-blue-400 hover:text-blue-300">
            Go to home
          </Link>
        </div>
      </div>
    );
  }

  if (!user.is_admin) {
    return <Navigate to="/" replace />;
  }

  if (loading && !stats) {
    return (
      <div className="min-h-[60vh] flex items-center justify-center">
        <div className="text-center">
          <svg className="w-8 h-8 text-blue-400 animate-spin mx-auto mb-3" fill="none" viewBox="0 0 24 24">
            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
          </svg>
          <p className="text-gray-400 text-sm">Loading admin dashboard…</p>
        </div>
      </div>
    );
  }

  if (error && !stats) {
    return (
      <div className="min-h-screen p-8">
        <div className="max-w-lg mx-auto text-center text-gray-400">
          <p className="mb-4">{error}</p>
          <button type="button" onClick={() => setDashboardRevision(value => value + 1)} className="mr-4 underline">Retry</button>
          <Link to="/" className="text-blue-400 hover:text-blue-300">
            Go to home
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col min-h-screen">
      <PageHeader
        title="Admin"
        icon={
          <svg fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z" />
          </svg>
        }
      />
      <VersionBadge />
      <div className="flex-1 p-6 md:p-8">
        <div className="max-w-layout mx-auto">
          {error && <div role="alert" className="mb-4 text-red-300">{error} <button type="button" className="underline" onClick={() => setDashboardRevision(value => value + 1)}>Retry</button></div>}
          <div className="border-b border-slate-700 mb-8">
            <div className="flex flex-wrap gap-0.5">
              <button
                type="button"
                onClick={() => handleAdminTabChange('overview')}
                className={`px-2 py-1.5 text-sm font-medium transition-colors ${
                  activeTab === 'overview'
                    ? 'border-b-2 border-blue-500 text-blue-400'
                    : 'text-slate-400 hover:text-slate-300'
                }`}
              >
                Overview
              </button>
              <button
                type="button"
                onClick={() => handleAdminTabChange('mission-control')}
                className={`px-2 py-1.5 text-sm font-medium transition-colors ${
                  activeTab === 'mission-control'
                    ? 'border-b-2 border-blue-500 text-blue-400'
                    : 'text-slate-400 hover:text-slate-300'
                }`}
              >
                Mission control
              </button>
              <button
                type="button"
                onClick={() => handleAdminTabChange('users')}
                className={`px-2 py-1.5 text-sm font-medium transition-colors ${
                  activeTab === 'users'
                    ? 'border-b-2 border-blue-500 text-blue-400'
                    : 'text-slate-400 hover:text-slate-300'
                }`}
              >
                Users
              </button>
              <button
                type="button"
                onClick={() => handleAdminTabChange('analytics')}
                className={`px-2 py-1.5 text-sm font-medium transition-colors ${
                  activeTab === 'analytics'
                    ? 'border-b-2 border-blue-500 text-blue-400'
                    : 'text-slate-400 hover:text-slate-300'
                }`}
              >
                Analytics
              </button>
              <button
                type="button"
                onClick={() => handleAdminTabChange('accuracy')}
                className={`px-2 py-1.5 text-sm font-medium transition-colors ${
                  activeTab === 'accuracy'
                    ? 'border-b-2 border-blue-500 text-blue-400'
                    : 'text-slate-400 hover:text-slate-300'
                }`}
              >
                Accuracy
              </button>
            </div>
          </div>

          {activeTab === 'overview' && (
            <OverviewTab
              stats={stats}
              dailyAnalyses={dailyAnalyses}
              dailyViews={dailyViews}
              analyses={analyses}
              analysesTotal={analysesTotal}
              filteredAnalyses={filteredAnalyses}
              analysisTickerFilter={analysisTickerFilter}
              analysisCreatorFilter={analysisCreatorFilter}
              setAnalysisTickerFilter={value => { setAnalysisTickerFilter(value); setAnalysesOffset(0); }}
              setAnalysisCreatorFilter={value => { setAnalysisCreatorFilter(value); setAnalysesOffset(0); }}
              loadingMoreAnalyses={loadingMoreAnalyses}
              reports={reports}
              reportsTotal={reportsTotal}
              latestReportsCollapsed={latestReportsCollapsed}
              setLatestReportsCollapsed={setLatestReportsCollapsed}
              openReportDetail={openReportDetail}
              onDownloadAnalysis={downloadAnalysis}
              downloadingAnalysisIds={downloadingAnalysisIds}
              onAnalysisDeleted={() => setDashboardRevision(value => value + 1)}
              pagination={<Pagination label="Analyses" offset={analysesOffset} count={analyses.length} total={analysesTotal} pageSize={50} loading={loadingMoreAnalyses} onChange={setAnalysesOffset} />}
              analysesContainerRef={analysesContainerRef}
            />
          )}

          {activeTab === 'mission-control' && (
            <MissionControlTab
              runningAnalyses={runningAnalyses}
              runningAnalysesLoading={runningAnalysesLoading}
              missionLoading={missionLoading}
              stoppingRunId={stoppingRunId}
              handleStopRunningAnalysis={handleStopRunningAnalysis}
              missionTickerFilter={missionTickerFilter}
              setMissionTickerFilter={setMissionTickerFilter}
              refreshMissionControl={refreshMissionControl}
              missionForceRerun={missionForceRerun}
              setMissionForceRerun={setMissionForceRerun}
              selectedMissionTickers={selectedMissionTickers}
              setSelectedMissionTickers={setSelectedMissionTickers}
              missionBulkRunning={missionBulkRunning}
              setMissionBulkRunning={setMissionBulkRunning}
              runMissionForTickers={runMissionForTickers}
              missionActionInfo={missionActionInfo}
              missionActionError={missionActionError}
              missionError={missionError}
              sortedMissionItems={sortedMissionItems}
              missionItems={missionItems}
              selectedMissionTickerSet={selectedMissionTickerSet}
              allMissionTickers={allMissionTickers}
              allMissionSelected={allMissionSelected}
              missionSort={missionSort}
              toggleMissionSort={toggleMissionSort}
              sortIndicator={sortIndicator}
              missionRunningForTicker={missionRunningForTicker}
              setMissionRunningForTicker={setMissionRunningForTicker}
            />
          )}

          {activeTab === 'users' && (
            <div>
            <label className="block mb-4 text-sm text-gray-300">Search users
              <input aria-label="Search users" type="search" maxLength={255} value={usersSearch} onChange={event => { setUsersSearch(event.target.value); setUsersOffset(0); }} className="ml-3 rounded bg-gray-800 border border-gray-600 p-2" />
            </label>
            {usersLoading && <p role="status" className="mb-3 text-gray-300">Loading users and related records…</p>}
            {usersError && <div role="alert" className="mb-4 text-red-300">{usersError} <button type="button" className="underline" onClick={() => setUsersRevision(value => value + 1)}>Retry users data</button></div>}
            <UsersTab
              currentUserId={user.userId}
              onUserDeleted={() => { setUsersRevision(value => value + 1); setDashboardRevision(value => value + 1); }}
              usersPagination={<Pagination label="Users" offset={usersOffset} count={users.length} total={usersTotal} pageSize={50} loading={usersLoading} onChange={setUsersOffset} />}
              subscriptionsPagination={<Pagination label="Subscriptions" offset={subscriptionsOffset} count={subscriptions.length} total={subscriptionsTotal} pageSize={50} loading={usersLoading} onChange={setSubscriptionsOffset} />}
              viewRunsPagination={<Pagination label="Viewed runs" offset={viewRunsOffset} count={viewRuns.length} total={viewRunsTotal} pageSize={50} loading={usersLoading} onChange={setViewRunsOffset} />}
              users={users}
              usersTotal={usersTotal}
              addTokensError={addTokensError}
              setAddTokensError={setAddTokensError}
              addAmountByUser={addAmountByUser}
              setAddAmountByUser={setAddAmountByUser}
              addingForUserId={addingForUserId}
              setAddingForUserId={setAddingForUserId}
              setUsers={setUsers}
              stats={stats}
              viewRuns={viewRuns}
              viewRunsTotal={viewRunsTotal}
              sortedViewRuns={sortedViewRuns}
              viewsByRun={viewsByRun}
              expandedViewRunKeys={expandedViewRunKeys}
              loadingRunViewKeys={loadingRunViewKeys}
              toggleRunExpanded={toggleRunExpanded}
              getSortedRunViews={getSortedRunViews}
              viewRunsSort={viewRunsSort}
              toggleViewRunsSort={toggleViewRunsSort}
              viewRunsSortIndicator={viewRunsSortIndicator}
              subscriptionsByUser={subscriptionsByUser}
              subscriptionsTotal={subscriptionsTotal}
              expandedSubscriptionUserIds={expandedSubscriptionUserIds}
              setExpandedSubscriptionUserIds={setExpandedSubscriptionUserIds}
            />
            </div>
          )}

          {activeTab === 'analytics' && (
            <AnalyticsTab
              days={analyticsDays}
              onDaysChange={setAnalyticsDays}
            />
          )}

          {activeTab === 'accuracy' && (
            <section className="space-y-6">
              <div className="flex flex-col gap-4 rounded-2xl border border-slate-800 bg-slate-900/60 p-5 md:flex-row md:items-center md:justify-between">
                <div>
                  <h2 className="text-lg font-semibold text-white">Prediction accuracy</h2>
                  <p className="mt-1 text-sm text-slate-400">
                    Compares the final recommendation of the latest completed run per ticker with its analysis-time price and the current quote. Returns use varying time horizons.
                    HOLD rows and calls whose price has not moved yet are shown but excluded from the accuracy percentage.
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  {[7, 30, 90].map((days) => (
                    <button
                      key={days}
                      type="button"
                      onClick={() => setAccuracyDays(days)}
                      className={`rounded-lg border px-3 py-1.5 text-sm transition ${
                        accuracyDays === days
                          ? 'border-blue-500 bg-blue-500/10 text-blue-300'
                          : 'border-slate-700 text-slate-300 hover:border-slate-600 hover:text-white'
                      }`}
                    >
                      {days}d
                    </button>
                  ))}
                </div>
              </div>

              {accuracyError && (
                <div className="rounded-xl border border-red-500/40 bg-red-500/10 px-4 py-3 text-sm text-red-200">
                  {accuracyError}
                </div>
              )}

              <div className="grid gap-4 md:grid-cols-3 xl:grid-cols-6">
                <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-4">
                  <p className="text-xs uppercase tracking-wide text-slate-500">Accuracy</p>
                  <p className="mt-2 text-2xl font-semibold text-white">
                    {accuracyData?.summary.accuracy_percent != null ? `${accuracyData.summary.accuracy_percent.toFixed(2)}%` : '—'}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    BUY and SELL only
                  </p>
                </div>
                <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-4">
                  <p className="text-xs uppercase tracking-wide text-slate-500">Scored rows</p>
                  <p className="mt-2 text-2xl font-semibold text-white">
                    {accuracyData?.summary.scored_rows?.toLocaleString() ?? '0'}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    Correct + incorrect
                  </p>
                </div>
                <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-4">
                  <p className="text-xs uppercase tracking-wide text-slate-500">Correct</p>
                  <p className="mt-2 text-2xl font-semibold text-emerald-300">
                    {accuracyData?.summary.correct_count?.toLocaleString() ?? '0'}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    BUY up or SELL down
                  </p>
                </div>
                <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-4">
                  <p className="text-xs uppercase tracking-wide text-slate-500">Neutral HOLD</p>
                  <p className="mt-2 text-2xl font-semibold text-amber-300">
                    {accuracyData?.summary.hold_count?.toLocaleString() ?? '0'}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    Visible, excluded from rate
                  </p>
                </div>
                <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-4">
                  <p className="text-xs uppercase tracking-wide text-slate-500">Flat price</p>
                  <p className="mt-2 text-2xl font-semibold text-slate-200">
                    {/* Older backends omit flat_count; the shared API type is widened locally. */}
                    {((accuracyData?.summary as { flat_count?: number } | undefined)?.flat_count ?? 0).toLocaleString()}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    BUY/SELL with no move yet, excluded
                  </p>
                </div>
                <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-4">
                  <p className="text-xs uppercase tracking-wide text-slate-500">Unavailable</p>
                  <p className="mt-2 text-2xl font-semibold text-slate-200">
                    {accuracyData?.summary.unavailable_count?.toLocaleString() ?? '0'}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    Missing price or recommendation
                  </p>
                </div>
              </div>

              <div className="overflow-hidden rounded-2xl border border-slate-800 bg-slate-900/60">
                <div className="border-b border-slate-800 px-5 py-4">
                  <h3 className="text-sm font-semibold text-white">Analysis outcomes</h3>
                  <p className="mt-1 text-xs text-slate-400">
                    Latest quote is fetched in batch and may be temporarily unavailable for some tickers.
                  </p>
                </div>
                {accuracyLoading ? (
                  <div className="flex min-h-48 items-center justify-center">
                    <div className="text-center">
                      <svg className="mx-auto mb-3 h-7 w-7 animate-spin text-blue-400" fill="none" viewBox="0 0 24 24">
                        <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                        <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                      </svg>
                      <p className="text-sm text-slate-400">Loading accuracy data…</p>
                    </div>
                  </div>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="min-w-full divide-y divide-slate-800 text-sm">
                      <thead className="bg-slate-950/40">
                        <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                          <th className="px-4 py-3 font-medium">Ticker</th>
                          <th className="px-4 py-3 font-medium">Run</th>
                          <th className="px-4 py-3 font-medium">Date</th>
                          <th className="px-4 py-3 font-medium">Recommendation</th>
                          <th className="px-4 py-3 font-medium">Analysis price</th>
                          <th className="px-4 py-3 font-medium">Current price</th>
                          <th className="px-4 py-3 font-medium">Return</th>
                          <th className="px-4 py-3 font-medium">Outcome</th>
                          <th className="px-4 py-3 font-medium">Quote</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-800">
                        {(accuracyData?.rows ?? []).map((row) => {
                          const outcomeClasses =
                            row.outcome === 'correct'
                              ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-200'
                              : row.outcome === 'incorrect'
                                ? 'border-red-500/30 bg-red-500/10 text-red-200'
                                : row.outcome === 'neutral'
                                  ? 'border-amber-500/30 bg-amber-500/10 text-amber-200'
                                  : 'border-slate-700 bg-slate-800/60 text-slate-300';
                          const recommendationClasses =
                            row.recommendation === 'BUY'
                              ? 'text-emerald-300'
                              : row.recommendation === 'SELL'
                                ? 'text-red-300'
                                : row.recommendation === 'HOLD'
                                  ? 'text-amber-300'
                                  : 'text-slate-400';

                          return (
                            <tr key={`${row.analysis_run_id}-${row.ticker}`} className="text-slate-200">
                              <td className="px-4 py-3 font-medium text-white">{row.ticker}</td>
                              <td className="px-4 py-3 text-slate-300">{row.analysis_run_id}</td>
                              <td className="px-4 py-3 text-slate-300">{formatDate(row.created_at, true)}</td>
                              <td className={`px-4 py-3 font-medium ${recommendationClasses}`}>
                                {row.recommendation ?? '—'}
                              </td>
                              <td className="px-4 py-3 text-slate-300">
                                {row.analysis_price != null ? row.analysis_price.toFixed(2) : '—'}
                              </td>
                              <td className="px-4 py-3 text-slate-300">
                                {row.current_price != null ? row.current_price.toFixed(2) : '—'}
                              </td>
                              <td className="px-4 py-3 text-slate-300">
                                {row.return_percent != null
                                  ? `${row.return_percent > 0 ? '+' : ''}${row.return_percent.toFixed(2)}%`
                                  : '—'}
                              </td>
                              <td className="px-4 py-3">
                                <span className={`inline-flex rounded-full border px-2.5 py-1 text-xs font-medium ${outcomeClasses}`}>
                                  {row.outcome}
                                </span>
                              </td>
                              <td className="px-4 py-3 text-slate-300">{row.quote_status}</td>
                            </tr>
                          );
                        })}
                        {(accuracyData?.rows ?? []).length === 0 && (
                          <tr>
                            <td colSpan={9} className="px-4 py-8 text-center text-sm text-slate-400">
                              No completed analyses found for this window.
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </section>
          )}
        </div>
      </div>

      {selectedReport && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
          onClick={closeReportDetail}
          role="dialog"
          aria-modal="true"
          aria-labelledby="admin-report-raw-data-title"
        >
          <div
            className="flex max-h-[85vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-gray-700 bg-gray-900 shadow-2xl"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="flex items-start justify-between gap-4 border-b border-gray-800 px-5 py-4">
              <div>
                <h2 id="admin-report-raw-data-title" className="text-lg font-semibold text-white">
                  Report raw data
                </h2>
                <p className="mt-1 text-sm text-gray-400">
                  {selectedReport.ticker} • {selectedReport.report_type} • run {selectedReport.analysis_run_id}
                </p>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void downloadAnalysis(selectedReport.analysis_run_id)}
                  disabled={downloadingAnalysisIds.has(selectedReport.analysis_run_id)}
                  className="rounded-lg border border-blue-700/60 px-3 py-1.5 text-sm text-blue-300 transition hover:border-blue-600 hover:text-blue-200 disabled:cursor-not-allowed disabled:border-gray-700 disabled:text-gray-500"
                >
                  {downloadingAnalysisIds.has(selectedReport.analysis_run_id)
                    ? 'Downloading…'
                    : 'Download zip'}
                </button>
                <button
                  type="button"
                  onClick={closeReportDetail}
                  className="rounded-lg border border-gray-700 px-3 py-1.5 text-sm text-gray-300 transition hover:border-gray-600 hover:text-white"
                >
                  Close
                </button>
              </div>
            </div>

            <div className="space-y-4 overflow-y-auto px-5 py-4">
              {loadingReportDetail ? (
                <div className="flex min-h-40 items-center justify-center">
                  <div className="text-center">
                    <svg className="mx-auto mb-3 h-7 w-7 animate-spin text-blue-400" fill="none" viewBox="0 0 24 24">
                      <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                      <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                    </svg>
                    <p className="text-sm text-gray-400">Loading report payload…</p>
                  </div>
                </div>
              ) : reportDetailError ? (
                <div className="rounded-xl border border-red-500/40 bg-red-500/10 px-4 py-3 text-sm text-red-200">
                  {reportDetailError}
                </div>
              ) : selectedReportDetail ? (
                <>
                  <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
                    <div className="rounded-xl border border-gray-800 bg-gray-950/60 px-4 py-3">
                      <p className="text-xs uppercase tracking-wide text-gray-500">Created</p>
                      <p className="mt-1 text-sm text-gray-200">{formatDate(selectedReportDetail.created_at, true)}</p>
                    </div>
                    <div className="rounded-xl border border-gray-800 bg-gray-950/60 px-4 py-3">
                      <p className="text-xs uppercase tracking-wide text-gray-500">Input tokens</p>
                      <p className="mt-1 text-sm text-gray-200">
                        {selectedReportDetail.input_tokens != null
                          ? selectedReportDetail.input_tokens.toLocaleString()
                          : '—'}
                      </p>
                    </div>
                    <div className="rounded-xl border border-gray-800 bg-gray-950/60 px-4 py-3">
                      <p className="text-xs uppercase tracking-wide text-gray-500">Output tokens</p>
                      <p className="mt-1 text-sm text-gray-200">
                        {selectedReportDetail.output_tokens != null
                          ? selectedReportDetail.output_tokens.toLocaleString()
                          : '—'}
                      </p>
                    </div>
                    <div className="rounded-xl border border-gray-800 bg-gray-950/60 px-4 py-3">
                      <p className="text-xs uppercase tracking-wide text-gray-500">Cost</p>
                      <p className="mt-1 text-sm text-gray-200">
                        {selectedReportDetail.cost_usd != null
                          ? `$${selectedReportDetail.cost_usd.toFixed(4)}`
                          : '—'}
                      </p>
                    </div>
                  </div>

                  <section>
                    <h3 className="mb-2 text-sm font-semibold text-white">Raw payload</h3>
                    <JsonViewer data={selectedReportPayload} />
                  </section>

                  {selectedReportDetail.content && (
                    <section>
                      <h3 className="mb-2 text-sm font-semibold text-white">Content</h3>
                      <pre className="max-h-72 overflow-auto rounded-xl border border-gray-800 bg-gray-950/80 p-4 text-xs text-gray-200 whitespace-pre-wrap break-words">
                        {selectedReportDetail.content}
                      </pre>
                    </section>
                  )}
                </>
              ) : null}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

// Made with Bob

export default function AdminDashboardPage() {
  const { user } = useAuth();
  if (!user) return <div className="p-8 text-gray-300">Please log in to access the admin dashboard. <Link to="/">Go to home</Link></div>;
  if (!user.is_admin) return <Navigate to="/" replace />;
  return <AdminDashboardContent key={user.userId} />;
}
