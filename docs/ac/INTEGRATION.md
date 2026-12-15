# ClimatIQ für Home Assistant · 0.2.0

Entwicklungsstand für eine getrennte Testinstanz. Die Einrichtung schaltet keine Geräte. Die App liefert die Komfortbewertung und auf Wunsch eine Heizvorschau. Mit der Raumkarte kannst du eine Empfindung melden, den Gerätesollwert ändern oder eine Handpause beim verbundenen Regler beenden. Die letzten beiden Funktionen können die Heizung beeinflussen.

## Installation in einer Testumgebung

1. **Backend** auf Home Assistant OS: aus `climatiq-app.zip` den Ordner `climatiq` vollständig in das Verzeichnis für lokale Apps kopieren. Die App-Liste aktualisieren, ClimatIQ installieren und starten. Alternativ ein eigenes App-Repository mit dem gesamten Archivinhalt einschließlich `repository.yaml` verwenden. Der Quellordner `app/` allein enthält nicht das gemeinsam genutzte Abtaumodell.
2. **Integration** aus `climatiq-integration.zip` installieren. Den Ordner `custom_components/climatiq` in das Konfigurationsverzeichnis kopieren. Home Assistant neu starten. Es gibt noch keinen Marketplace-Eintrag.
3. Unter **Einstellungen → Geräte & Dienste → Integration hinzufügen** ClimatIQ wählen. Bei genau einer installierten ClimatIQ-App schlägt der Assistent die interne URL vor. Der Nutzer bestätigt sie. Ohne Supervisor oder bei mehreren Treffern die Adresse des eigenen Backends angeben. Der Assistent prüft Erreichbarkeit und API-Version. Er installiert oder startet keine App.
4. Pro Außengerät einen Eintrag anlegen. Bei Single-Split ein Innengerät wählen, bei Multi-Split alle angeschlossenen Innengeräte gemeinsam auswählen. Für weitere unabhängige Anlagen die Integration erneut hinzufügen. Ein Innengerät kann nur einer Anlage gehören. Die Auswahl der gemeinsamen Außeneinheit muss der Betreiber prüfen. Außenfühler für Temperatur und relative Feuchte sind optional.
5. Je Innengerät Komfortgrenzen in °C angeben. Einen eindeutigen Temperaturfühler im selben HA-Bereich schlägt der Assistent vor. Bei mehreren Kandidaten selbst auswählen. Ohne separaten Fühler gilt die vom Innengerät gemeldete Temperatur, die vom Raumkomfort abweichen kann. Ist ein konfigurierter Sensor nicht verfügbar, bleibt der Wert unbekannt. Die App erhält nur Messwerte und Grenzen, keine Namen oder Entitäts-IDs.

## Karten und Dashboard

Nach der Einrichtung die Oberfläche neu laden. Die Integration lädt das Kartenmodul selbst. Kein zusätzlicher Eintrag unter Ressourcen erforderlich.

Für ein **neues leeres** Dashboard folgende Vorlage im Rohkonfigurationseditor einsetzen. Keine bestehende Dashboard-Konfiguration überschreiben. Die Strategie erzeugt eine Ansicht je Anlage mit einer gemeinsamen Anlagenkarte für Außenwerte und Abtauschätzung sowie einer Raumkarte je Innengerät. Nach Änderungen neu laden.

```yaml
strategy:
  type: custom:climatiq
```

Alternativ eine einzelne Karte mit der tatsächlichen ID des von ClimatIQ angelegten Komfortsensors einfügen:

```yaml
type: custom:climatiq-card
entity: sensor.meine_anlage_climatiq_wohnzimmer_comfort
```

Für eine einzelne Anlagenkarte stattdessen `type: custom:climatiq-system-card` verwenden. Als `entity` genügt ein Komfortsensor dieser Anlage.

**Wie fühlt es sich an?** Über „Zu kühl“, „Zu warm“, „Angenehm“, „Zu laut“ und „Zugluft“ speichert Home Assistant pro Anlage die letzten 500 Rückmeldungen lokal. Die Einträge enthalten die Gerätekennung, Ortszeit mit UTC-Versatz, Raumtemperatur und Komfortgrenzen. Es erfolgt weder ein Stellbefehl noch eine automatische Änderung der Vorlieben. Beim Entfernen des gesamten Integrationseintrags löscht ClimatIQ diesen Verlauf. Home Assistant kann eigene Protokolle unabhängig davon aufbewahren.

**Gerätesollwert.** Plus und Minus bedienen die bestehende Climate-Entität bei bekanntem Raster, Einzeltemperatur und aktivem Heiz- oder Kühlmodus. Eine solche Änderung kann als Handeingriff die Automatik pausieren. Ohne gemeldete Schrittweite den nativen Dialog über **Gerätedetails** verwenden. Im Test zuerst simulierte Geräte verwenden.

**Heizvorschau.** Die optionale Vorschau berechnet pro Abruf einen einzelnen Schritt des Raumreglers. Als Ziel dient die Mitte des Komfortbereichs. Sie nutzt aktuelle Messungen, Gerätegrenzen und das gemeldete Raster. Bei Kühlung oder unklarem Betriebsmodus eines Innengeräts wird die Heizvorschau der ganzen Anlage gesperrt. Die Vorschau schaltet nichts, hat keinen dauerhaften Lernstand und kann vom laufenden Regler mit Zeitplan, bestätigten Stellschritten und individuellen Grenzen abweichen.

