import { useNavigate } from 'react-router-dom';
import type { SimilarTicker, SimilarTickersResponse, TickerPageData } from '../../services/types';
import { formatNumber, formatSignedPercent, formatRatio, formatPercent } from './format';

interface SimilarStocksTabProps {
  ticker: string;
  companyName: string | undefined;
  extendedInfo: any;
  quote: TickerPageData['quote'] | null | undefined;
  canAccessGuestPreviewContent: boolean;
  onRequireSignIn: () => void;
  similarTickers: SimilarTickersResponse | null;
  visibleSimilarStocks: SimilarTicker[];
  isLoadingSimilarTickers: boolean;
  shouldShowSimilarPaginationControls: boolean;
  knownTotalSimilarStockCount: number | null;
  similarStartIndex: number;
  similarEndIndex: number;
  totalSimilarStockPages: number | null;
  currentSimilarStocksPage: number;
  canGoToPreviousSimilarStocksPage: boolean;
  canGoToNextSimilarStocksPage: boolean;
  onPreviousPage: () => void;
  onNextPage: () => void;
}

export default function SimilarStocksTab({
  ticker, companyName, extendedInfo, quote, canAccessGuestPreviewContent, onRequireSignIn,
  similarTickers, visibleSimilarStocks, isLoadingSimilarTickers, shouldShowSimilarPaginationControls,
  knownTotalSimilarStockCount, similarStartIndex, similarEndIndex, totalSimilarStockPages,
  currentSimilarStocksPage, canGoToPreviousSimilarStocksPage, canGoToNextSimilarStocksPage,
  onPreviousPage, onNextPage,
}: SimilarStocksTabProps) {
  const navigate = useNavigate();

  return (
      !canAccessGuestPreviewContent ? (
        <div className="flex flex-col items-center justify-center py-16 rounded-lg border border-gray-700 bg-gray-800/60">
          <svg className="w-10 h-10 text-gray-400 mb-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z" />
          </svg>
          <h3 className="text-lg font-semibold text-white mb-2">Sign in to view Similar Stocks</h3>
          <p className="text-gray-400 text-sm mb-5 text-center max-w-xs">Create a free account to access similar stocks and peer comparisons.</p>
          <button
            onClick={() => onRequireSignIn()}
            className="px-6 py-2.5 bg-blue-600 hover:bg-blue-700 text-white font-semibold rounded-lg transition-colors"
          >
            Sign In / Register
          </button>
        </div>
      ) : (
      <div className="space-y-4">
        {isLoadingSimilarTickers && visibleSimilarStocks.length === 0 ? (
          <div className="bg-gray-800 rounded-lg border border-gray-700 p-4">
            <div className="flex items-start gap-3">
              <svg className="w-5 h-5 text-blue-400 animate-spin mt-0.5" fill="none" viewBox="0 0 24 24">
                <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
              </svg>
              <div>
                <p className="text-sm font-semibold text-white">Loading Similar Stocks</p>
                <p className="text-xs text-gray-400 mt-1">Fetching peer companies and market metrics...</p>
              </div>
            </div>
            <div className="mt-4 h-1.5 w-full rounded bg-gray-700 overflow-hidden">
              <div className="h-full w-1/3 bg-blue-500 animate-pulse rounded" />
            </div>
          </div>
        ) : similarTickers && visibleSimilarStocks.length > 0 ? (
          <div className="bg-gray-800 rounded-lg border border-gray-700 p-4">
            <div className="flex items-center justify-between mb-3">
              <h3 className="text-sm font-semibold text-white">
                Similar Stocks {similarTickers.sector && `in ${similarTickers.sector}`}
              </h3>
              <span className="text-xs text-gray-400">
                {similarTickers.match_type === 'sector_and_industry' ? 'Same sector & industry' :
                 similarTickers.match_type === 'sector_only' ? 'Same sector' :
                 similarTickers.match_type === 'industry_only' ? 'Same industry' : 'Related'}
              </span>
            </div>
            <div className="relative">
              <div className="overflow-x-auto rounded-lg border border-gray-700">
                <table className="min-w-[1350px] w-full text-xs">
                  <thead className="bg-gray-900/70">
                    <tr className="text-left text-gray-300">
                      <th className="px-3 py-2">Ticker</th>
                      <th className="px-3 py-2">Name</th>
                      <th className="px-3 py-2">Price</th>
                      <th className="px-3 py-2">Change %</th>
                      <th className="px-3 py-2">Market Cap</th>
                      <th className="px-3 py-2">Revenue</th>
                      <th className="px-3 py-2">EBITDA</th>
                      <th className="px-3 py-2">P/E (TTM)</th>
                      <th className="px-3 py-2">EPS (TTM)</th>
                      <th className="px-3 py-2">Profit Margin</th>
                      <th className="px-3 py-2">Beta</th>
                      <th className="px-3 py-2">Dividend Yield</th>
                      <th className="px-3 py-2">52W Range</th>
                    </tr>
                  </thead>
                  <tbody>
                     {/* Pinned current stock row — always visible regardless of page */}
                     <tr className="bg-blue-900/25 border-t border-blue-700/50">
                       <td className="px-3 py-2 font-semibold text-blue-300">
                         <span className="inline-flex items-center gap-1.5">
                           {ticker}
                           <span className="text-[10px] font-medium bg-blue-600/70 text-blue-100 px-1.5 py-0.5 rounded">You</span>
                         </span>
                       </td>
                       <td className="px-3 py-2 text-white max-w-[220px] truncate" title={companyName ?? ticker}>{companyName ?? ticker}</td>
                       <td className="px-3 py-2 text-white">{formatNumber(quote?.current_price, 2)}</td>
                       <td className={`px-3 py-2 ${quote?.daily_change_percent == null ? 'text-gray-400' : quote.daily_change_percent >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                         {formatSignedPercent(quote?.daily_change_percent)}
                       </td>
                       <td className="px-3 py-2 text-gray-200">{formatNumber(extendedInfo?.market_cap, 2)}</td>
                       <td className="px-3 py-2 text-gray-200">{formatNumber(extendedInfo?.revenue, 2)}</td>
                       <td className="px-3 py-2 text-gray-200">{formatNumber(extendedInfo?.ebitda, 2)}</td>
                       <td className="px-3 py-2 text-gray-200">{formatRatio(extendedInfo?.pe_ratio)}</td>
                       <td className="px-3 py-2 text-gray-200">{formatRatio(extendedInfo?.trailing_eps)}</td>
                       <td className="px-3 py-2 text-gray-200">{formatPercent(extendedInfo?.profit_margin)}</td>
                       <td className="px-3 py-2 text-gray-200">{formatRatio(extendedInfo?.beta)}</td>
                       <td className="px-3 py-2 text-gray-200">{formatPercent(extendedInfo?.dividend_yield)}</td>
                       <td className="px-3 py-2 text-gray-200">
                         {quote?.fifty_two_week_low != null || quote?.fifty_two_week_high != null
                           ? `${formatNumber(quote?.fifty_two_week_low, 2)} - ${formatNumber(quote?.fifty_two_week_high, 2)}`
                           : 'N/A'}
                       </td>
                     </tr>
                     {visibleSimilarStocks.map((similar) => (
                       <tr
                         key={similar.ticker}
                         onClick={() => navigate(`/tickers/${similar.ticker}`)}
                         className="border-t border-gray-700/80 hover:bg-gray-700/30 cursor-pointer"
                       >
                         <td className="px-3 py-2 text-blue-300 font-semibold">{similar.ticker}</td>
                         <td className="px-3 py-2 text-white max-w-[220px] truncate" title={similar.name}>{similar.name}</td>
                         <td className="px-3 py-2 text-white">{formatNumber(similar.current_price, 2)}</td>
                         <td className={`px-3 py-2 ${similar.change_percent == null ? 'text-gray-400' : similar.change_percent >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                           {formatSignedPercent(similar.change_percent)}
                         </td>
                         <td className="px-3 py-2 text-gray-200">{formatNumber(similar.market_cap, 2)}</td>
                         <td className="px-3 py-2 text-gray-200">{formatNumber(similar.revenue, 2)}</td>
                         <td className="px-3 py-2 text-gray-200">{formatNumber(similar.ebitda, 2)}</td>
                         <td className="px-3 py-2 text-gray-200">{formatRatio(similar.trailing_pe)}</td>
                         <td className="px-3 py-2 text-gray-200">{formatRatio(similar.trailing_eps)}</td>
                         <td className="px-3 py-2 text-gray-200">{formatPercent(similar.profit_margin)}</td>
                         <td className="px-3 py-2 text-gray-200">{formatRatio(similar.beta)}</td>
                         <td className="px-3 py-2 text-gray-200">{formatPercent(similar.dividend_yield)}</td>
                         <td className="px-3 py-2 text-gray-200">
                           {similar.fifty_two_week_low != null || similar.fifty_two_week_high != null
                             ? `${formatNumber(similar.fifty_two_week_low, 2)} - ${formatNumber(similar.fifty_two_week_high, 2)}`
                             : 'N/A'}
                         </td>
                       </tr>
                     ))}
                  </tbody>
                </table>
              </div>
              {isLoadingSimilarTickers && visibleSimilarStocks.length > 0 && (
                <div className="absolute inset-0 rounded-lg bg-gray-900/70 backdrop-blur-[1px] flex items-center justify-center">
                  <div className="flex items-center gap-2 px-3 py-2 rounded border border-gray-600 bg-gray-800/90">
                    <svg className="w-4 h-4 text-blue-400 animate-spin" fill="none" viewBox="0 0 24 24">
                      <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                      <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z" />
                    </svg>
                    <span className="text-xs text-gray-200 font-medium">Loading next page...</span>
                  </div>
                </div>
              )}
            </div>
            {shouldShowSimilarPaginationControls && (
              <div className="pt-3 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
                <p className="text-gray-500 text-xs text-center sm:text-left">
                  {knownTotalSimilarStockCount != null
                    ? `Showing ${similarStartIndex + 1}-${Math.min(similarEndIndex, knownTotalSimilarStockCount)} of ${knownTotalSimilarStockCount} similar stocks`
                    : `Showing ${similarStartIndex + 1}-${similarStartIndex + visibleSimilarStocks.length} similar stocks`
                  }
                </p>
                <div className="flex items-center justify-center sm:justify-end gap-2">
                  <button
                    type="button"
                    onClick={onPreviousPage}
                    disabled={!canGoToPreviousSimilarStocksPage || isLoadingSimilarTickers}
                    className="px-3 py-1 text-xs rounded border border-gray-600 text-gray-300 disabled:opacity-40 disabled:cursor-default hover:bg-gray-700 transition-colors"
                  >
                    Previous
                  </button>
                  <span className="text-xs text-gray-400">
                    {totalSimilarStockPages != null
                      ? `Page ${currentSimilarStocksPage} of ${totalSimilarStockPages}`
                      : `Page ${currentSimilarStocksPage}`
                    }
                  </span>
                  <button
                    type="button"
                    onClick={() => onNextPage()}
                    disabled={!canGoToNextSimilarStocksPage || isLoadingSimilarTickers}
                    className="px-3 py-1 text-xs rounded border border-gray-600 text-gray-300 disabled:opacity-40 disabled:cursor-default hover:bg-gray-700 transition-colors"
                  >
                    {isLoadingSimilarTickers ? 'Loading...' : 'Next'}
                  </button>
                </div>
              </div>
            )}
          </div>
        ) : similarTickers && similarTickers.message ? (
          <div className="bg-gray-800 rounded-lg border border-gray-700 p-4">
            <h3 className="text-sm font-semibold text-white mb-2">Similar Stocks</h3>
            <p className="text-gray-400 text-sm">{similarTickers.message}</p>
          </div>
        ) : (
          <div className="bg-gray-800 rounded-lg border border-gray-700 p-4">
            <h3 className="text-sm font-semibold text-white mb-2">Similar Stocks</h3>
            <p className="text-gray-400 text-sm">No similar stocks found.</p>
          </div>
        )}
      </div>
      )
  );
}
