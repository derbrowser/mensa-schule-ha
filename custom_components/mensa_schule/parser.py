"""Parser für das WebMenü-Portal (ASP.NET WebForms). Reine Python-Logik ohne Home Assistant.

Jedes Gericht ist eine Karte `li.card.item`. Sie trägt
- Klassen `ordered`/`notordered` und `fristok`/`fristexpired` (Bestellfrist),
- ein Häkchen-Kästchen (angehakt = bestellt),
- das Attribut `data-ntc-billoffare-element` mit Base64-JSON (Datum, Preis,
  QuantityOrdered, Beschreibung, Menügruppe, UserBalance).
Das JSON wird bevorzugt, die sichtbaren Texte dienen als Rückfall.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup

AMOUNT_RE = re.compile(r"(?P<sign>[-−–])?\s*(?P<num>\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})")
DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
POSTBACK_RE = re.compile(r"__doPostBack\(\\?'([^'\\]*)\\?'\s*,\s*\\?'([^'\\]*)")
LOGIN_TARGET_FALLBACK = "ctl00$MainContent$btnlogin"
# Schaltfläche, mit der das Portal Bestellungen speichert (Text, Wert, ID oder Titel)
SAVE_RE = re.compile(
    r"speicher|bestell|übernehm|uebernehm|absend|abschick|bestätig|bestaetig|save|submit|order|confirm",
    re.I,
)
NOT_SAVE_RE = re.compile(
    r"login|logout|abmeld|anmeld|week|woche|prev|next|datum|date|druck|print|passw|profil|konto|hilfe|help|lang",
    re.I,
)


@dataclass
class MealItem:
    """Ein Gericht an einem Tag."""

    day: date
    group: str  # z. B. "Menü 1"
    name: str
    price: float | None = None
    ordered: bool = False
    orderable: bool = False  # Bestellfrist noch offen
    # Formularfelder der Karte (nur zum Bestellen/Abbestellen, nicht für Sensoren)
    checkbox: str | None = field(default=None, repr=False, compare=False)
    checkbox_value: str = field(default="on", repr=False, compare=False)
    checkbox_disabled: bool = field(default=False, repr=False, compare=False)
    checkbox_postback: str | None = field(default=None, repr=False, compare=False)
    quantity_field: str | None = field(default=None, repr=False, compare=False)


@dataclass
class Transaction:
    """Eine Buchung der Kontenbewegung (ohne Benutzernamen)."""

    time: datetime | None
    value_date: date | None
    description: str
    amount: float | None
    kind: str  # order | cancel | kiosk | topup | other
    meal_date: date | None = None
    group: str | None = None
    name: str | None = None


@dataclass
class BalancePage:
    """Seite Kontenbewegung: Buchungen und das Filterformular (Von/Bis)."""

    transactions: list[Transaction] = field(default_factory=list)
    balance: float | None = None
    fields: dict[str, str] = field(default_factory=dict)
    from_field: str | None = None
    to_field: str | None = None
    filter_target: str | None = None  # __EVENTTARGET der Schaltfläche "Filtern"
    has_table: bool = False


@dataclass
class MenuPage:
    """Eine Seite des Speiseplans (eine Woche)."""

    items: list[MealItem] = field(default_factory=list)
    balance: float | None = None
    account: str | None = None
    next_target: str | None = None  # __EVENTTARGET für ">>" (Rückfall)
    fields: dict[str, str] = field(default_factory=dict)  # wie ein Browser abgeschicktes Formular
    date_field: str | None = None  # Name des Datumsfelds (Wochenwahl)
    week_start: date | None = None  # dort eingetragenes Datum
    # Speichern-Schaltfläche: ("submit", Name, Wert) oder ("postback", __EVENTTARGET, __EVENTARGUMENT)
    save_control: tuple[str, str, str] | None = None


def parse_amount(text: str) -> float | None:
    """'27,25 €' -> 27.25."""
    m = AMOUNT_RE.search(text or "")
    if not m:
        return None
    value = float(m.group("num").replace(".", "").replace(",", "."))
    return -value if m.group("sign") else value


def parse_date(text: str) -> date | None:
    m = DATE_RE.search(text or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def is_login_page(html: str) -> bool:
    return BeautifulSoup(html, "html.parser").select_one("input[type=password]") is not None


def _hidden_fields(form) -> dict[str, str]:
    return {
        i["name"]: i.get("value", "")
        for i in form.select("input[type=hidden][name]")
    }


def _form_fields(form) -> dict[str, str]:
    """Felder so, wie ein Browser sie absenden würde (ohne Passwort, Schaltflächen, deaktivierte)."""
    out: dict[str, str] = {}
    for i in form.select("input[name]"):
        t = (i.get("type") or "text").lower()
        if i.has_attr("disabled") or t in ("password", "button", "submit", "image", "reset", "file"):
            continue
        if t in ("checkbox", "radio"):
            if i.has_attr("checked"):
                out[i["name"]] = i.get("value", "on")
            continue
        out[i["name"]] = i.get("value", "")
    return out


def parse_login_form(html: str, page_url: str) -> tuple[str, dict[str, str], str, str, str]:
    """Rückgabe: (Ziel-URL, versteckte Felder, Feld Benutzer, Feld Passwort, __EVENTTARGET)."""
    soup = BeautifulSoup(html, "html.parser")
    pw = soup.select_one("input[type=password]")
    if pw is None:
        raise ValueError("Kein Passwortfeld gefunden")
    form = pw.find_parent("form")
    if form is None:
        raise ValueError("Passwortfeld liegt in keinem <form>")
    user = form.select_one("input[type=text][name], input[type=email][name]")
    if user is None:
        raise ValueError("Kein Benutzerfeld gefunden")
    target = LOGIN_TARGET_FALLBACK
    for a in form.select("a[href]"):
        m = POSTBACK_RE.search(a["href"])
        if m and "login" in m.group(1).lower():
            target = m.group(1)
            break
    action = urljoin(page_url, form.get("action") or page_url)
    return action, _hidden_fields(form), user["name"], pw["name"], target


def _decode_element(card) -> dict:
    raw = card.get("data-ntc-billoffare-element")
    if not raw:
        return {}
    try:
        return json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}


def _text(node) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ")).strip() if node else ""


def _parse_card(card) -> MealItem | None:
    data = _decode_element(card)
    classes = set(card.get("class", []))

    day: date | None = None
    if data.get("BillofFareDate"):
        try:
            day = datetime.fromisoformat(data["BillofFareDate"]).date()
        except ValueError:
            day = None
    if day is None:
        day = parse_date(_text(card.select_one(".billoffaredate .date")))
    if day is None:
        return None

    group = data.get("BillofFareDayGroupDescription") or _text(
        card.select_one(".billoffaredaygroup")
    )
    name = data.get("BillofFareItemDesc") or _text(card.select_one(".billoffaretext"))
    price = data.get("Price")
    if price is None:
        price = parse_amount(_text(card.select_one(".price")))

    checkbox = card.select_one("input[type=checkbox][name]") or card.select_one(
        "input[type=checkbox]"
    )
    if "QuantityOrdered" in data:
        ordered = float(data["QuantityOrdered"] or 0) > 0
    elif checkbox is not None:
        ordered = checkbox.has_attr("checked")
    else:
        ordered = "ordered" in classes and "notordered" not in classes

    item = MealItem(
        day=day,
        group=group,
        name=name,
        price=float(price) if price is not None else None,
        ordered=ordered,
        orderable="fristok" in classes,
    )
    if checkbox is not None and checkbox.get("name"):
        item.checkbox = checkbox["name"]
        item.checkbox_value = checkbox.get("value", "on")
        item.checkbox_disabled = checkbox.has_attr("disabled")
        js = " ".join(checkbox.get(a, "") for a in ("onclick", "onchange"))
        if m := POSTBACK_RE.search(js):
            item.checkbox_postback = m.group(1)
    qty = card.select_one(
        "input[type=number][name], input[type=text][name*=uant i], input[type=text][name*=enge i], "
        "select[name*=uant i], select[name*=enge i]"
    )
    if qty is not None:
        item.quantity_field = qty["name"]
    return item


def _control_text(el) -> str:
    return " ".join(
        str(x)
        for x in (
            el.get("value", ""),
            el.get("title", ""),
            el.get("id", ""),
            el.get("name", ""),
            el.get("aria-label", ""),
            _text(el),
        )
        if x
    )


def find_save_control(form) -> tuple[str, str, str] | None:
    """Schaltfläche zum Speichern der Bestellung suchen (beste Übereinstimmung zuerst).

    Rückgabe: ("submit", Name, Wert) für echte Formular-Schaltflächen oder
    ("postback", __EVENTTARGET, __EVENTARGUMENT) für ASP.NET-Links.
    """
    if form is None:
        return None
    found: list[tuple[int, tuple[str, str, str]]] = []
    for el in form.select(
        "input[type=submit][name], input[type=image][name], input[type=button], button, a[href], [onclick]"
    ):
        if el.has_attr("disabled") or el.find_parent("li", class_="item") is not None:
            continue
        text = _control_text(el)
        if not SAVE_RE.search(text) or NOT_SAVE_RE.search(text):
            continue
        score = 2 if re.search(r"speicher|save|bestätig|bestaetig|confirm", text, re.I) else 1
        js = " ".join(el.get(a, "") for a in ("href", "onclick"))
        if m := POSTBACK_RE.search(js):
            found.append((score, ("postback", m.group(1), m.group(2))))
        elif el.name in ("input", "button") and el.get("name") and (
            (el.get("type") or "submit").lower() in ("submit", "image")
        ):
            found.append((score, ("submit", el["name"], el.get("value", ""))))
    if not found:
        return None
    found.sort(key=lambda f: -f[0])
    return found[0][1]


def parse_menu_page(html: str) -> MenuPage:
    """Speiseplan-Seite -> Gerichte, Guthaben, Konto-ID, Ziel der Schaltfläche '>>'."""
    soup = BeautifulSoup(html, "html.parser")
    page = MenuPage()

    for card in soup.select("li.card.item"):
        if item := _parse_card(card):
            page.items.append(item)

    # Guthaben: erst Kopfzeile, sonst JSON einer Karte
    bal = soup.select_one(".user-current-balance")
    page.balance = parse_amount(_text(bal)) if bal else None
    if page.balance is None:
        for card in soup.select("li.card.item"):
            ub = _decode_element(card).get("UserBalance")
            if ub is not None:
                page.balance = float(ub)
                break

    acc = soup.select_one(".wmid .original")
    page.account = _text(acc) or None

    nxt = soup.select_one("a.week-next[href]")
    if nxt and (m := POSTBACK_RE.search(nxt["href"])):
        page.next_target = m.group(1)

    form = soup.select_one("form")
    if form is not None:
        page.fields = _form_fields(form)
        page.save_control = find_save_control(form)
    dt = soup.select_one("input.datepicker[name]")
    if dt is not None:
        page.date_field = dt["name"]
        page.week_start = parse_date(dt.get("value", ""))
    return page


AJAX_RE = re.compile(
    r"[\w./-]+\.(?:asmx|ashx|svc)(?:/\w+)?|PageMethods\.\w+|\$\.(?:ajax|post)|fetch\(|XMLHttpRequest",
    re.I,
)


def order_hints(html: str) -> dict:
    """Für Diagnose: woran das Portal Bestellungen speichert (ohne persönliche Daten)."""
    soup = BeautifulSoup(html, "html.parser")
    card = soup.select_one("li.card.item")
    cb = card.select_one("input[type=checkbox]") if card is not None else None
    scripts = " ".join(s.get_text(" ") for s in soup.find_all("script") if not s.get("src"))
    return {
        "checkbox": {
            k: (cb.get(k, "")[:200] if cb is not None else None)
            for k in ("name", "value", "onclick", "onchange", "class", "disabled")
        },
        "card_inputs": [
            f"{i.name}[{i.get('type', '')}] {i.get('name', '')}"
            for i in (card.select("input, select, button, a") if card is not None else [])
        ][:20],
        "save_control": list(find_save_control(soup.select_one("form")) or []),
        "script_src": [s["src"] for s in soup.find_all("script", src=True)][:30],
        "ajax": sorted(set(AJAX_RE.findall(scripts)))[:30],
    }


def page_summary(html: str) -> list[str]:
    """Für Diagnose: sichtbarer Text ohne Namen-Details (grob)."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    for sel in (".username", ".wmid", ".orderperson"):
        for el in soup.select(sel):
            el.decompose()
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in soup.get_text("\n").splitlines()]
    return [ln for ln in lines if ln][:200]


