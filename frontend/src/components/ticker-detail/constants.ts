export const REPORT_PROCESS_ORDER = [
  'market_report','sentiment_report','technical_report',
  'fundamentals_report','sec_report','valuation_report','investment_plan','trader_investment_plan','final_trade_decision',
];
export const SIMILAR_STOCKS_PER_PAGE = 10;

export const MAIN_TAB_IDS = ['overview', 'fundamentals', 'sec-filings', 'insider-transactions', 'news', 'prediction-markets', 'events', 'similar-stocks', 'ai-analysis'] as const;
export type MainTabId = (typeof MAIN_TAB_IDS)[number];
export const DEFAULT_MAIN_TAB: MainTabId = 'ai-analysis';
