# ClimatIQ – lokale Berechnung

Die App berechnet den Komfortstatus, eine optionale Heizvorschau und Abtauungen je Verdichterlaufstunde. Sie steuert keine Geräte und speichert keine Messreihen. Sie braucht weder einen Home-Assistant-Token noch Zugang zum Supervisor.

## Einrichten

1. Die App starten. Es muss kein Port im Heimnetz freigegeben werden.
2. Die ClimatIQ-Integration installieren. Unter **Einstellungen → Geräte & Dienste → Integration hinzufügen** nach ClimatIQ suchen.
3. Pro Außengerät eine Anlage mit den zugehörigen Innengeräten anlegen. Die interne Adresse einer einzelnen installierten App wird vorgeschlagen. Bei manueller Angabe den App-Hostnamen und Port 8099 verwenden, z. B. `http://local-climatiq:8099` für die lokale Installation.
4. Zum Entfernen erst die Konfigurationseinträge der Integration und danach die App entfernen.

Die HTTP-Schnittstelle ist für ein vertrauenswürdiges internes Netz gedacht. Sie hat keine Anmeldung. Nicht ins Internet weiterleiten. Andere Apps im internen Netz können sie erreichen.

## Schnittstelle v1

`POST /v1/preview` berechnet einen einzelnen Regelschritt pro Innengerät. Das Beispiel zeigt einen Messwert von 20,5 °C vor 300 Sekunden und 20,4 °C jetzt. Die Antwort enthält `units` in derselben Reihenfolge mit `reason` und dem vorgeschlagenen Gerätesollwert `setpoint_c` oder `null`. Der Modus `other` sperrt Heizvorschläge der gesamten Anlage. Der Dienst übernimmt keine Bestätigung oder Zustandsfortschreibung aus früheren Berechnungen.

```json
{"outdoor_c":4,"units":[{"mode":"heat","min_c":21,"max_c":23,"setpoint_c":22,"device_min_c":16,"device_max_c":30,"step_c":0.5,"samples":[[300,20.5],[0,20.4]]}]}
```

`GET /v1/health` meldet Dienst und API-Version. `POST /v1/assess` erwartet JSON mit Temperatur in °C, relativer Außenfeuchte in Prozent und einem Eintrag je Innengerät. Fehlende Messwerte als `null` senden.

```json
{"outdoor_c":3,"humidity_pct":90,"units":[{"room_c":21,"min_c":20,"max_c":22}]}
```

Antwort in derselben Reihenfolge:

```json
{"comfort":["within"],"defrost_per_hour":0.145}
```

`below`, `within` und `above` vergleichen ausschließlich die gemessene Temperatur mit den Grenzen. Bei fehlender Raumtemperatur lautet der Zustand `unknown`. Die Abtaurate gilt einmal für die Anlage im Heizbetrieb. Ohne Außentemperatur ist sie unbekannt, ohne Außenfeuchte nimmt das Modell konservativ Sättigung an. Kein Zeitpunkt, kein sicheres Erkennen eines Abtauvorgangs und keine gerätespezifische Kalibrierung.
