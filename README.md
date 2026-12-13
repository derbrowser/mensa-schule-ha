# Mensa Schule für Home Assistant

Zeigt Guthaben, Speiseplan, Bestellstatus und Kontobewegungen des Schul-Essensportals **WebMenü** (Pöschl Catering, `poeschl-catering.webmenue.info`) in Home Assistant an. Es wird ein Gerät pro Konto angelegt. Ab Version 0.2.0 kann sie außerdem ein Essen pro Tag **bestellen und abbestellen** (experimentell, siehe unten).

> Inoffizielles, privates Projekt ohne Verbindung zu Pöschl Catering oder dem WebMenü-Anbieter. Die Integration meldet sich mit deinen eigenen Zugangsdaten an. Sie liest regelmäßig; bestellt oder abbestellt wird **nur, wenn du eine der beiden Aktionen ausdrücklich aufrufst**. Bestellungen werden mit dem Guthaben verrechnet. Bitte beachte die Nutzungsbedingungen des Portals. Nutzung auf eigene Verantwortung. Ändert sich das Seitenlayout, muss der Parser angepasst werden.

> **Hinweis zum Bestellen:** Bestellen und Abbestellen wurden am 13.12.2026 einmal gegen das echte Portal geprüft (ein Menü bestellt, Guthaben abgebucht, wieder abbestellt, Guthaben zurück). Nicht geprüft sind der Wechsel auf ein anderes Menü am selben Tag und das Verhalten nach Ablauf der Bestellfrist. Nach jeder Änderung lädt die Integration die Woche neu und meldet einen Fehler, wenn das Portal die Änderung nicht übernommen hat.

## Installation

1. Ordner `custom_components/mensa_schule` nach `/config/custom_components/mensa_schule` kopieren (oder in HACS als benutzerdefiniertes Repository hinzufügen).
2. Home Assistant neu starten.
3. Einstellungen → Geräte & Dienste → Integration hinzufügen → **Mensa Schule**.
4. Benutzername und Passwort des WebMenü-Portals eingeben.

Die Daten werden stündlich abgerufen: von Montag bis Freitag die aktuelle und die folgende Woche (sobald das Portal sie veröffentlicht), ab Samstag die Folgewoche. Verstrichene Tage werden verworfen. Die Woche wird gezielt über die Datumsauswahl des Portals angesteuert, unabhängig davon, welche Woche das Portal zuerst anzeigt. Um Mitternacht werden "heute" und "morgen" neu berechnet.

## Entitäten

Die Entitäts-IDs richten sich nach der Sprache deiner Installation, auf Deutsch z. B. `sensor.mensa_schule_guthaben`.

| Entität | Inhalt |
|---|---|
| Guthaben | aktuelles Guthaben in EUR |
| Essen heute / Essen morgen | bestelltes Gericht, sonst "nicht bestellt" oder "kein Angebot" (Attribute: `offer`, `ordered_meals`, `orderable`, `has_offer`) |
| Heute bestellt / Morgen bestellt | Binärsensor, an wenn für den Tag etwas bestellt ist (Attribute `has_offer`, `orderable`, `meals`) |
| Nächste Bestellung | Datum der nächsten bestellten Mahlzeit |
| Nächster unbestellter Tag | nächster Tag mit Angebot, an dem noch bestellt werden kann und noch nichts bestellt ist (Attribut `open_days`) |
| Speiseplan | Zustand = Zahl der Tage mit Angebot im geladenen Zeitraum (höchstens die nächsten 7 Tage); Attribut `days` mit allen Gerichten, Preisen und Bestellstatus |
| Letzte Kontobewegung | Betrag der jüngsten Buchung in EUR (negativ = Abbuchung); Attribute `time`, `kind` (`order` Bestellung, `cancel` Storno, `kiosk` Pausenverkauf, `topup` Aufladung, `other`), `description`, `meal_date`, `group`, `name`, `count` und `transactions` (bis zu 40 Buchungen der letzten 90 Tage, neueste zuerst; wird nicht in der Datenbank gespeichert) |
| Letzte Aufladung | Datum (Wertstellung) der letzten Überweisung in den letzten 90 Tagen; Attribut `amount` |
| Ausgaben diesen Monat | Abbuchungen im laufenden Monat abzüglich Stornos, in EUR; Attribute `meals`, `meals_count`, `kiosk` (Pausenverkauf), `kiosk_count`, `topups` |

