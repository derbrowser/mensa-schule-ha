"""HTTP-Client für das WebMenü-Portal (Login per ASP.NET-Formular, Lesen, Bestellen/Abbestellen)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import aiohttp

from .const import (
    BALANCE_URL,
    BASE_URL,
    LOGIN_URL,
    MAX_EXTRA_PAGES,
    MENU_URL,
    NEXT_WEEK_FROM_WEEKDAY,
    TRANSACTION_DAYS,
)
from .parser import (
    MealItem,
    MenuPage,
    Transaction,
    is_login_page,
    order_hints,
    page_summary,
    parse_balance_page,
    parse_login_form,
    parse_menu_page,
)

_LOGGER = logging.getLogger(__name__)
TIMEOUT = aiohttp.ClientTimeout(total=45)


class MensaError(Exception):
    """Basisklasse."""


class MensaAuthError(MensaError):
    """Zugangsdaten falsch."""


class MensaConnectionError(MensaError):
    """Server nicht erreichbar oder unerwartete Antwort."""


class MensaOrderError(MensaError):
    """Bestellen/Abbestellen nicht möglich (Frist, kein Angebot, Portal-Mechanik unbekannt)."""


@dataclass
class MensaData:
    """Alles, was die Sensoren brauchen."""

    balance: float | None = None
    account: str | None = None
    items: list[MealItem] = field(default_factory=list)
    # Kontobewegungen der letzten TRANSACTION_DAYS Tage, neueste zuerst; None = (noch) nicht lesbar
    transactions: list[Transaction] | None = None

    def days(self) -> dict[date, list[MealItem]]:
        out: dict[date, list[MealItem]] = {}
        for it in sorted(self.items, key=lambda i: (i.day, i.group)):
            out.setdefault(it.day, []).append(it)
        return out


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def target_weeks(today: date) -> list[date]:
    """Montage der Wochen, die geholt werden.

    Mo-Fr die aktuelle und die folgende Woche (damit der Speiseplan der nächsten Woche schon
    sichtbar ist, sobald das Portal ihn veröffentlicht), ab Samstag nur die Folgewoche.
    """
    monday = _monday(today)
    if today.weekday() >= NEXT_WEEK_FROM_WEEKDAY:
        return [monday + timedelta(days=7)]
    return [monday, monday + timedelta(days=7)]


class MensaClient:
    def __init__(self, session: aiohttp.ClientSession, username: str, password: str) -> None:
        self._session = session
        self._username = username
        self._password = password
        self.last_lines: list[str] = []
        self.last_order: dict = {}  # Ablauf der letzten Bestellung/Abbestellung (für die Diagnose)
        self.last_transactions: dict = {}  # Abruf der Kontenbewegung (für die Diagnose)
        self._transactions: list[Transaction] | None = None  # letzter gelungener Stand
        # Abruf und Bestellung teilen sich Sitzung und Formularzustand: nie gleichzeitig
        self._lock = asyncio.Lock()

    async def async_login(self) -> None:
        try:
            async with self._session.get(LOGIN_URL, timeout=TIMEOUT) as resp:
                html = await resp.text()
                page_url = str(resp.url)
            if not is_login_page(html):
                return  # Sitzung noch gültig
            try:
                action, hidden, user_f, pw_f, target = parse_login_form(html, page_url)
            except ValueError as err:
                raise MensaConnectionError(f"Login-Formular nicht lesbar: {err}") from err
            payload = {
                **hidden,
                "__EVENTTARGET": target,
                "__EVENTARGUMENT": "",
                user_f: self._username,
                pw_f: self._password,
            }
            async with self._session.post(
                action,
                data=payload,
                headers={"Referer": page_url, "Origin": BASE_URL},
                timeout=TIMEOUT,
            ) as resp:
                if resp.status >= 400:
                    raise MensaConnectionError(f"Login-Antwort HTTP {resp.status}")
                result = await resp.text()
            if is_login_page(result):
                raise MensaAuthError("Anmeldung fehlgeschlagen")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MensaConnectionError(str(err)) from err

    async def _get_menu(self) -> str:
        async with self._session.get(MENU_URL, timeout=TIMEOUT) as resp:
            if resp.status >= 500:
                raise MensaConnectionError(f"Serverfehler {resp.status}")
            return await resp.text()

    async def _post_menu(self, payload: dict[str, str]) -> str:
        async with self._session.post(
            MENU_URL,
            data=payload,
            headers={"Referer": MENU_URL, "Origin": BASE_URL},
            timeout=TIMEOUT,
        ) as resp:
            if resp.status >= 500:
                raise MensaConnectionError(f"Serverfehler {resp.status}")
            return await resp.text()

    async def async_get_data(self, today: date) -> MensaData:
        async with self._lock:
            return await self._get_data(today)

    async def _get_data(self, today: date) -> MensaData:
        """Aktuelle und folgende Woche holen; ab Samstag nur die Folgewoche.

        Welche Woche das Portal beim ersten Aufruf zeigt, ist nicht festgelegt. Deshalb werden die
        gewünschten Wochen immer gezielt über die Datumsauswahl angesteuert (vorwärts und rückwärts).
        """
        wanted = target_weeks(today)
        try:
            html = await self._get_menu()
            if is_login_page(html):
                _LOGGER.debug("Sitzung abgelaufen, melde neu an")
                await self.async_login()
                html = await self._get_menu()
                if is_login_page(html):
                    raise MensaAuthError("Speiseplan nach Login nicht erreichbar")

            self.last_lines = page_summary(html)
            first = parse_menu_page(html)
            pages = [first]
            shown = _monday(first.week_start) if first.week_start else None
            _LOGGER.debug("Portal zeigt Woche ab %s, gewünscht: %s", shown, wanted)

            current = shown
            for week in wanted:
                if week == current:
                    continue
                if len(pages) > MAX_EXTRA_PAGES:
                    break
                last = pages[-1]
                payload = dict(last.fields)
                payload["__EVENTARGUMENT"] = ""
                if last.date_field:
                    payload[last.date_field] = week.strftime("%d.%m.%Y")
                    payload["__EVENTTARGET"] = last.date_field
                elif last.next_target and current is not None and week == current + timedelta(days=7):
                    payload["__EVENTTARGET"] = last.next_target
                else:
                    _LOGGER.warning("Woche ab %s lässt sich nicht ansteuern (kein Datumsfeld)", week)
                    continue
                html = await self._post_menu(payload)
                if is_login_page(html):
                    raise MensaConnectionError("Sitzung beim Blättern verloren")
                page = parse_menu_page(html)
                pages.append(page)
                current = _monday(page.week_start) if page.week_start else week
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MensaConnectionError(str(err)) from err

        if first.balance is None and not any(p.items for p in pages):
            raise MensaConnectionError(
                "Keine Daten im Portal erkannt (Layout geändert?). "
                "Der Diagnose-Download der Integration enthält den Seitentext."
            )
        items: dict[tuple, MealItem] = {}
        for p in pages:
            for it in p.items:
                if it.day >= today and _monday(it.day) in wanted:  # vergangene Tage und fremde Wochen verwerfen
                    items[(it.day, it.group, it.name)] = it
        data = MensaData(balance=first.balance, account=first.account, items=list(items.values()))
        data.transactions = await self._get_transactions(today)
        _LOGGER.debug(
            "Gelesen: Guthaben=%s, %d Gerichte an %d Tagen (%d Seiten)",
            data.balance,
            len(data.items),
            len(data.days()),
            len(pages),
        )
        return data

    # ------------------------------------------------------------------ Kontenbewegung

    async def _get_transactions(self, today: date) -> list[Transaction] | None:
        """Buchungen der letzten TRANSACTION_DAYS Tage von balance.aspx.

        Die Seite zeigt zunächst den laufenden Monat; über Von/Bis und "Filtern" (Postback) wird der
        Zeitraum erweitert. Fehler hier lassen Speiseplan und Guthaben unberührt: dann bleibt der
        letzte gelungene Stand stehen.
        """
        info: dict = {"at": today.isoformat()}
        try:
            async with self._session.get(BALANCE_URL, timeout=TIMEOUT) as resp:
                html = await resp.text()
            if is_login_page(html):
                info["error"] = "Anmeldeseite statt Kontenbewegung"
                return self._transactions
            page = parse_balance_page(html)
            info.update(
                first_rows=len(page.transactions),
                has_table=page.has_table,
                from_field=page.from_field,
                to_field=page.to_field,
                filter_target=page.filter_target,
            )
            if page.from_field and page.to_field and page.filter_target:
                payload = dict(page.fields)
                payload["__EVENTTARGET"] = page.filter_target
                payload["__EVENTARGUMENT"] = ""
                payload[page.from_field] = (today - timedelta(days=TRANSACTION_DAYS)).strftime("%d.%m.%Y")
                payload[page.to_field] = today.strftime("%d.%m.%Y")
                async with self._session.post(
                    BALANCE_URL,
                    data=payload,
                    headers={"Referer": BALANCE_URL, "Origin": BASE_URL},
                    timeout=TIMEOUT,
                ) as resp:
                    html2 = await resp.text()
                if not is_login_page(html2):
                    filtered = parse_balance_page(html2)
                    if filtered.has_table:
                        page = filtered
                        info["filtered_rows"] = len(page.transactions)
            if not page.has_table:
                info["error"] = "Tabelle der Buchungen nicht gefunden"
                return self._transactions
            self._transactions = page.transactions
            return self._transactions
        except (aiohttp.ClientError, TimeoutError) as err:
            info["error"] = str(err)
            _LOGGER.warning("Kontenbewegung nicht abrufbar: %s", err)
            return self._transactions
        finally:
            self.last_transactions = info

    # ------------------------------------------------------------------ Bestellen

    async def _open_week(self, week: date) -> tuple[MenuPage, str]:
        """Speiseplan öffnen und gezielt die Woche ab `week` (Montag) ansteuern."""
        html = await self._get_menu()
        if is_login_page(html):
            await self.async_login()
            html = await self._get_menu()
            if is_login_page(html):
                raise MensaAuthError("Speiseplan nach Login nicht erreichbar")
        page = parse_menu_page(html)
        current = _monday(page.week_start) if page.week_start else None
        if current == week:
            return page, html
        payload = dict(page.fields)
        payload["__EVENTARGUMENT"] = ""
        if page.date_field:
            payload[page.date_field] = week.strftime("%d.%m.%Y")
            payload["__EVENTTARGET"] = page.date_field
        elif page.next_target and current is not None and week == current + timedelta(days=7):
            payload["__EVENTTARGET"] = page.next_target
        else:
            raise MensaOrderError(f"Woche ab {week:%d.%m.%Y} lässt sich im Portal nicht öffnen")
        html = await self._post_menu(payload)
        if is_login_page(html):
            raise MensaConnectionError("Sitzung beim Blättern verloren")
        page = parse_menu_page(html)
        if page.week_start and _monday(page.week_start) != week:
            raise MensaOrderError(f"Portal zeigt nicht die Woche ab {week:%d.%m.%Y}")
        return page, html

    @staticmethod
    def _pick(items: list[MealItem], menu: str | None) -> MealItem:
        """Gericht des Tages zum Menü-Wunsch suchen ('Menü 1', '1' oder Teil des Namens)."""
        if not menu:
            if len(items) == 1:
                return items[0]
            raise MensaOrderError(
                "Mehrere Menüs an diesem Tag, bitte eines angeben: "
                + ", ".join(i.group for i in items)
            )
        wish = menu.strip().casefold()
        for i in items:
            if i.group.casefold() == wish:
                return i
        if wish.isdigit():
            for i in items:
                if re.search(rf"(?<!\d){wish}(?!\d)", i.group):
                    return i
        hits = [i for i in items if wish in i.group.casefold() or wish in i.name.casefold()]
        if len(hits) == 1:
            return hits[0]
        raise MensaOrderError(
            f"Menü '{menu}' nicht gefunden. Angebot: " + ", ".join(i.group for i in items)
        )

    async def async_set_order(self, day: date, menu: str | None, today: date) -> MealItem | None:
        """Für `day` genau ein Menü bestellen (menu = Text, "" = einziges Angebot des Tages) oder alles
        abbestellen (menu = None).

        Ablauf wie im Browser: Woche öffnen, Häkchen setzen bzw. entfernen, je nach Portal per
        AutoPostBack des Häkchens und/oder über die Speichern-Schaltfläche abschicken. Danach wird die
        Woche neu geladen und geprüft, ob das Portal die Änderung übernommen hat.
        Rückgabe: das bestellte Gericht oder None beim Abbestellen.
        """
        async with self._lock:
            try:
                return await self._set_order(day, menu, today)
            except (aiohttp.ClientError, TimeoutError) as err:
                raise MensaConnectionError(str(err)) from err

    async def _set_order(self, day: date, menu: str | None, today: date) -> MealItem | None:
        cancel = menu is None
        log: dict = {"day": day.isoformat(), "action": "cancel" if cancel else "order", "steps": []}
        self.last_order = log
        if day < today:
            raise MensaOrderError("Der Tag liegt in der Vergangenheit")

        week = _monday(day)
        page, html = await self._open_week(week)
        log["hints"] = order_hints(html)
        items = [i for i in page.items if i.day == day]
        if not items:
            raise MensaOrderError(f"Für den {day:%d.%m.%Y} gibt es (noch) kein Angebot")

        target = None if cancel else self._pick(items, menu)

        def want(i: MealItem) -> bool:
            return target is not None and (i.group, i.name) == (target.group, target.name)

        if all(i.ordered == want(i) for i in items):
            log["result"] = "unverändert"
            return target
        changes = [i for i in items if i.ordered != want(i)]
        if any(not i.orderable for i in changes):
            raise MensaOrderError(f"Die Bestellfrist für den {day:%d.%m.%Y} ist abgelaufen")
        for i in changes:
            if not i.checkbox:
                raise MensaOrderError(
                    "Im Portal fehlt das Häkchenfeld für dieses Gericht (Bestellmechanik unbekannt, "
                    "siehe Diagnose)"
                )
            if i.checkbox_disabled:
                raise MensaOrderError("Das Häkchen ist im Portal gesperrt")

        # Erst abbestellen, dann bestellen: so ist nie mehr als ein Menü pro Tag gebucht
        changes.sort(key=want)
        uses_postback = any(i.checkbox_postback for i in changes)
        if not uses_postback and page.save_control is None:
            raise MensaOrderError(
                "Bestellmechanik des Portals nicht erkannt (weder Sofort-Speichern am Häkchen noch "
                "eine Speichern-Schaltfläche). Diagnose herunterladen und Parser anpassen."
            )

        for i in changes:
            on = want(i)
            payload = dict(page.fields)
            payload["__EVENTTARGET"] = ""
            payload["__EVENTARGUMENT"] = ""
            # Häkchen dieser Karte im aktuellen Formularzustand neu suchen (Namen können sich ändern)
            cur = next(
                (c for c in page.items if c.day == i.day and c.group == i.group and c.name == i.name),
                i,
            )
            if not cur.checkbox:
                raise MensaOrderError("Häkchenfeld nach dem letzten Schritt nicht mehr gefunden")
            if on:
                payload[cur.checkbox] = cur.checkbox_value
            else:
                payload.pop(cur.checkbox, None)
            if cur.quantity_field:
                payload[cur.quantity_field] = "1" if on else "0"
            if cur.checkbox_postback:
                payload["__EVENTTARGET"] = cur.checkbox_postback
                html = await self._post_menu(payload)
                log["steps"].append({"step": "postback", "on": on, "group": cur.group})
                if is_login_page(html):
                    raise MensaConnectionError("Sitzung beim Bestellen verloren")
                page = parse_menu_page(html)
            else:
                # Ohne Sofort-Speichern nur den Formularzustand merken, gespeichert wird unten
                page.fields = payload
                log["steps"].append({"step": "checkbox", "on": on, "group": cur.group})

        if page.save_control is not None and (
            not uses_postback or any(i.ordered != want(i) for i in page.items if i.day == day)
        ):
            kind, name, value = page.save_control
            payload = dict(page.fields)
            payload["__EVENTARGUMENT"] = ""
            if kind == "postback":
                payload["__EVENTTARGET"] = name
                payload["__EVENTARGUMENT"] = value
            else:
                payload["__EVENTTARGET"] = ""
                payload[name] = value
            html = await self._post_menu(payload)
            log["steps"].append({"step": "save", "kind": kind})
            if is_login_page(html):
                raise MensaConnectionError("Sitzung beim Speichern verloren")

        # Prüfen: Woche frisch laden und Stand vergleichen
        check, _ = await self._open_week(week)
        now = [i for i in check.items if i.day == day]
        got = [i for i in now if i.ordered]
        ok = (not got) if cancel else (len(got) == 1 and want(got[0]))
        log["result"] = "ok" if ok else "nicht übernommen"
        log["ordered_after"] = [i.group for i in got]
        if not ok:
            raise MensaOrderError(
                "Das Portal hat die Änderung nicht übernommen (Stand danach: "
                + (", ".join(i.group for i in got) or "nichts bestellt")
                + "). Bitte im Portal prüfen und die Diagnose herunterladen."
            )
        return got[0] if got else None
