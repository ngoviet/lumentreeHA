"""Daily coordinator for fetching today's HTTP stats (every 5 minutes)."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ..const import (
    ATTR_SAVED_KWH,
    ATTR_SAVINGS_VND,
    ATTR_SOURCE_DATE,
    DEFAULT_DAILY_INTERVAL,
    DEFAULT_TARIFF_VND_PER_KWH,
    KEY_DAILY_CHARGE_KWH,
    KEY_DAILY_DISCHARGE_KWH,
    KEY_DAILY_ESSENTIAL_KWH,
    KEY_DAILY_GRID_IN_KWH,
    KEY_DAILY_LOAD_KWH,
    KEY_DAILY_PV_KWH,
    KEY_DAILY_TOTAL_LOAD_KWH,
    get_timezone,
)
from ..core.api_client import LumentreeHttpApiClient
from ..core.exceptions import ApiException, AuthException
from ..services import cache as cache_io
from ..services.aggregator import StatsAggregator

_LOGGER = logging.getLogger(__name__)

# The day totals published as `total_increasing` sensors (entities/sensor.py).
DAY_TOTAL_KEYS: tuple[str, ...] = (
    KEY_DAILY_PV_KWH,
    KEY_DAILY_GRID_IN_KWH,
    KEY_DAILY_LOAD_KWH,
    KEY_DAILY_ESSENTIAL_KWH,
    KEY_DAILY_TOTAL_LOAD_KWH,
    KEY_DAILY_CHARGE_KWH,
    KEY_DAILY_DISCHARGE_KWH,
)


def hold_day_peaks(data: dict[str, Any], peaks: dict[str, float]) -> None:
    """Keep every day total at the highest value already published today.

    The vendor's day totals are not monotonic: a reading one 0.1 kWh step
    below the previous poll, followed by the old value again, is routine
    (issue #11 shows Grid Input Today going 0.2 -> 0.1 -> 0.2 several times a
    day).  The sensors are `total_increasing`, and Home Assistant's statistics
    take any drop of more than 10% as a meter reset and count the next reading
    in full, so each flicker added the whole day total again -- 3.7 kWh in the
    Energy dashboard for a day that read 0.4 kWh at most.

    `data` is changed in place; `peaks` is the caller's per-day memory and is
    updated with every new high.  A key that is absent or not a number is left
    alone, so an unreadable metric still shows as unavailable instead of
    freezing at its peak.  The caller empties `peaks` when the date changes;
    that is when a real drop to zero happens.
    """
    for key in DAY_TOTAL_KEYS:
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        peak = peaks.get(key)
        if peak is not None and value < peak:
            data[key] = peak
        else:
            peaks[key] = float(value)


class DailyStatsCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    __slots__ = ("api", "aggregator", "device_sn", "_last_date", "_day_peaks")

    def __init__(
        self,
        hass: HomeAssistant,
        api: LumentreeHttpApiClient,
        aggregator: StatsAggregator,
        device_sn: str,
        interval_sec: int | None = None,
    ) -> None:
        self.api = api
        self.aggregator = aggregator
        self.device_sn = device_sn
        self._last_date: str | None = None
        # Highest value of each day total seen for `_last_date`; see hold_day_peaks.
        self._day_peaks: dict[str, float] = {}

        super().__init__(
            hass,
            _LOGGER,
            name=f"lumentree_daily_{device_sn}",
            update_interval=dt.timedelta(seconds=(interval_sec or DEFAULT_DAILY_INTERVAL)),
            always_update=False,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch today's data from API with error handling and recovery."""
        try:
            timezone = get_timezone(self.hass)
            today_str = dt_util.now(timezone).strftime("%Y-%m-%d")

            # Check if day has changed - if so, save yesterday's data to cache
            if self._last_date is not None and self._last_date != today_str:
                await self._save_yesterday_to_cache(self._last_date)

            # Fetch today's data with extended timeout (retry logic is in API client)
            async with asyncio.timeout(90):  # Extended timeout for retries
                new_data = await self.api.get_daily_stats(self.device_sn, today_str)

            # Day totals never fall within a day; a new day starts from scratch.
            if self._last_date != today_str:
                self._day_peaks.clear()
            hold_day_peaks(new_data, self._day_peaks)

            # Calculate savings: Energy saved = Total Load - Grid Import
            # This represents energy not purchased from grid (from PV + battery discharge)
            total_load = float(new_data.get("total_load_today") or 0.0)
            grid_in = float(new_data.get("grid_in_today") or 0.0)
            saved_kwh = max(0.0, total_load - grid_in)  # Ensure non-negative
            savings_vnd = saved_kwh * DEFAULT_TARIFF_VND_PER_KWH

            # Add savings to data - round to match API precision.
            # The ATTR_* constants are used so the key written here and the key
            # read in entities/sensor.py cannot drift apart; they are attribute
            # names, so changing their value would break existing installs.
            new_data[ATTR_SAVED_KWH] = round(saved_kwh, 1)
            new_data[ATTR_SAVINGS_VND] = round(savings_vnd, 0)  # Money: no decimals
            # The day these totals belong to.  Readers that add "today" on top
            # of the cache check it, so the first minutes after midnight do not
            # count yesterday's final totals into the new day (or new month).
            new_data[ATTR_SOURCE_DATE] = today_str

            # Update last_date tracking
            self._last_date = today_str

            return new_data

        except AuthException as err:
            # Auth errors - don't retry, requires user intervention
            _LOGGER.error(f"Authentication failed: {err}. Please check configuration.")
            raise UpdateFailed(f"Auth error: {err}") from err

        except ApiException as err:
            # Network/API errors - check if we can use cached data as fallback
            error_msg = str(err).lower()
            is_network_error = any(
                keyword in error_msg
                for keyword in [
                    "connection failed",
                    "server may be down",
                    "network unavailable",
                    "timeout",
                    "unreachable",
                    "refused",
                ]
            )

            if is_network_error:
                _LOGGER.warning(
                    f"Network error fetching daily data: {err}. "
                    "Will retry automatically on next update interval."
                )

            # Raise UpdateFailed - HA's DataUpdateCoordinator will automatically retry
            # on next interval, and will keep using last known good data
            raise UpdateFailed(f"API error: {err}") from err

        except TimeoutError as err:
            _LOGGER.warning(
                "Timeout fetching daily data after all retries. "
                "Will retry automatically on next update interval."
            )
            raise UpdateFailed("Timeout fetching daily data") from err

        except Exception as err:
            _LOGGER.exception("Unexpected daily update error")
            raise UpdateFailed(f"Unexpected error: {err}") from err

    async def _save_yesterday_to_cache(self, yesterday_date: str) -> None:
        """Save yesterday's data to cache by querying API for final data.

        Instead of using data from memory (which may be incomplete if different
        endpoints finalize at different times), we query the API one more time
        for yesterday's date to ensure we get the final, finalized data from server.

        An existing cache entry is overwritten.  This used to return early when
        the date was already cached, but the only way it can be is a write made
        while the day was still running (a backfill before this fix, or a
        manual service call), so the early return kept exactly the partial
        totals this method exists to replace.
        """
        try:
            year = int(yesterday_date[:4])
            device_id = self.aggregator._device_id

            # Query API one more time with yesterday's date to get finalized data
            # This ensures all 6 data types are synchronized from the same API call
            _LOGGER.info(f"Fetching finalized data for {yesterday_date} from API...")
            async with asyncio.timeout(60):
                finalized_data = await self.api.get_daily_stats(self.device_sn, yesterday_date)
            if not finalized_data:
                # Every source failed.  A real empty day still reports zeros,
                # so do not record this one as empty; the nightly backfill
                # will retry it.
                _LOGGER.warning("No finalized data for %s; leaving it to backfill", yesterday_date)
                return

            # Extract values from API response format to cache format
            # API returns integers divided by 10, so precision is 1 decimal place for kWh
            load_val = float(finalized_data.get("load_today") or 0.0)
            essential_val = float(finalized_data.get("essential_today") or 0.0)
            # Use total_load_today from API if available (most accurate), otherwise calculate from raw values
            total_load_val = float(finalized_data.get("total_load_today") or 0.0)
            if total_load_val == 0.0 and (load_val > 0.0 or essential_val > 0.0):
                # Calculate from raw values, then round to match API precision (1 decimal)
                total_load_val = round(load_val + essential_val, 1)
            else:
                total_load_val = round(total_load_val, 1)

            grid_val = round(float(finalized_data.get("grid_in_today") or 0.0), 1)
            saved_kwh = max(0.0, round(total_load_val - grid_val, 1))
            savings_vnd = round(saved_kwh * DEFAULT_TARIFF_VND_PER_KWH, 0)  # Money: no decimals
            values = {
                "pv": round(float(finalized_data.get("pv_today") or 0.0), 1),
                "grid": grid_val,
                "load": round(load_val, 1),
                "essential": round(essential_val, 1),
                "total_load": total_load_val,
                "charge": round(float(finalized_data.get("charge_today") or 0.0), 1),
                "discharge": round(float(finalized_data.get("discharge_today") or 0.0), 1),
                "saved_kwh": saved_kwh,
                "savings_vnd": savings_vnd,
            }

            # Check if data is meaningful (not all zeros)
            is_empty = all(abs(v) < 1e-6 for v in values.values())

            # Load, update and save in one executor job, with the cache read
            # *after* the API call.  Reading it before the call let a backfill
            # that saved during the request be overwritten by this stale copy.
            # The recompute walks the whole daily map, so it stays off the
            # event loop as well.
            def _persist() -> bool:
                cache = cache_io.load_year(device_id, year, auto_recompute=False)
                if is_empty:
                    if yesterday_date in cache.get("daily", {}):
                        # An all-zero answer cannot beat a reading already held.
                        return False
                    cache_io.save_year(device_id, year, cache_io.mark_empty(cache, yesterday_date))
                    return False
                updated, _m = cache_io.update_daily(cache, yesterday_date, values)
                updated.setdefault("meta", {})["last_backfill_date"] = yesterday_date
                cache_io.save_year(device_id, year, cache_io.recompute_aggregates(updated))
                return True

            if not await self.hass.async_add_executor_job(_persist):
                _LOGGER.debug("Finalized data for %s is empty", yesterday_date)
                return

            _LOGGER.info(
                f"Auto-saved finalized data for {yesterday_date} to cache: "
                f"PV={values['pv']:.2f}kWh, Grid={values['grid']:.2f}kWh, "
                f"Load={values['load']:.2f}kWh, Charge={values['charge']:.2f}kWh, "
                f"Discharge={values['discharge']:.2f}kWh"
            )
        except Exception as err:
            _LOGGER.warning(f"Failed to auto-save finalized data for {yesterday_date}: {err}")
            # Don't raise - this is a best-effort operation
