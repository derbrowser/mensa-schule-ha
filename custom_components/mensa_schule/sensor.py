"""Sensoren: Guthaben, Essen heute/morgen, nächste Bestellung, nächster offener Tag, Speiseplan,
Kontobewegungen (letzte Buchung, letzte Aufladung, Ausgaben im Monat)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MensaConfigEntry
from .const import CURRENCY, HORIZON_DAYS, TRANSACTION_MAX
from .entity import (
    MensaEntity,
    day_dict,
    meal_dict,
    offers,
    ordered,
    transaction_dict,
    upcoming_days,
)

TEXT = {
    "de": {"none": "kein Angebot", "open": "nicht bestellt"},
    "en": {"none": "no offer", "open": "not ordered"},
}


async def async_setup_entry(
    hass: HomeAssistant, entry: MensaConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    c = entry.runtime_data
    async_add_entities(
        [
            MensaBalance(c),
            MensaMealDay(c, "today", 0),
            MensaMealDay(c, "tomorrow", 1),
            MensaNextOrder(c),
            MensaNextOpenDay(c),
            MensaMenu(c),
            MensaLastTransaction(c),
            MensaLastTopup(c),
            MensaMonthSpending(c),
        ]
    )


class MensaBalance(MensaEntity, SensorEntity):
    _attr_translation_key = "balance"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = CURRENCY
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "balance")

    @property
    def native_value(self) -> float | None:
        return self.data.balance


class MensaMealDay(MensaEntity, SensorEntity):
    """Bestelltes Essen für heute/morgen, sonst 'nicht bestellt' oder 'kein Angebot'."""

    def __init__(self, coordinator, kind: str, offset: int) -> None:
        super().__init__(coordinator, f"meal_{kind}")
        self._attr_translation_key = f"meal_{kind}"
        self._offset = offset

    @property
    def _day(self) -> date:
        return self.today + timedelta(days=self._offset)

    @property
    def native_value(self) -> str:
        texts = TEXT["de" if self.language.startswith("de") else "en"]
        got = ordered(self.data, self._day)
        if got:
            return " + ".join(i.name for i in got)
        return texts["open"] if offers(self.data, self._day) else texts["none"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        got = ordered(self.data, self._day)
        items = offers(self.data, self._day)
        return {
            "date": self._day.isoformat(),
            "has_offer": bool(items),
            "is_ordered": bool(got),
            "orderable": any(i.orderable for i in items),
            "ordered_meals": [meal_dict(i) for i in got],
            "offer": [meal_dict(i) for i in items],
        }


class MensaNextOrder(MensaEntity, SensorEntity):
    """Datum der nächsten bestellten Mahlzeit (ab heute)."""

    _attr_translation_key = "next_order"
    _attr_device_class = SensorDeviceClass.DATE

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "next_order")

    def _next(self) -> date | None:
        days = sorted({i.day for i in self.data.items if i.ordered and i.day >= self.today})
        return days[0] if days else None

    @property
    def native_value(self) -> date | None:
        return self._next()

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        d = self._next()
        return {"meals": [meal_dict(i) for i in ordered(self.data, d)]} if d else None


class MensaNextOpenDay(MensaEntity, SensorEntity):
    """Nächster Tag mit Angebot, an dem noch bestellt werden kann und noch nichts bestellt ist."""

    _attr_translation_key = "next_open_day"
    _attr_device_class = SensorDeviceClass.DATE

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "next_open_day")

    def _open_days(self) -> list[date]:
        by_day: dict[date, list] = {}
        for i in self.data.items:
            if i.day >= self.today:
                by_day.setdefault(i.day, []).append(i)
        return sorted(
            d
            for d, items in by_day.items()
            if any(i.orderable for i in items) and not any(i.ordered for i in items)
        )

    @property
    def native_value(self) -> date | None:
        days = self._open_days()
        return days[0] if days else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        days = self._open_days()
        return {"open_days": [d.isoformat() for d in days], "count": len(days)}


class MensaMenu(MensaEntity, SensorEntity):
    """Speiseplan der nächsten 7 Tage. Zustand = Anzahl Tage mit Angebot, Details im Attribut."""

    _attr_translation_key = "menu"
    _attr_native_unit_of_measurement = "d"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "menu")

    @property
    def native_value(self) -> int:
        return len(upcoming_days(self.data, self.today))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        days = upcoming_days(self.data, self.today)
        return {
            "horizon_days": HORIZON_DAYS,
            "days": [day_dict(self.data, d, self.language) for d in days],
        }


class _MensaTransactionEntity(MensaEntity, SensorEntity):
    """Basis: nur verfügbar, wenn die Kontenbewegung schon einmal gelesen wurde."""

    @property
    def available(self) -> bool:
        return super().available and self.data is not None and self.data.transactions is not None

    @property
    def transactions(self):
        return self.data.transactions or []


class MensaLastTransaction(_MensaTransactionEntity):
    """Betrag der jüngsten Buchung; Attribut `transactions` mit den Buchungen der letzten 90 Tage."""

    _attr_translation_key = "last_transaction"
    _unrecorded_attributes = frozenset({"transactions"})  # Liste nicht in die Datenbank schreiben
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = CURRENCY
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "last_transaction")

    @property
    def native_value(self) -> float | None:
        tx = self.transactions
        return tx[0].amount if tx else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        tx = self.transactions
        latest = transaction_dict(tx[0]) if tx else {}
        return {
            **latest,
            "count": len(tx),
            "transactions": [transaction_dict(t) for t in tx[:TRANSACTION_MAX]],
        }


class MensaLastTopup(_MensaTransactionEntity):
    """Datum (Wertstellung) der letzten Aufladung, Betrag im Attribut."""

    _attr_translation_key = "last_topup"
    _attr_device_class = SensorDeviceClass.DATE

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "last_topup")

    def _last(self):
        return next((t for t in self.transactions if t.kind == "topup"), None)

    @property
    def native_value(self) -> date | None:
        t = self._last()
        if t is None:
            return None
        return t.value_date or (t.time.date() if t.time else None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        t = self._last()
        return {"amount": t.amount, "description": t.description} if t else {}


class MensaMonthSpending(_MensaTransactionEntity):
    """Ausgaben im laufenden Monat (Bestellungen abzüglich Stornos plus Pausenverkauf), positiv in Euro."""

    _attr_translation_key = "month_spending"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = CURRENCY
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "month_spending")

    def _month(self):
        t0 = self.today.replace(day=1)
        return [
            t
            for t in self.transactions
            if t.time is not None and t.time.date() >= t0 and t.amount is not None and t.kind != "topup"
        ]

    @property
    def native_value(self) -> float | None:
        return round(-sum(t.amount for t in self._month()), 2) + 0.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        tx = self._month()
        meals = [t for t in tx if t.kind in ("order", "cancel")]
        kiosk = [t for t in tx if t.kind == "kiosk"]
        topups = [
            t for t in self.transactions
            if t.kind == "topup" and t.time is not None and t.time.date() >= self.today.replace(day=1)
        ]
        return {
            "month": self.today.strftime("%Y-%m"),
            "meals": round(-sum(t.amount for t in meals), 2),
            "meals_count": sum(1 for t in meals if t.kind == "order") - sum(1 for t in meals if t.kind == "cancel"),
            "kiosk": round(-sum(t.amount for t in kiosk), 2),
            "kiosk_count": len(kiosk),
            "topups": round(sum(t.amount for t in topups), 2),
        }
