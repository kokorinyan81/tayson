from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from email.utils import parsedate_to_datetime
from typing import Callable

import requests

from .settings import FxConfig

REQUEST_TIMEOUT_SECONDS = 6
MAX_AMOUNT = Decimal("1000000000000000")
FX_SOURCE_NAME = "ExchangeRate-API"
FX_SOURCE_URL = "https://www.exchangerate-api.com"
FX_INPUT_EXAMPLE = "Введите сумму и код валюты, например: 1500 CZK или 1500 CZK UAH."

_AMOUNT_PATTERN = r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d+)?"
_INPUT_PATTERN = re.compile(
    rf"^\s*(?P<amount>{_AMOUNT_PATTERN})\s*(?P<source>[A-Za-z]{{3}})"
    rf"(?:(?:\s*->\s*|\s+to\s+|\s+в\s+|\s+)(?P<target>[A-Za-z]{{3}}))?\s*$",
    re.IGNORECASE,
)
_PRICE_PATTERN = re.compile(
    rf"(?<![\w\d])(?P<approx>~\s*)?"
    rf"(?P<first>{_AMOUNT_PATTERN})"
    rf"(?:\s*(?:[-–—])\s*(?P<second>{_AMOUNT_PATTERN}))?"
    rf"(?P<currency>\s*(?:Kč|CZK)(?![A-Za-z]))",
    re.IGNORECASE,
)


class FxServiceError(ValueError):
    """A user-correctable FX input or exchange-rate availability error."""


@dataclass(frozen=True)
class RateSnapshot:
    rates: dict[str, Decimal]
    updated_at: str
    expires_at: float


@dataclass(frozen=True)
class FxConversion:
    converted_amount: Decimal
    direct_rate: Decimal
    inverse_rate: Decimal
    updated_at: str
    source_name: str
    source_url: str
    is_stale: bool


def _parse_amount(value: str) -> Decimal:
    normalized = re.sub(r"[ \u00a0\u202f]", "", value).replace(",", ".")
    try:
        amount = Decimal(normalized)
    except InvalidOperation as error:
        raise FxServiceError(FX_INPUT_EXAMPLE) from error
    if not amount.is_finite() or amount <= 0 or amount > MAX_AMOUNT:
        raise FxServiceError(
            "Сумма должна быть больше нуля и не превышать 1 000 000 000 000 000. "
            + FX_INPUT_EXAMPLE
        )
    return amount


def parse_fx_input(text: str) -> tuple[Decimal, str, str | None]:
    """Parse an amount, source currency, and optional target currency."""
    match = _INPUT_PATTERN.fullmatch(text if isinstance(text, str) else "")
    if match is None:
        raise FxServiceError(FX_INPUT_EXAMPLE)
    amount = _parse_amount(match.group("amount"))
    source = match.group("source").upper()
    target = match.group("target")
    return amount, source, target.upper() if target else None


def _format_fixed(value: Decimal, decimal_places: int, *, trim: bool = False) -> str:
    quantum = Decimal(1).scaleb(-decimal_places)
    with localcontext() as context:
        context.prec = max(40, len(value.as_tuple().digits) + decimal_places + 4)
        rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    rendered = f"{rounded:,.{decimal_places}f}".replace(",", " ")
    if trim and "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
        if "." not in rendered:
            rendered += ".00"
        elif len(rendered.partition(".")[2]) == 1:
            rendered += "0"
    return rendered


def format_amount(value: Decimal) -> str:
    return _format_fixed(value, 2)


def format_rate(value: Decimal) -> str:
    if value == 0:
        return "0.00"
    decimal_places = max(2, 6 - value.adjusted() - 1)
    return _format_fixed(value, min(decimal_places, 24), trim=True)


