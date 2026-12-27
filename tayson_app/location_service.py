from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

import requests

from .logging_utils import logger
from .settings import MapsConfig

GEOCODING_URL = "https://maps.googleapis.com/maps/api/geocode/json"
CACHE_TTL_SECONDS = 3600
CACHE_MAX_ENTRIES = 256
REQUEST_TIMEOUT_SECONDS = 6


@dataclass(frozen=True)
class LocationResult:
    formatted_address: str
    place_id: str | None
    lat: float | None
    lng: float | None
    maps_url: str | None
    source: str
    status: str


class LocationProvider(Protocol):
    def geocode(
        self, query: str, language: str, region: str
    ) -> LocationResult:
        ...


def _maps_url(formatted_address: str, place_id: str | None) -> str:
    params = [("api", "1"), ("query", formatted_address)]
    if place_id:
        params.append(("query_place_id", place_id))
    return "https://www.google.com/maps/search/?" + urlencode(params)


class GoogleGeocodingProvider:
    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def geocode(
        self, query: str, language: str, region: str
    ) -> LocationResult:
        try:
            response = requests.get(
                GEOCODING_URL,
                params={
                    "address": query,
                    "key": self._api_key,
                    "language": language,
                    "region": region,
                },
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError, TypeError):
            logger.warning("Google Geocoding недоступен; использую исходную локацию")
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "unavailable"
            )

        if not isinstance(payload, dict):
            logger.warning("Google Geocoding вернул некорректный ответ")
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "unavailable"
            )
        api_status = payload.get("status")
        if api_status == "ZERO_RESULTS":
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "zero_results"
            )
        if api_status == "INVALID_REQUEST":
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "invalid_request"
            )
        if api_status != "OK":
            logger.warning("Google Geocoding завершился ошибкой; использую исходную локацию")
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "unavailable"
            )

        results = payload.get("results")
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            logger.warning("Google Geocoding вернул некорректный результат")
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "unavailable"
            )
        first = results[0]
        address = first.get("formatted_address")
        geometry = first.get("geometry")
        coordinates = geometry.get("location") if isinstance(geometry, dict) else None
        if (
            not isinstance(address, str)
            or not address.strip()
            or not isinstance(coordinates, dict)
        ):
            logger.warning("Google Geocoding вернул неполный результат")
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "unavailable"
            )
        lat, lng = coordinates.get("lat"), coordinates.get("lng")
        if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
            logger.warning("Google Geocoding вернул некорректные координаты")
            return LocationResult(
                query, None, None, None, None, "google_geocoding", "unavailable"
            )
        place_id = first.get("place_id")
        if not isinstance(place_id, str) or not place_id:
            place_id = None
        formatted_address = address.strip()
        return LocationResult(
            formatted_address,
            place_id,
            float(lat),
            float(lng),
            _maps_url(formatted_address, place_id),
            "google_geocoding",
            "matched",
        )


class LocationService:
    def __init__(
        self,
        config: MapsConfig,
        provider: LocationProvider | None = None,
        *,
        cache_ttl: int = CACHE_TTL_SECONDS,
        cache_max_entries: int = CACHE_MAX_ENTRIES,
    ) -> None:
        self.config = config
        self.provider = provider or (
            GoogleGeocodingProvider(config.api_key) if config.api_key else None
        )
        self.cache_ttl = cache_ttl
        self.cache_max_entries = cache_max_entries
        self._cache: OrderedDict[
            tuple[str, str, str], tuple[float, LocationResult]
        ] = OrderedDict()
        self._lock = threading.Lock()

    def resolve(self, raw_location: str) -> LocationResult:
        query = " ".join(raw_location.split())
        if not query:
            return LocationResult("", None, None, None, None, "raw", "empty")
        if self.provider is None:
            logger.warning("GOOGLE_MAPS_API_KEY не задан; геокодирование отключено")
            return LocationResult(query, None, None, None, None, "raw", "disabled")

        key = (
            query.casefold(),
            self.config.default_language,
            self.config.default_region,
        )
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached[0] > now:
                self._cache.move_to_end(key)
                return cached[1]
            if cached:
                del self._cache[key]

        result = self.provider.geocode(
            query,
            self.config.default_language,
            self.config.default_region,
        )
        if result.status in {"matched", "zero_results"}:
            with self._lock:
                self._cache[key] = (time.monotonic() + self.cache_ttl, result)
                self._cache.move_to_end(key)
                while len(self._cache) > self.cache_max_entries:
                    self._cache.popitem(last=False)
        return result