# ---------------------------------------------------------------- Kontenbewegung

MEAL_DESC_RE = re.compile(r"^\[(\d{1,2}\.\d{1,2}\.\d{4})\]\s*([^:]*?)\s*:\s*(.*)$")
TIME_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")


def classify(description: str, amount: float | None) -> tuple[str, date | None, str | None, str | None]:
    """Art der Buchung aus Text und Vorzeichen: Bestellung, Storno, Pausenverkauf, Aufladung."""
    m = MEAL_DESC_RE.match(description)
    if m:
        meal_date, group, name = parse_date(m.group(1)), m.group(2).strip(), m.group(3).strip()
        if not group:  # "[11.12.2026] : Pausenverkauf 2" = Kauf am Kiosk/Handelsware
            return "kiosk", meal_date, None, name
        if amount is not None and amount > 0:
            return "cancel", meal_date, group, name
        return "order", meal_date, group, name
    if amount is not None and amount > 0:
        return "topup", None, None, None
    return "other", None, None, None


def _row_time(cell) -> datetime | None:
    if cell is None:
        return None
    d = parse_date(_text(cell.select_one(".date") or cell))
    if d is None:
        return None
    t = TIME_RE.search(_text(cell.select_one(".time") or cell))
    if not t:
        return datetime(d.year, d.month, d.day)
    return datetime(d.year, d.month, d.day, int(t.group(1)), int(t.group(2)), int(t.group(3) or 0))


