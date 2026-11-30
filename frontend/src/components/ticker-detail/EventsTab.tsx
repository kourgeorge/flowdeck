import EventsPanel from '../EventsPanel';

interface EventsTabProps {
  ticker: string;
  eventsData: any;
  isLoading: boolean;
  error: string | undefined;
}

export default function EventsTab({ ticker, eventsData, isLoading, error }: EventsTabProps) {

  return (
      <EventsPanel
        ticker={ticker}
        eventScore={
          eventsData == null
            ? 0
            : eventsData.available === false
              ? null
              : (eventsData.event_score ?? null)
        }
        events={eventsData?.events ?? []}
        dominantEvents={eventsData?.dominant_events ?? []}
        isLoading={isLoading}
        error={error}
        unavailableReason={eventsData?.error}
        earningsDataUnavailable={
          Boolean(eventsData?.earnings_data_unavailable) || (eventsData?.warnings?.length ?? 0) > 0
        }
      />
  );
}
