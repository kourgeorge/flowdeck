import NewsWidget from '../NewsWidget';

interface NewsTabProps {
  ticker: string;
  articles: any[];
  isLoading: boolean;
  error: string | null;
  onRetry: () => void;
}

export default function NewsTab({ ticker, articles, isLoading, error, onRetry }: NewsTabProps) {

  return (
      <div className="min-h-[400px]">
        <NewsWidget articles={articles} ticker={ticker} onRetry={onRetry} isLoading={isLoading} errorMessage={error} />
      </div>
  );
}