def parse_balance_page(html: str) -> BalancePage:
    """Seite balance.aspx -> Buchungen (neueste zuerst), Guthaben und Filterformular."""
    soup = BeautifulSoup(html, "html.parser")
    page = BalancePage()
    table = soup.select_one("table#Transactions") or soup.select_one("table.Transactions")
    if table is not None:
        page.has_table = True
        for tr in table.select("tr"):
            classes = tr.get("class") or []
            if not any(c.startswith("itm") for c in classes):
                continue  # Kopf- und Summenzeile
            desc_cell = tr.select_one("td.menudesc")
            price = tr.select_one("td.price .sumPrice") or tr.select_one("td.price")
            description = _text(desc_cell)
            amount = parse_amount(_text(price))
            kind, meal_date, group, name = classify(description, amount)
            vd = tr.select_one("td.valuedate")
            page.transactions.append(
                Transaction(
                    time=_row_time(tr.select_one("td.transactiondate")),
                    value_date=parse_date(_text(vd)) if vd is not None else None,
                    description=description,
                    amount=amount,
                    kind=kind,
                    meal_date=meal_date,
                    group=group,
                    name=name,
                )
            )
    page.transactions.sort(key=lambda t: t.time or datetime.min, reverse=True)

    acc = soup.select_one("table#Accounts tfoot td:nth-of-type(2)") or soup.select_one(".resBalance")
    page.balance = parse_amount(_text(acc)) if acc is not None else None

    form = soup.select_one("form")
    if form is not None:
        page.fields = _form_fields(form)
        for a in form.select("a[href]"):
            m = POSTBACK_RE.search(a["href"])
            if m and re.search(r"filter|such|anzeig|aktualis", _text(a), re.I):
                page.filter_target = m.group(1)
                break
    f = soup.select_one("input[name$='txt_FromDate']")
    t = soup.select_one("input[name$='txt_ToDate']")
    if f is None or t is None:
        dps = soup.select("input.datepicker[name]")
        if len(dps) >= 2:
            f, t = dps[0], dps[1]
    page.from_field = f["name"] if f is not None else None
    page.to_field = t["name"] if t is not None else None
    return page
