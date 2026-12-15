"""
Polymarket Service

Main service layer that orchestrates Polymarket data fetching, market relevance scoring,
and sentiment aggregation. This is the primary interface for other parts of the application.
"""

import logging
from typing import Dict, List, Optional, Tuple
from datetime import datetime

from backend.data_layer.vendors import polymarket_vendor
from backend.services import polymarket_relevance_scorer
from backend.services import polymarket_keyword_generator

logger = logging.getLogger(__name__)

PARTIAL_SEARCH_NOTE = "Polymarket became unavailable mid-search; results may be incomplete"
# Fixed text for unexpected errors. The raw exception can carry vendor URLs,
# LLM provider messages or keys (a scout saw "api_key=sk-..." reach the ticker
# page through the 200 answer), so it goes to the log only (T-419, T-466, T-467).
# The router imports it from here so both answers say the same thing.
POLYMARKET_TICKER_ERROR_DETAIL = "Error fetching Polymarket data"


class PolymarketService:
    """
    Service for fetching and analyzing Polymarket prediction market data.
    """
    
    def __init__(self):
        self.vendor = polymarket_vendor
        self.scorer = polymarket_relevance_scorer
        self.keyword_generator = polymarket_keyword_generator
    
    def get_ticker_sentiment(
        self,
        ticker: str,
        company_info: Optional[Dict] = None,
        max_markets: int = 50,
        top_n: int = 10
    ) -> Dict:
        """
        Get aggregated Polymarket sentiment for a ticker.
        
        This is the main entry point for getting prediction market sentiment.
        
        Args:
            ticker: Stock ticker symbol
            company_info: Optional dict with keys: name, sector, industry
            max_markets: Maximum markets to fetch per narrative
            top_n: Number of top markets to return
            
        Returns:
            Dictionary with:
            - overall_sentiment, confidence: None (direction is not inferred)
            - trend: "unknown"
            - narratives: Empty; event odds do not establish stock direction
            - top_markets: List of most relevant markets
            - last_updated: ISO timestamp
            - error: Optional error message if data unavailable
        """
        narratives: List[str] = []
        try:
            logger.info(f"Fetching Polymarket sentiment for {ticker}")

            # Step 1: Generate search keywords (LLM-backed, deterministic fallback)
            narratives = self.keyword_generator.generate_search_keywords(
                ticker, company_info, limit=15
            )
            logger.info(f"Generated {len(narratives)} search keywords for {ticker}")
            
            # Step 2: Fetch markets for each narrative
            all_markets, outage = self._fetch_markets_for_narratives(
                narratives[:10],  # Limit to top 10 narratives to avoid too many API calls
                max_per_narrative=max_markets // 10
            )
            logger.info(f"Fetched {len(all_markets)} total markets")
            
            if not all_markets:
                return self._create_neutral_response(
                    ticker,
                    error="No relevant markets found",
                    search_keywords=narratives
                )
            
            # Step 3: Score and rank markets by relevance
            # Use moderate threshold - negative scores filter out other companies
            scored_markets = self.scorer.rank_markets_by_relevance(
                all_markets,
                ticker,
                narratives,
                company_info,
                min_score=0.05  # Low threshold since negative scoring handles filtering
            )
            logger.info(f"Scored {len(scored_markets)} relevant markets")
            
            if not scored_markets:
                if outage is not None:
                    # The keywords that never ran could have found relevant
                    # markets, so "none met the threshold" would be a guess (T-235).
                    raise outage
                return self._create_neutral_response(
                    ticker,
                    error="No markets met relevance threshold",
                    search_keywords=narratives
                )
            
            # Step 4: Select top diverse markets
            top_markets = self.scorer.filter_top_markets(
                scored_markets,
                top_n=top_n,
                diversity_factor=0.3
            )
            
            # Step 5: Aggregate sentiment
            sentiment_data = self._aggregate_sentiment(top_markets, narratives)
            
            # Step 6: Format response
            response = {
                "ticker": ticker.upper(),
                "overall_sentiment": sentiment_data["overall_sentiment"],
                "confidence": sentiment_data["confidence"],
                "trend": sentiment_data["trend"],
                "narratives": sentiment_data["narratives"],
                "top_markets": [
                    self._format_market_for_response(m)
                    for m in top_markets
                ],
                "last_updated": datetime.utcnow().isoformat() + "Z",
                "market_count": len(scored_markets),
                "search_keywords": narratives
            }
            if outage is not None:
                logger.warning(f"Polymarket sentiment for {ticker} is partial: {outage}")
                response["partial"] = True
                response["note"] = PARTIAL_SEARCH_NOTE
            
            logger.info(
                f"Polymarket sentiment for {ticker}: "
                f"direction={sentiment_data['trend']}"
            )
            
            return response
            
        except polymarket_vendor.PolymarketUnavailableError as e:
            logger.error(f"Polymarket API unavailable: {e}")
            return self._create_neutral_response(
                ticker,
                error="Polymarket data temporarily unavailable",
                search_keywords=narratives
            )
        except Exception:
            logger.exception(f"Error fetching Polymarket sentiment for {ticker}")
            return self._create_neutral_response(
                ticker,
                error=POLYMARKET_TICKER_ERROR_DETAIL,
                search_keywords=narratives
            )
    
    def _fetch_markets_for_narratives(
        self,
        narratives: List[str],
        max_per_narrative: int = 5
    ) -> Tuple[List[Dict], Optional[Exception]]:
        """
        Fetch markets for multiple narratives.
        
        Args:
            narratives: List of search queries
            max_per_narrative: Max markets per narrative
            
        Returns:
            (deduplicated markets, outage) where outage is the
            PolymarketUnavailableError that cut the search short, else None
        """
        try:
            return self.vendor.search_markets_by_keywords(
                keywords=narratives,
                active=True,
                limit_per_keyword=max_per_narrative,
            )
        except polymarket_vendor.PolymarketUnavailableError:
            # An outage must reach the callers: swallowing it here meant the
            # "temporarily unavailable" branch never ran and every caller
            # reported "no relevant markets" instead (T-225).
            raise
        except Exception as e:
            logger.error(f"Error fetching markets: {e}")
            return [], None
    
    def _aggregate_sentiment(
        self,
        markets: List[Dict],
        narratives: List[str],
        include_narrative_breakdown: bool = True
    ) -> Dict:
        """
        Aggregate sentiment from multiple markets.
        
        Args:
            markets: List of scored markets
            narratives: List of narrative queries
            
        Returns:
            Dict with overall_sentiment, confidence, trend, and narratives
        """
        # Event probability has no stock-return direction without an explicit
        # outcome/exposure model. Preserve each market; do not invent an aggregate.
        return {"overall_sentiment": None, "confidence": None, "trend": "unknown", "narratives": {}}
    
    def _format_market_for_response(self, market: Dict) -> Dict:
        """
        Format market data for API response.
        
        Args:
            market: Raw market data
            
        Returns:
            Formatted market dict
        """
        # Convert volume and liquidity to integers
        try:
            volume = int(float(market.get('volume', 0)))
        except (ValueError, TypeError):
            volume = 0
        
        try:
            liquidity = int(float(market.get('liquidity', 0)))
        except (ValueError, TypeError):
            liquidity = 0
        
        # Extract probability - try multiple fields
        probability = self.vendor.extract_probability(market)
        
        # Build proper URL using event slug if available
        event_slug = market.get('event_slug', '')
        if event_slug:
            url = f"https://polymarket.com/event/{event_slug}"
        else:
            url = market.get('url', f"https://polymarket.com/event/{market.get('id')}")
        
        return {
            "id": market.get('id'),
            "question": market.get('question', ''),
            "description": market.get('description', ''),
            "probability": probability,
            "change_24h": self.vendor.calculate_24h_change(market),
            "volume": volume,
            "liquidity": liquidity,
            "end_date": market.get('end_date', ''),
            "category": market.get('category', ''),
            "relevance_score": market.get('relevance_score', 0),
            "narrative": self.scorer.get_market_narrative_category(
                market,
                [str(market.get('matched_keyword'))] if market.get('matched_keyword') else []
            ),
            "matched_keyword": market.get('matched_keyword', ''),
            "url": url,
            "event_title": market.get('event_title', ''),
            "event_slug": market.get('event_slug', ''),
            "event_description": market.get('event_description', '')
        }
    
    def _create_neutral_response(
        self,
        ticker: str,
        error: Optional[str] = None,
        search_keywords: Optional[List[str]] = None
    ) -> Dict:
        """
        Create neutral response when data is unavailable.

        Args:
            ticker: Stock ticker
            error: Optional error message
            search_keywords: Keywords that were searched (surfaced in the UI so
                users can see what was looked for even when no markets matched)

        Returns:
            Neutral sentiment response
        """
        response = {
            "ticker": ticker.upper(),
            "overall_sentiment": None,
            "confidence": None,
            "trend": "unknown",
            "narratives": {},
            "top_markets": [],
            "last_updated": datetime.utcnow().isoformat() + "Z",
            "market_count": 0,
            "search_keywords": search_keywords or []
        }
        
        if error:
            response["error"] = error
        
        return response
    
    def get_relevant_markets(
        self,
        ticker: str,
        company_info: Optional[Dict] = None,
        limit: int = 20
    ) -> List[Dict]:
        """
        Get list of relevant markets for a ticker without aggregation.
        
        Args:
            ticker: Stock ticker
            company_info: Optional company info
            limit: Max markets to return
            
        Returns:
            List of formatted markets
        """
        try:
            # Generate search keywords (LLM-backed, deterministic fallback)
            narratives = self.keyword_generator.generate_search_keywords(
                ticker, company_info, limit=15
            )

            # Fetch markets
            markets, outage = self._fetch_markets_for_narratives(narratives[:10])
            
            # Score and rank
            scored_markets = self.scorer.rank_markets_by_relevance(
                markets,
                ticker,
                narratives,
                company_info
            )

            if outage is not None:
                if not scored_markets:
                    # Same as a full outage: an empty 200 read as "no relevant
                    # markets" though most keywords were never searched (T-235).
                    raise outage
                # The list shape is public, so the partial result is only logged.
                logger.warning(
                    f"Relevant markets for {ticker} are partial "
                    f"({len(scored_markets)} found before outage: {outage})"
                )
            
            # Return top N
            return [
                self._format_market_for_response(m)
                for m in scored_markets[:limit]
            ]

        except polymarket_vendor.PolymarketUnavailableError:
            raise  # the router answers 503, not an empty list (T-225)
        except Exception as e:
            logger.error(f"Error getting relevant markets for {ticker}: {e}")
            return []
    
    def get_trending_markets(
        self,
        category: str = "finance",
        limit: int = 20
    ) -> List[Dict]:
        """
        Get trending markets by volume.
        
        Args:
            category: Market category
            limit: Number of markets
            
        Returns:
            List of trending markets
        """
        try:
            markets = self.vendor.get_trending_markets(
                category=category,
                limit=limit
            )
            
            return [
                self.vendor.format_market_for_display(m)
                for m in markets
            ]

        except polymarket_vendor.PolymarketUnavailableError:
            raise  # the router answers 503, not an empty list (T-225)
        except Exception as e:
            logger.error(f"Error getting trending markets: {e}")
            return []
    
    def health_check(self) -> bool:
        """
        Check if Polymarket service is operational.
        
        Returns:
            True if healthy, False otherwise
        """
        return self.vendor.health_check()


# Singleton instance
_service_instance: Optional[PolymarketService] = None


def get_polymarket_service() -> PolymarketService:
    """
    Get singleton instance of PolymarketService.
    
    Returns:
        PolymarketService instance
    """
    global _service_instance
    if _service_instance is None:
        _service_instance = PolymarketService()
    return _service_instance

# Made with Bob
