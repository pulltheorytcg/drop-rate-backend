from __future__ import annotations

from .cardmarket_parse_adapter import CardmarketParseAdapter
from .cardtrader_client import CardTraderClient
from .cardtrader_market_adapter import CardTraderMarketAdapter
from .collectr_parse_adapter import CollectrParseAdapter
from .ebay_official_adapter import EbayOfficialBrowseAdapter
from .ebay_call_ledger import MARKET_ADAPTER_JOB, ledger_hook
from .ebay_official_client import EbayOfficialClient
from .ebay_uk_parse_adapter import EbayUkParseAdapter
from .fx import EcbHistoricalFxProvider, FxRateProvider
from .market_adapters import register_adapter
from .parse_client import ParseHttpClient
from .settings import Settings
from .tcgplayer_parse_adapter import TcgplayerParseAdapter


def configure_market_adapters(
    settings: Settings,
    *,
    fx_provider: FxRateProvider | None = None,
) -> dict[str, bool]:
    """Register market adapters from explicitly configured provider access.

    Official eBay credentials take precedence over the legacy Parse-backed eBay
    diagnostic adapter. Parse remains available for Cardmarket/TCGPlayer/Collectr
    while those provider integrations are validated independently.
    """

    configured = {
        "EBAY": False,
        "TCGPLAYER": False,
        "CARDMARKET": False,
        "COLLECTR": False,
        "CARDTRADER": False,
    }

    if settings.ebay_client_id and settings.ebay_client_secret:
        register_adapter(
            EbayOfficialBrowseAdapter(
                client=EbayOfficialClient(
                    client_id=settings.ebay_client_id,
                    client_secret=settings.ebay_client_secret,
                    marketplace_id=settings.ebay_marketplace_id,
                    # Every Browse call is charged to the shared daily ledger
                    # first; with no ledger the client makes no request.
                    before_browse_request=ledger_hook(
                        MARKET_ADAPTER_JOB, getattr(settings, "catalogue_maintenance_actor_user_id", None)),
                )
            )
        )
        configured["EBAY"] = True

    if settings.parse_api_key:
        provider = fx_provider or EcbHistoricalFxProvider()
        client = ParseHttpClient(api_key=settings.parse_api_key)

        if not configured["EBAY"]:
            register_adapter(EbayUkParseAdapter(client=client))
            configured["EBAY"] = True

        register_adapter(
            TcgplayerParseAdapter(
                client=client,
                fx_provider=provider,
            )
        )
        configured["TCGPLAYER"] = True

        register_adapter(
            CardmarketParseAdapter(
                client=client,
                fx_provider=provider,
            )
        )
        configured["CARDMARKET"] = True

        register_adapter(
            CollectrParseAdapter(
                client=client,
                fx_provider=provider,
            )
        )
        configured["COLLECTR"] = True

    if settings.cardtrader_api_token:
        provider = fx_provider or EcbHistoricalFxProvider()
        register_adapter(
            CardTraderMarketAdapter(
                client=CardTraderClient(api_token=settings.cardtrader_api_token),
                fx_provider=provider,
            )
        )
        configured["CARDTRADER"] = True

    return configured
