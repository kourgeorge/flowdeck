import InsiderTransactionsWidget from '../InsiderTransactionsWidget';

interface InsiderTabProps {
  ticker: string;
  transactions: any[];
  isLoading: boolean;
  error: string | null;
  onRetry: () => void;
}

export default function InsiderTab({ ticker, transactions, isLoading, error, onRetry }: InsiderTabProps) {

  return (
      <div>
        {isLoading ? (
          <div className="bg-gray-800 rounded-lg border border-gray-700 p-4 animate-pulse"><div className="h-5 bg-gray-700 rounded w-64 mb-3" /><div className="space-y-3">{[1,2,3].map((i) => <div key={i} className="h-10 bg-gray-700 rounded" />)}</div></div>
        ) : (
          <InsiderTransactionsWidget transactions={transactions} ticker={ticker} onRetry={onRetry} isLoading={isLoading} errorMessage={error} />
        )}
      </div>
  );
}
