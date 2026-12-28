from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import requests

from .logging_utils import _safe_error, logger
from .settings import MapsConfig

PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_FIELD_MASK = (
    "places.id,places.displayName,places.formattedAddress,"
    "places.shortFormattedAddress,places.location,places.googleMapsUri,"
    "places.businessStatus,places.types,places.primaryType,"
    "places.primaryTypeDisplayName"
)
REQUEST_TIMEOUT_SECONDS = 6
CACHE_MAX_ENTRIES = 256
EARTH_RADIUS_METERS = 6_371_000


@dataclass(frozen=True)
class PlaceCandidate:
    place_id: str
    name: str
    address: str
    lat: float
    lng: float
    distance_m: float
    google_maps_uri: str
    business_status: str | None
    types: tuple[str, ...]
    primary_type: str | None
    primary_type_label: str | None


@dataclass(frozen=True)
class PlacesSearchResult:
    status: str
    candidates: tuple[PlaceCandidate, ...] = ()


@dataclass
class FindSearchBudget:
    charged: bool = False


def haversine_distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate great-circle distance without an additional paid API field."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lng2 - lng1)
    value = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * EARTH_RADIUS_METERS * math.asin(math.sqrt(min(1.0, value)))


def _maps_uri(name: str, place_id: str, uri: object) -> str:
    if isinstance(uri, str) and uri:
        parsed = urlsplit(uri)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme == "https" and (
            hostname == "google.com" or hostname.endswith(".google.com")
        ):
            return uri
    params = urlencode({"api": "1", "query": name, "query_place_id": place_id})
    return "https://www.google.com/maps/search/?" + params


