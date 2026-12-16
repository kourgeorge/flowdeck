// Same symbol rule as backend/api_docs.py TICKER_PATTERN. /api/chat refuses a turn whose
// context.tickers fails it (T-403), so a ticker taken from a URL must pass it here first,
// or the first question would fail instead of falling back to a general chat.
const TICKER_RE = /^[A-Z0-9.^=-]{1,32}$/;

/** Trimmed, upper-cased ticker when it is a valid symbol; otherwise null. */
export function cleanTicker(raw: string | null | undefined): string | null {
  if (typeof raw !== 'string') return null;
  const ticker = raw.trim().toUpperCase();
  return TICKER_RE.test(ticker) ? ticker : null;
}

export function getSuggestedQuestions(ticker?: string | null, tickers?: string[]): string[] {
  if (ticker) {
    return [
      `What is FlowDeck's recommendation for ${ticker}?`,
      `Summarize the AI analysis reports for ${ticker}`,
      `What are the key risks and opportunities for ${ticker}?`,
      `What do the technical indicators say about ${ticker}?`,
      `Show me the latest news and insider activity for ${ticker}`,
      `Calculate ${ticker}'s total return and max drawdown over the past year`,
    ];
  }
  if (tickers && tickers.length > 0) {
    const sample = tickers.slice(0, 3);
    return [
      `Give me an overview of all my focus tickers: ${tickers.join(', ')}`,
      `Which of my focus tickers has the best AI recommendation right now?`,
      `Compare the fundamentals of ${sample.join(' and ')}`,
      `What are the key risks across my focus tickers?`,
      `Show me the latest news for my focus tickers`,
      `Calculate the correlation between ${sample[0]} and ${sample[1] ?? 'SPY'} daily returns over the past year`,
    ];
  }
  return [
    "What's the current price and today's performance for AAPL?",
    'Compare MSFT and GOOGL fundamentals',
    'What are the key risks in the current market?',
    'Show me recent insider activity for NVDA',
    "What is FlowDeck's recommendation for TSLA?",
    'Summarize the latest news for AMZN',
    'Calculate the Pearson correlation between META and IBM daily returns over the past year',
  ];
}