Die Kontobewegungen stammen von der Portalseite „Kontenbewegung“ (ab Version 0.3.0). Benutzernamen aus der Tabelle werden nicht übernommen. Ist die Seite einmal nicht lesbar, bleiben Guthaben und Speiseplan davon unberührt und die drei Sensoren zeigen den letzten gelesenen Stand.

## Aktionen: Essen bestellen und abbestellen (experimentell)

| Aktion | Felder | Wirkung |
|---|---|---|
| `mensa_schule.order_meal` (Essen bestellen) | `date`, optional `menu` (z. B. `Menü 1` oder `1`; leer, wenn es nur ein Angebot gibt) | bestellt für den Tag genau ein Menü, Menge 1; ein anderes Menü desselben Tages wird dabei abbestellt |
| `mensa_schule.cancel_meal` (Essen abbestellen) | `date` | bestellt alles für den Tag ab |

Beide Aktionen
- arbeiten nur, solange die Bestellfrist des Portals offen ist (sonst Fehlermeldung),
- bestellen vor dem Bestellen erst ab, damit nie zwei Menüs am selben Tag gebucht sind,
- laden danach die Woche neu und prüfen, ob das Portal die Änderung übernommen hat; wenn nicht, gibt es eine Fehlermeldung,
- liefern auf Wunsch eine Antwort (`date`, `ordered`, `menu`, `meal`) und aktualisieren danach alle Sensoren.

Erkennt die Integration nicht, wie das Portal speichert (weder Sofort-Speichern am Häkchen noch eine Speichern-Schaltfläche), bricht sie ohne Änderung ab. Der Diagnose-Download enthält dann unter `last_order` die Schritte und Hinweise zum Aufbau der Seite, mit denen sich der Parser anpassen lässt.

```yaml
action: mensa_schule.order_meal
data:
  date: "2026-12-14"
  menu: "Menü 1"
```

```yaml
action: mensa_schule.cancel_meal
data:
  date: "2026-12-14"
```

"Bestellbar" (`orderable`) bedeutet: Die Bestellfrist des Portals ist für dieses Gericht noch nicht abgelaufen.

## Beispiel: Speiseplan als Dashboard-Karte

```yaml
type: markdown
title: Mensa
content: >
  {% for d in state_attr('sensor.mensa_schule_speiseplan', 'days') or [] %}
  **{{ d.weekday }}, {{ d.date[8:10] }}.{{ d.date[5:7] }}.**
  {% if d.ordered %}✅ {% for m in d.meals if m.ordered %}{{ m.name }}{% endfor %}
  {% else %}⬜ nicht bestellt{% if d.orderable %} (noch bestellbar){% endif %}{% endif %}

  {% else %}
  Kein Speiseplan in den nächsten 7 Tagen
  {% endfor %}
```

## Beispiel: Erinnerung, wenn morgen nichts bestellt ist

```yaml
alias: Mensa Bestellung erinnern
triggers:
  - trigger: time
    at: "18:00:00"
conditions:
  - condition: state
    entity_id: binary_sensor.mensa_schule_morgen_bestellt
    state: "off"
  - condition: template
    value_template: >
      {{ state_attr('binary_sensor.mensa_schule_morgen_bestellt', 'has_offer')
         and state_attr('binary_sensor.mensa_schule_morgen_bestellt', 'orderable') }}
actions:
  - action: notify.notify
    data:
      message: "Mensa: Für morgen ist noch nichts bestellt."
```

## Wenn etwas nicht klappt

- **"Login-Formular nicht lesbar" / "nicht erreichbar":** Das Portal ist nicht erreichbar oder das Formular hat sich geändert.
- **"Keine Daten im Portal erkannt":** Auf der Integrationsseite → drei Punkte → **Diagnose herunterladen**. Die Datei enthält den erkannten Seitentext (ohne Benutzername und Konto-ID), die geparsten Gerichte und den Ablauf der letzten Bestellung (`last_order`).
- Debug-Log in `configuration.yaml`:
  ```yaml
  logger:
    logs:
      custom_components.mensa_schule: debug
  ```

## Bekannte Grenzen

- Die Uhrzeit der Bestellfrist wird nicht gelesen, nur ob sie noch offen ist.
- Bestellen und Abbestellen sind nur in Grundzügen geprüft (siehe Hinweis oben). Bestellt wird höchstens ein Menü pro Tag in Menge 1.
- Das Passwort liegt, wie bei allen Integrationen mit Login, im Klartext in `.storage/core.config_entries`.

## Lizenz

[MIT](LICENSE)
