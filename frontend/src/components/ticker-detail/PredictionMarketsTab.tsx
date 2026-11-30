import PredictionMarketWidget from '../PredictionMarketWidget';

export default function PredictionMarketsTab({ ticker }: { ticker: string }) {

  return (
      <div className="min-h-[400px]">
        <PredictionMarketWidget ticker={ticker} />
      </div>
  );
}