class PlacesService:
    """Uses Text Search Pro only; never request rating, hours, price, website, reviews or phone fields (Enterprise/Atmosphere SKUs)."""

    def __init__(
        self,
        config: MapsConfig,
        timezone_name: str,
        *,
        cache_ttl_seconds: int | None = None,
    ) -> None:
        self.config = config
        self.timezone_name = timezone_name
        self.cache_ttl_seconds = (
            config.find_cache_ttl_seconds
            if cache_ttl_seconds is None
            else cache_ttl_seconds
        )
        self._cache: OrderedDict[
            tuple[float, float, int, str, str, str],
            tuple[float, PlacesSearchResult],
        ] = OrderedDict()
        self._lock = threading.Lock()
        # This best-effort local limit resets with the process; enforce hard caps in Google Cloud Quotas.
        self._daily_date: date | None = None
        self._daily_count = 0

    def new_search_budget(self) -> FindSearchBudget:
        return FindSearchBudget()

    def _cache_key(
        self, query: str, lat: float, lng: float, radius_meters: float
    ) -> tuple[float, float, int, str, str, str]:
        normalized_query = " ".join(query.split()).casefold()
        return (
            round(lat, 3),
            round(lng, 3),
            round(radius_meters),
            normalized_query,
            self.config.default_language,
            self.config.default_region,
        )

    def _cached(
        self, key: tuple[float, float, int, str, str, str]
    ) -> PlacesSearchResult | None:
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached is None:
                return None
            if cached[0] <= now:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return cached[1]

    def _remember(
        self,
        key: tuple[float, float, int, str, str, str],
        result: PlacesSearchResult,
    ) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        with self._lock:
            self._cache[key] = (
                time.monotonic() + self.cache_ttl_seconds,
                result,
            )
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)

    def _claim_daily_slot(self, budget: FindSearchBudget) -> bool:
        if budget.charged:
            return True
        today = datetime.now(ZoneInfo(self.timezone_name)).date()
        with self._lock:
            if today != self._daily_date:
                self._daily_date = today
                self._daily_count = 0
            if self._daily_count >= self.config.find_daily_limit:
                return False
            self._daily_count += 1
            budget.charged = True
            return True

    def search_text(
        self,
        query: str,
        lat: float,
        lng: float,
        *,
        budget: FindSearchBudget | None = None,
        radius_meters: float | None = None,
    ) -> PlacesSearchResult:
        if not self.config.api_key:
            return PlacesSearchResult("disabled")
        normalized_query = " ".join(query.split())
        if not normalized_query:
            return PlacesSearchResult("invalid_query")
        radius = (
            self.config.find_radius_meters
            if radius_meters is None
            else float(radius_meters)
        )
        key = self._cache_key(normalized_query, lat, lng, radius)
        cached = self._cached(key)
        if cached is not None:
            return cached
        search_budget = budget or self.new_search_budget()
        if not self._claim_daily_slot(search_budget):
            return PlacesSearchResult("daily_limit")

        body = {
            "textQuery": normalized_query,
            "languageCode": self.config.default_language,
            "regionCode": self.config.default_region.upper(),
            "pageSize": 10,
            "locationBias": {
                "circle": {
                    "center": {"latitude": lat, "longitude": lng},
                    "radius": float(radius),
                }
            },
        }
        try:
            response = requests.post(
                PLACES_SEARCH_URL,
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Api-Key": self.config.api_key,
                    "X-Goog-FieldMask": PLACES_FIELD_MASK,
                },
                json=body,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Places API вернул некорректный JSON")
            result = PlacesSearchResult(
                "ok", tuple(self._parse_places(payload.get("places"), lat, lng))
            )
            self._remember(key, result)
            return result
        except (requests.RequestException, ValueError, TypeError) as error:
            safe_error = _safe_error(error)
            if self.config.api_key:
                safe_error = safe_error.replace(self.config.api_key, "[скрыто]")
            logger.warning("Google Places недоступен: %s", safe_error)
            return PlacesSearchResult("unavailable")

    @staticmethod
    def _parse_places(
        places: object, origin_lat: float, origin_lng: float
    ) -> list[PlaceCandidate]:
        if not isinstance(places, list):
            return []
        parsed: list[PlaceCandidate] = []
        seen_ids: set[str] = set()
        for place in places:
            if not isinstance(place, dict):
                continue
            place_id = place.get("id")
            status = place.get("businessStatus")
            if (
                not isinstance(place_id, str)
                or not place_id
                or place_id in seen_ids
                or status == "CLOSED_PERMANENTLY"
            ):
                continue
            name_data = place.get("displayName")
            name = name_data.get("text") if isinstance(name_data, dict) else None
            address = place.get("shortFormattedAddress") or place.get("formattedAddress")
            location = place.get("location")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not isinstance(address, str)
                or not address.strip()
                or not isinstance(location, dict)
            ):
                continue
            try:
                lat, lng = float(location["latitude"]), float(location["longitude"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (
                math.isfinite(lat)
                and math.isfinite(lng)
                and -90 <= lat <= 90
                and -180 <= lng <= 180
            ):
                continue
            types_value = place.get("types")
            types = tuple(
                value for value in types_value
                if isinstance(value, str)
            ) if isinstance(types_value, list) else ()
            primary_type = place.get("primaryType")
            label_data = place.get("primaryTypeDisplayName")
            label = label_data.get("text") if isinstance(label_data, dict) else None
            parsed.append(PlaceCandidate(
                place_id=place_id,
                name=name.strip(),
                address=address.strip(),
                lat=lat,
                lng=lng,
                distance_m=haversine_distance_m(origin_lat, origin_lng, lat, lng),
                google_maps_uri=_maps_uri(name.strip(), place_id, place.get("googleMapsUri")),
                business_status=status if isinstance(status, str) else None,
                types=types,
                primary_type=primary_type if isinstance(primary_type, str) else None,
                primary_type_label=label.strip() if isinstance(label, str) and label.strip() else None,
            ))
            seen_ids.add(place_id)
        parsed.sort(key=lambda candidate: candidate.distance_m)
        return parsed[:10]

    @property
    def daily_count(self) -> int:
        from datetime import datetime

        today = datetime.now(ZoneInfo(self.timezone_name)).date()
        with self._lock:
            if today != self._daily_date:
                return 0
            return self._daily_count