class FxService:
    def __init__(
        self,
        config: FxConfig | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or FxConfig.from_environment()
        self._clock = clock
        self._cache: RateSnapshot | None = None
        self._lock = threading.Lock()

    def clear_cache(self) -> None:
        with self._lock:
            self._cache = None

    def _fetch_snapshot(self, fetched_at: float) -> RateSnapshot:
        try:
            response = requests.get(
                self.config.api_url,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as error:
            raise FxServiceError("Не удалось получить курсы валют.") from error

        if not isinstance(payload, dict) or payload.get("result") != "success":
            raise FxServiceError("Источник курсов вернул некорректный ответ.")
        raw_rates = payload.get("rates")
        updated_raw = payload.get("time_last_update_utc")
        next_update_raw = payload.get("time_next_update_unix")
        if not isinstance(raw_rates, dict) or not isinstance(updated_raw, str):
            raise FxServiceError("Источник курсов вернул некорректные данные.")
        if (
            isinstance(next_update_raw, bool)
            or not isinstance(next_update_raw, (int, float))
        ):
            raise FxServiceError("Источник курсов вернул некорректный срок обновления.")

        try:
            updated = parsedate_to_datetime(updated_raw)
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            readable_updated = updated.astimezone(timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
            next_update = float(next_update_raw)
            if not math.isfinite(next_update):
                raise ValueError
        except (TypeError, ValueError, OverflowError) as error:
            raise FxServiceError("Источник курсов вернул некорректную дату.") from error

        rates: dict[str, Decimal] = {}
        for raw_code, raw_rate in raw_rates.items():
            if not isinstance(raw_code, str) or not re.fullmatch(
                r"[A-Za-z]{3}", raw_code
            ):
                continue
            try:
                rate = Decimal(str(raw_rate))
            except (InvalidOperation, ValueError):
                continue
            if rate.is_finite() and rate > 0:
                rates[raw_code.upper()] = rate
        if not rates:
            raise FxServiceError("Источник курсов не содержит валидных валют.")
        if "USD" not in rates:
            raise FxServiceError("Источник курсов не содержит базовую валюту USD.")

        ttl = min(
            self.config.cache_ttl_seconds,
            max(300.0, next_update - fetched_at),
        )
        return RateSnapshot(rates, readable_updated, fetched_at + ttl)

    def get_rates(self) -> tuple[RateSnapshot, bool]:
        with self._lock:
            now = self._clock()
            cached = self._cache
            if cached is not None and now < cached.expires_at:
                return cached, False
            try:
                snapshot = self._fetch_snapshot(now)
            except FxServiceError as error:
                if cached is not None:
                    return cached, True
                raise FxServiceError(
                    "Курсы валют сейчас недоступны. Попробуйте позже."
                ) from error
            self._cache = snapshot
            return snapshot, False

    def convert(
        self,
        amount: Decimal | int | str,
        from_code: str,
        to_code: str,
    ) -> FxConversion:
        try:
            parsed_amount = amount if isinstance(amount, Decimal) else Decimal(str(amount))
        except (InvalidOperation, ValueError) as error:
            raise FxServiceError(FX_INPUT_EXAMPLE) from error
        if (
            not parsed_amount.is_finite()
            or parsed_amount <= 0
            or parsed_amount > MAX_AMOUNT
        ):
            raise FxServiceError(
                "Сумма должна быть больше нуля и не превышать 1 000 000 000 000 000. "
                + FX_INPUT_EXAMPLE
            )
        if not isinstance(from_code, str) or not re.fullmatch(
            r"[A-Za-z]{3}", from_code
        ):
            raise FxServiceError("Код исходной валюты должен состоять из 3 латинских букв.")
        if not isinstance(to_code, str) or not re.fullmatch(r"[A-Za-z]{3}", to_code):
            raise FxServiceError("Код целевой валюты должен состоять из 3 латинских букв.")
        source, target = from_code.upper(), to_code.upper()
        snapshot, is_stale = self.get_rates()
        if source not in snapshot.rates or target not in snapshot.rates:
            missing = source if source not in snapshot.rates else target
            raise FxServiceError(f"Валюта {missing} не поддерживается источником курсов.")

        with localcontext() as context:
            context.prec = 50
            direct_rate = snapshot.rates[target] / snapshot.rates[source]
            inverse_rate = snapshot.rates[source] / snapshot.rates[target]
            converted_amount = (
                parsed_amount if source == target else parsed_amount * direct_rate
            )
        return FxConversion(
            converted_amount,
            Decimal(1) if source == target else direct_rate,
            Decimal(1) if source == target else inverse_rate,
            snapshot.updated_at,
            FX_SOURCE_NAME,
            FX_SOURCE_URL,
            is_stale,
        )


def annotate_czk_prices_with_eur(text: str, fx_service: FxService) -> str:
    """Append EUR equivalents only to numbers immediately followed by Kč/CZK."""
    if not text or re.search(r"€|\bEUR\b", text, re.IGNORECASE):
        return text

    def replace(match: re.Match[str]) -> str:
        try:
            first_amount = _parse_amount(match.group("first"))
            first_conversion = fx_service.convert(first_amount, "CZK", "EUR")
            first_eur = first_conversion.converted_amount
            second_raw = match.group("second")
            if second_raw is None:
                equivalent = f"(≈ {format_amount(first_eur)} €)"
            else:
                second_amount = _parse_amount(second_raw)
                second_eur = second_amount * first_conversion.direct_rate
                equivalent = (
                    f"(~{format_amount(first_eur)}–"
                    f"{format_amount(second_eur)} €)"
                )
        except FxServiceError:
            return match.group(0)
        return match.group(0) + " " + equivalent

    return _PRICE_PATTERN.sub(replace, text)