Die Abtauschätzung bezieht sich auf ein gemeinsames Außengerät. Sie kann auf mehreren Karten erscheinen und darf nicht addiert werden. Ohne Temperatur keine Schätzung, ohne Feuchtemessung konservative Annahme. Der Ansatz berücksichtigt keine tatsächliche Verdichterlaufzeit. `show_defrost: false` blendet den Hinweis aus.

## Optionale Rückgabe an die Automatik

Voraussetzung ist ein vorhandener, kompatibler Planer mit signierten Heizplänen und genau einem AppDaemon-Ausführer je Anlage. Der Planer ist kein Bestandteil der Pakete. Ohne diese Anbindung bleibt „Nicht verbunden“ korrekt. Die Rückmeldungen funktionieren unabhängig davon.

1. Konfiguration, Ausführer, Raumregler und Zustandsdatei sichern. Zuerst getrennt mit Testgeräten prüfen. Niemals einen zweiten Ausführer für dieselben Geräte starten. Bei mehreren Anlagen eigene IDs für Status, Modus und Szene sowie getrennte Zustandsdateien und Protokolle verwenden.
2. Beide Python-Dateien aus `climatiq-executor.zip` gemeinsam verwenden. Unter `heads` müssen alle vom Plan abgedeckten Geräte explizit konfiguriert sein. Je Gerät `comfort_sensor` auf die tatsächliche ClimatIQ-Sensor-ID setzen. Beispiel für einen Ausschnitt aus einem bereits eingerichteten Ausführer:

```yaml
status_entity: sensor.controller_a
heads:
  zone_1:
    climate: climate.indoor_a
    sensor: sensor.room_a
    comfort_sensor: sensor.system_a_climatiq_indoor_a_comfort
```

3. Bestehende Sonderfunktionen explizit zuordnen. `tv_head: true` gilt für höchstens ein Gerät mit Fernseher-Lüftergrenze, `strong_warm_anchor: true` für die bisherige stärkere Warmkorrektur und `legacy_night: true` für ältere Nachtpläne. Gerätebereich und Schrittweite prüfen. Dieser Ausführer unterstützt Heizbetrieb in °C mit 0,5- oder 1-Grad-Raster und dem bisherigen Lüfterprofil. Bei fehlender Schrittweite ist ein ausdrücklich eingestelltes, geprüftes `setpoint_step` erforderlich. Ein engeres reales Raster hat Vorrang vor den angezeigten Möglichkeiten des Geräts. Unpassende Befehle blockiert der Ausführer.
4. Unter **Neu konfigurieren** den zugehörigen Statussensor auswählen. Nach einer Umbenennung beide Seiten prüfen. Bei einer Handpause zeigt die Karte das Ende an. „Zurück zur Automatik“ gibt nur diese Pause frei. Geräteschutz, andere Geräte und neuere Eingriffe bleiben erhalten. Die Aktion erfolgt nur bei gültigem aktivem Plan außerhalb der Wartung. Die Bestätigung bedeutet, dass der Ausführer die Pause dauerhaft aufgehoben hat. Der nächste reguläre Durchlauf berechnet den Stellbedarf. Es findet kein erzwungenes Aus- und Einschalten statt.

Bei fehlender Bestätigung nach zehn Sekunden den aktualisierten Status prüfen. Eine verlorene Antwort kann auch nach erfolgreicher Speicherung auftreten. Bei „Zum Schutz ausgeschlossen“ bleibt die Schutzfrist aktiv. Zum Rückbau die Kopplung im Assistenten lösen und den vorherigen Ausführer mit passender Konfiguration und Zustand wiederherstellen. Das Entfernen der Integration stoppt einen externen Regler nicht.

## Betrieb und Entfernen

Alle 30 Sekunden erfolgt eine Bewertung je Anlage. Bei einem Ausfall wird der Komfortsensor nicht verfügbar. Nach wiederhergestellter Verbindung aktualisiert sich der Zustand. Unter **Neu konfigurieren** zusätzliche Geräte auswählen. Im Raumdialog lassen sich Geräte entfernen, nach Umbenennung neu zuordnen und Fühler und Grenzen ändern. Bestehende Sensor-IDs bleiben erhalten. Neue oder entfernte Geräte müssen auch im separaten Planer und Ausführer berücksichtigt werden.

Zum Entfernen Karten bzw. Testdashboard löschen, Integrationseinträge entfernen und danach die App stoppen. Bei manueller Installation den Ordner der Integration entfernen und Home Assistant neu starten. Bereits gesendete manuelle Sollwerte werden dadurch nicht zurückgestellt.

Für andere Systeme lässt sich das Backend im entpackten App-Ordner mit Python 3.13 über `python3 server.py` ausführen. Es lauscht auf allen Interfaces an Port 8099 und hat keine Anmeldung. Nur in einem isolierten, vertrauenswürdigen Netz betreiben. Für das JSON-Format siehe `DOCS.md` der App.
