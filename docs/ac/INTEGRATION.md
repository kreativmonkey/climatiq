# ClimatIQ für Home Assistant · Integration 0.13.0 · App 0.8.0

Die Einrichtung aktiviert zunächst nur die Komfortbewertung. Optional gibt es eine schaltfreie Heizvorschau und eine separat freizugebende Heizregelung. Die App berechnet und validiert Heizschritte. Ausschließlich die HA-Integration sendet Stellbefehle. Ein HA-Token wird nicht benötigt. Mit der Raumkarte kannst du außerdem eine Empfindung melden, den Gerätesollwert ändern oder eine Handpause beenden.

## Installation in einer Testumgebung

**Wechsel von der alten Geräteintegration** `ha-climatiq`. Beide Projekte belegen `custom_components/climatiq`. Vor der Installation die HA-Konfiguration und den alten Komponentenordner sichern, verwendete Entitäten prüfen und den alten Geräteeintrag deaktivieren. Den Eintrag für die Rückkehr behalten. Nach dem Neustart eine neue Anlage einrichten. Bestehende ClimatIQ-Anlagen mit Komfortsensoren können direkt aktualisiert werden.

1. **App** auf Home Assistant OS unter **Einstellungen → Apps → App installieren → ⋮ → Repositories** direkt `https://github.com/kreativmonkey/climatiq` hinzufügen, ClimatIQ installieren und starten. Version 0.3.0 enthält `repository.yaml` im Repository-Root. Die Installation erfolgt direkt aus dem Hauptbranch. [Repository hinzufügen](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fkreativmonkey%2Fclimatiq).
2. **Integration** im Marketplace als benutzerdefiniertes Repository `https://github.com/kreativmonkey/climatiq` mit Typ **Integration** hinzufügen und installieren. Danach Home Assistant neu starten. Alternativ `custom_components/climatiq` aus dem Repository vollständig nach `<config>/custom_components/climatiq` kopieren und Home Assistant neu starten. Ein ZIP-Archiv ist nicht erforderlich.
3. Unter **Einstellungen → Geräte & Dienste → Integration hinzufügen** ClimatIQ wählen. Bei genau einer installierten ClimatIQ-App schlägt der Assistent die interne URL vor. Der Nutzer bestätigt sie. Ohne Supervisor oder bei mehreren Treffern die Adresse des eigenen Backends angeben. Der Assistent prüft Erreichbarkeit und API-Version. Er installiert oder startet keine App.
4. Pro Außengerät einen Eintrag anlegen. Bei Single-Split ein Innengerät wählen, bei Multi-Split alle angeschlossenen Innengeräte gemeinsam auswählen. Für weitere unabhängige Anlagen die Integration erneut hinzufügen. Ein Innengerät kann nur einer Anlage gehören. Die Auswahl der gemeinsamen Außeneinheit muss der Betreiber prüfen. Außenfühler für Temperatur und relative Feuchte sind optional.
5. Je Innengerät Komfortgrenzen in °C angeben. Einen eindeutigen Temperaturfühler im selben HA-Bereich schlägt der Assistent vor. Bei mehreren Kandidaten selbst auswählen. Ohne separaten Fühler gilt die vom Innengerät gemeldete Temperatur, die vom Raumkomfort abweichen kann. Ist ein konfigurierter Sensor nicht verfügbar, bleibt der Wert unbekannt. Die App erhält nur Messwerte und Grenzen, keine Namen oder Entitäts-IDs.

## Karten und Dashboard

Nach der Einrichtung die Oberfläche neu laden. Die Integration lädt das Kartenmodul selbst. Im bearbeitbaren Dashboard **Karte hinzufügen** wählen und nach **ClimatIQ** suchen. Im visuellen Editor der Raumkarte den Raum auswählen, bei der Anlagenkarte die Anlage. Die Auswahl erkennt die zugehörigen Komfortsensoren auch nach einer Umbenennung. Bei der Anlagenkarte lassen sich Abtauschätzung und Stromkennzahlen einzeln ausblenden. Die Sprache folgt dem Home-Assistant-Profil. Der frühere YAML-Schlüssel `language` wird ignoriert.

**ClimatIQ · Flow** zeigt eine Anlage mit allen Innengeräten. Die Außentemperatur steht beim Außengerät zwischen aktueller Leistung und Tagesverbrauch. Fehlt der Messwert, erscheint ein Gedankenstrich. Im Abschnitts-Dashboard lässt sich die Höhe über **Karte bearbeiten → Layout** ändern. Die Verbindungen wachsen mit. Bei vielen Geräten lässt sich die Grafik seitlich verschieben. Das Außengerät öffnet die gemeinsame Auswertung. Ein Innengerät öffnet den gewohnten Raumdialog mit Rückmeldungen und Bedienung. Orange Punkte zeigen gemeldetes Heizen, blaue Punkte laufen beim Kühlen in Gegenrichtung. Die Betriebsart allein genügt nicht. Bei bestätigter Abtauung oder ruhendem Verdichter pausiert der Fluss. Die Anzeige veranschaulicht die Richtung. Sie misst keinen Wärmestrom pro Raum. Animationen sind abschaltbar und respektieren die Bewegungseinstellung des Betriebssystems.

Die Raumkarte zeigt Temperatur, Komfortstatus und die aktuelle Position im Komfortbereich. Antippen öffnet einen Dialog. Schließen per Kreuz, Escape oder Antippen des Hintergrunds. Nach erfolgreichem Versand einer Sollwertänderung lässt sich mit einem weiteren Tipp „Zu kühl“ bei Plus oder „Zu warm“ bei Minus bestätigen. Erst die Bestätigung speichert die Meldung. Lüfteränderungen werden nicht als Komfortwunsch interpretiert.

Für ein **neues leeres** Dashboard folgende Vorlage im Rohkonfigurationseditor einsetzen. Keine bestehende Dashboard-Konfiguration überschreiben. Die Strategie erzeugt eine Ansicht je Anlage mit einer gemeinsamen Anlagenkarte für Außenwerte und Abtauschätzung sowie einer Raumkarte je Innengerät. Nach Änderungen neu laden.

```yaml
strategy:
  type: custom:climatiq
```

Alternativ eine einzelne Karte mit der tatsächlichen ID des von ClimatIQ angelegten Komfortsensors einfügen.

```yaml
type: custom:climatiq-card
entity: sensor.meine_anlage_climatiq_wohnzimmer_comfort
```

Für eine einzelne Anlagenkarte stattdessen `type: custom:climatiq-system-card` verwenden. Als `entity` genügt ein Komfortsensor dieser Anlage.

**Wie fühlt es sich an?** Über „Zu kühl“, „Zu warm“, „Angenehm“, „Zu laut“ und „Zugluft“ speichert Home Assistant pro Anlage die letzten 500 Rückmeldungen lokal. Die Einträge enthalten die Gerätekennung, Ortszeit mit UTC-Versatz, Raumtemperatur und Komfortgrenzen. Es erfolgt weder ein Stellbefehl noch eine automatische Änderung der Vorlieben. Beim Entfernen des gesamten Integrationseintrags löscht ClimatIQ diesen Verlauf. Home Assistant kann eigene Protokolle unabhängig davon aufbewahren.

**Gerätesollwert.** Plus und Minus bedienen die bestehende Climate-Entität bei bekanntem Raster, Einzeltemperatur und aktivem Heiz- oder Kühlmodus. Eine solche Änderung kann als Handeingriff die Automatik pausieren. Ohne gemeldete Schrittweite den nativen Dialog über **Gerätedetails** verwenden. Im Test zuerst simulierte Geräte verwenden.

**Heizvorschau.** Die optionale Vorschau berechnet pro Abruf einen einzelnen Schritt des Raumreglers. Als Ziel dient die Mitte des Komfortbereichs. Sie nutzt aktuelle Messungen, Gerätegrenzen und das gemeldete Raster. Bei Kühlung oder unklarem Betriebsmodus eines Innengeräts wird die Heizvorschau der ganzen Anlage gesperrt. Die Vorschau schaltet nichts, hat keinen dauerhaften Lernstand und kann vom laufenden Regler mit Zeitplan, bestätigten Stellschritten und individuellen Grenzen abweichen.

Die kompakten Raumkarten öffnen per Antippen den Dialog. Sie brauchen keine zusätzliche Mushroom-Installation. Das Kartenmodul erhält bei jeder Inhaltsänderung eine neue Adresse. Bereits geöffnete Dashboards nach einem Update einmal neu laden.

## Verdichter und Abtauung

Bei Multi-Split gilt die Schätzung einmal pro Außengerät. Single-Split kann die wetterabhängige Rate zusätzlich auf der Raumkarte anzeigen. Im visuellen Editor lässt sich die Anzeige ausblenden. `show_defrost: false` verbirgt die Aktivität, `show_metrics: false` die Verbrauchstabelle.

Ohne Verdichtersensor wählt man die **elektrische Leistung der gesamten Anlage**. Ein gemeinsamer Hauszähler verfälscht das Ergebnis. ClimatIQ lernt die Ruhe- und Betriebsleistung beim Umschalten oder aus wiederholten, klar getrennten Tiefphasen im Heizbetrieb. Es gibt keine feste Wattgrenze. Bei gleichbleibender Leistung, fehlender Kalibrierung, gemischten Betriebsarten oder zu alten Leistungsdaten bleibt die Schätzung offen. Ein echtes Betriebssignal hat Vorrang vor Frequenz und Leistung.

Bei passendem Wetter und mindestens zehn Minuten Laufzeit kann ein kurzer Leistungseinbruch auf eine Abtauung hindeuten. Die Schätzung gilt höchstens fünf Minuten. Modulation oder eine Abschaltung können ähnlich aussehen. Nur ein direktes Abtausignal bestätigt das Ereignis. Der Aktivitätssensor hält Schätzwerte und ihre Herkunft getrennt von den gemessenen Zählern. Die Kalibrierung und die Zähler beginnen beim Laden neu.

Die wetterabhängige Rate gilt je Verdichterlaufstunde. Ohne Außenfeuchte wird gesättigte Luft angenommen. Bei mindestens 45 verwertbaren Minuten in der letzten Stunde multipliziert ClimatIQ die Rate mit dem beobachteten Laufanteil. Das ergibt die **erwartete Anzahl für die nächste Stunde** bei gleichbleibendem Wetter und Betrieb. Die Zahl ist keine Prozentangabe. Das Verfahren kennt weder den nächsten Abtauzeitpunkt noch die Wetterentwicklung. Bei ungenügender Datenlage bleibt die Rate je Laufstunde separat verfügbar, sofern aktuelle Wetterdaten vorliegen. Bei möglicher Abtauung oder erkanntem Verdichterstillstand unterbleiben Lüftererhöhungen.

## Verbrauch und Heizgradtage pro Anlage

Unter **Neu konfigurieren** lassen sich je Anlage ein Stromzähler (Wh, kWh oder MWh, Zustandsklasse `total` oder `total_increasing`) und ein Leistungssensor (W, kW oder MW) auswählen. Beide sind optional. Bei Multi-Split den gemeinsamen Zähler genau einmal angeben. Ein Hauszähler würde auch andere Verbraucher mitzählen. Die Leistung erscheint sofort in Watt. Die Anlagenkarte und die Sensoren am HA-Gerät zeigen für heute und gestern je nach Datenlage Verbrauch (kWh), Heizgradtage (Kd) und Verbrauch je Heizgradtag (kWh/Kd). Alle Berechnungen laufen in der Integration ohne Einfluss auf die Regelung.

Die Basistemperatur ist frei einstellbar von 5 bis 35 °C, Vorgabe 20 °C. Sie verändert keinen Raumsollwert. Für jedes Fünf-Minuten-Intervall zählt der positive Anteil von Basis minus mittlerer Außentemperatur geteilt durch 288. Bei 22 °C Basis und durchgehend 12 °C außen ergeben sich in 24 Stunden 10 Kd. Bei 11 kWh Stromverbrauch sind das 1,1 kWh/Kd.

Die Integration liest alle fünf Minuten die Kurzzeitstatistiken des Recorders. Sie bildet die Differenz der Zählersummen ab lokaler Mitternacht und berücksichtigt die tatsächliche Tageslänge bei Zeitumstellungen. Für den Quotienten müssen beide Reihen denselben Zeitraum abdecken. Bei der Außentemperatur werden innere Lücken bis zu zwölf Intervallen linear interpoliert. Fehlende Randwerte, längere Wetterlücken oder 0 Kd lassen den Quotienten unbekannt. Ein fehlender Recorder beeinträchtigt die Raumregelung und die aktuelle Leistungsmessung nicht.

Für Vergleiche über mehrere vollständige Heiztage die Summe der kWh durch die Summe der Kd teilen. Gebäude, Zähler, Basis und Komfort sollten vergleichbar bleiben. Besonders morgens und an milden Tagen kann der Quotient stark schwanken. Vorheizen, Sonne, Wind, Abtauung und andere Betriebsarten beeinflussen ihn. Für eine Leistungszahl (COP) fehlt die abgegebene Wärmemenge.

## Lernen und zusätzliche Sensoren

Der Diagnosesensor **Lüftungsmesswerte** erscheint pro Anlage, sobald mindestens ein Lüftungsfühler konfiguriert ist. Zuluft strömt zu den Räumen. Abluft kommt aus den Räumen und wird vor der Wärmerückgewinnung gemessen. Fortluft nach dem Wärmetauscher, Außenluft und die Abluft einer Brauchwasserwärmepumpe haben andere Messorte. Volumenstrom und Temperaturen müssen zur selben Lüftungsanlage gehören.

Unter `sources` stehen die ausgewählten Entitäten. `source_status` zeigt je Quelle an, ob sie aktuell, veraltet, ungültig, ausgefallen oder nicht konfiguriert ist. Bei verspäteten oder veralteten Meldungen entfällt der jeweilige Wert. Das Höchstalter für optionale Messwerte ist zwischen 60 und 3600 Sekunden einstellbar. Standard sind 600 Sekunden. `supply_minus_extract_k` enthält die Differenz Zuluft minus Abluft in Kelvin, sofern beide vorliegen. Das gemeinsame Lüftungsmerkmal erfordert zusätzlich den Volumenstrom.

Im Abschnitt **Lüftung und Verdichter** sind alle Eingänge optional. Für die Lüftung sind Volumenstrom, Zuluft und Abluft einzeln auswählbar. Je Raum lässt sich zusätzlich die relative Feuchte angeben. Die Integration beobachtet die Raumtemperatur in Fünfminutenintervallen. Sie prüft Prognosen nach 30 und 60 Minuten gegen die tatsächlich gemessene Temperatur, bevor sie mit dem Ergebnis weiterlernt. In `thermal_quality` stehen die mittleren absoluten Fehler der letzten bis zu 96 getrennten Prüfzeitfenster je Horizont. Nach mindestens 48 Trainingsbeispielen und 12 Prüfzeitfenstern muss ein Modell den Vergleichsfehler um mehr als 2 % senken. Andernfalls bleibt die aktuelle Temperatur die Vergleichsprognose. Der Dialog zeigt nur die besser bewerteten Modellprognosen. Für die erweiterte Prognose zählen mindestens zwölf Vergleichsfenster mit derselben Kombination verfügbarer Signale. Die Zahl steht in `optional_validation_samples`. Home Assistant speichert Trainingsdaten und Prüfwerte spätestens alle 30 Minuten im laufenden Betrieb sowie beim regulären Stoppen und Neuladen. Änderungen an der Sensorzuordnung können das Modell zurücksetzen. Der [einmalige Import](../history.md) übernimmt keine Steuerbefehle.

Unter **Neu konfigurieren** lassen sich die Lernoptionen separat bearbeiten. Der Energieausblick nutzt optional Wetter, stündliche Vorhersage, Strompreise, PV-Prognosen und gemessenen Überschuss. Der Kostenvergleich läuft bei aktivem Planer automatisch. Erst die gesonderte Freigabe für wirtschaftliches Heizen erlaubt im nativen Betrieb einen vorgezogenen Schritt. Bei festem Tarif den Preis in €/kWh ohne dynamischen Preissensor eintragen. Für die PV-Prognose Hauslast ohne Heizung und Einspeisevergütung angeben. Ohne diese Angaben gilt die Erzeugung nicht als verfügbarer Überschuss.

Die App vergleicht eine Viertelstunde Heizen mit dem erwarteten Bedarf in 30 oder 60 Minuten. Sie schätzt Wärmeverluste und temperaturabhängige Effizienz. Für eine Freigabe muss das validierte Raummodell eine Unterschreitung oder das Erreichen der Untergrenze erwarten. Bei nur einem heizenden Gerät und frischer Anlagenleistung ist höchstens einmal pro Stunde ein zusätzlicher Schritt um 0,5 K innerhalb des Komfortbandes möglich. Nach 15 Minuten folgt bei bestätigter Änderung und passenden Messwerten eine Rückkehr zum Ausgangswert. Handbedienung, Verbindungsverlust und Neustart beenden diese Zuordnung. Die normale Komfortkorrektur hat Vorrang. Die Wirtschaftsfunktion startet kein ausgeschaltetes Gerät.

Im Attribut `economic_decision` bedeutet `advance` Vorziehen, `wait` auf die reguläre Heizanforderung warten und `hold` kein vorgezogener Schritt. `relay` trennt Berechnung und tatsächliche Anfrage. `last_readback` zeigt die Gerätebestätigung. Bei `normalized` beruht der Vergleich auf 1 kW und ist für Stellbefehle gesperrt. Die Beträge sind Modellwerte, keine gemessenen Einsparungen. Die optionale adaptive Begrenzung kann den freigegebenen Zusatzbereich je Richtung verkleinern. Fehlen drei geeignete Beobachtungstage, entfällt der zusätzliche Spielraum in dieser Richtung.

Bleibt der Raumwert bei Heizbedarf trotz anhaltend steigender Gerätetemperatur unverändert, kann ClimatIQ den Fühler als verdächtig sperren. Fehlt nach fünf Minuten nur eine neue Temperaturmeldung, hält ClimatIQ den zuletzt gültigen Wert bis zu einem Gesamtalter von 15 Minuten. Der Status „Halten“ bewahrt bestehende Einstellungen. Es entstehen keine neuen Messpunkte, Heizstarts, Erhöhungen oder Lernversuche. Nicht verfügbare oder verdächtige Sensoren erhalten keine Schonfrist. Bei anhaltendem Ausfall darf ClimatIQ nach fünf Minuten und Ablauf einer etwaigen Schonfrist eigene bestätigte Erhöhungen oberhalb des Komfortbandes schrittweise zurücknehmen. Handbedienung, ein nicht verfügbares Innengerät oder ein Neustart beenden diese Zuordnung. Das Gerät kann mit seinem letzten Sollwert weiterheizen.

Bei bestätigten Temperaturmeldungen zählt pro Raum, lokalem Kalendertag und festem Dreistundenfenster die letzte Stimme. Für dasselbe Komfortband werden bis zu 60 Tage berücksichtigt. Nach mindestens drei Tagen kann eine Mehrheit von mindestens 75 % eine Verschiebung um bis zu 0,5 K gegenüber der Bandmitte vorschlagen. Der Vorschlag bleibt innerhalb der Grenzen. Lüfteränderungen, Lärm und Zugluft zählen nicht als Temperaturwunsch. Unter **Komfortlernen und Prognose** lässt sich die letzte Meldung entfernen. Die Aktion `climatiq.reset_comfort` löscht den Verlauf des gewählten Raums dauerhaft. Bei automatisierten Aufrufen von `climatiq.feedback` die Bestätigung ausgeschaltet lassen.

Gemessene Starts, Laufzeit und Kurztakte benötigen ein echtes binäres Verdichtersignal. Die gemessene Abtaudauer benötigt ein eigenes binäres Signal. Eine Frequenzmessung in Hz kann unabhängig davon angezeigt werden. Unterbrechungen zählen nicht als Laufzeit. Ein Kurztakt benötigt einen beobachteten Start und Stopp unterhalb der konfigurierten Dauer. Bei 14 Minuten Betrieb und einer Grenze von 10 Minuten zählen 4 Minuten zur Laufzeit oberhalb der Kurztaktgrenze. Das allein belegt keine gleichmäßige Verdichterleistung.

## Raumkomfort und Gerätesollwert

Zuerst die App auf mindestens 0.4.0 aktualisieren. Unter **Neu konfigurieren** pro Innengerät einen externen Raumfühler wählen. Der **zusätzliche Gerätesollwertbereich** erlaubt 0 bis 3 K in Schritten von 0,5 K. Bei 0 bleiben die bisherigen Grenzen erhalten. Bei einem Komfortband von 21,5 bis 22,5 °C und 1 K zusätzlichem Bereich könnte das Gerät bei zu kaltem Raum von 23 auf 23,5 °C gehen. Bei zu warmem Raum könnte es bis auf 20,5 °C sinken. Das Raumziel ändert sich dabei nicht. Die Einstellung gilt für den Schattenbetrieb und bleibt bei einer späteren Freigabe der nativen Regelung erhalten.

Für einen zusätzlichen Schritt muss das Gerät mindestens 15 Minuten mit unverändertem Modus, Sollwert und Lüfter beobachtet worden sein. Die Temperatur muss mindestens fünf Minuten auf derselben Seite außerhalb des Komfortbands liegen. Messlücken über fünf Minuten, eine Erholung des Raums, eine Pause oder eine ausstehende Bestätigung verhindern die Erweiterung. Pro Entscheidung ist höchstens eine Rasterstufe an einem Innengerät erlaubt. Die Gerätegrenzen und 16–30 °C bleiben verbindlich.

Im Komfortsensor stehen der konfigurierte und der für die aktuelle Entscheidung freigegebene Bereich in `configured_setpoint_margin_c` und `effective_setpoint_margin_c`. `setpoint_margin_status` unterscheidet unter anderem `stabilizing` (Gerät noch beobachten), `waiting_for_evidence` (Raumverlauf reicht nicht für einen Schritt), `limit_reached` (nächste Stufe nicht zulässig), `unsupported_backend` (App aktualisieren und Integration neu laden) und `ready` (zusätzlicher Bereich verfügbar). Nur `shadow_state: proposed` bedeutet, dass der Planer dieses Gerät für den nächsten Schritt ausgewählt hat.

## Beobachten und vergleichen

Bei der Einrichtung oder unter **Neu konfigurieren** den **Schattenbetrieb** auswählen. Native Regelung ausschalten. Der vorhandene Regler bleibt zuständig. ClimatIQ fragt alle 30 Sekunden die Heizentscheidung der App ab. Der Schattenbetrieb erzeugt keine Stellbefehle und sperrt Plus, Minus und Rückgabe auf der Karte. Komfortrückmeldungen bleiben verfügbar.

Die Attribute des Komfortsensors zeigen den beobachteten Sollwert (`shadow_observed_c`), den vorgeschlagenen neuen Wert (`shadow_setpoint_c`), die Änderung mit Vorzeichen (`shadow_step_c`) und die wirksame Schrittweite (`control_step_c`). Der Status `waiting` bedeutet, dass weitere Messungen fehlen. `blocked` steht für ein gesperrtes Gerät, zum Beispiel bei ausgeschalteter Heizung oder veraltetem Raumfühler. Bei `hold` ist für dieses Gerät kein Schritt vorgesehen. `proposed` zeigt einen Vorschlag, `unavailable` eine fehlende oder verworfene Antwort. Die Vorschläge sind Momentaufnahmen. Gerätebestätigungen, manuelle Pausen und die Wartezeit nach einem Befehl werden hier nicht simuliert.

**Auto** folgt der gemeldeten Schrittweite von 0,5 oder 1 K. Bei Geräten, die halbe Grad runden, lässt sich pro Innengerät 1 K auswählen. Im nativen Betrieb zeigt `last_readback` die letzte Anforderung und die Rückmeldung an. Eine Abweichung pausiert den Regler und ändert die Schrittweite nicht eigenmächtig.

## Optionale native Heizregelung

Unter **Neu konfigurieren → Nur Steuerungsmodus wechseln** bleiben Räume, Sensoren und Komfortgrenzen erhalten. Zuerst **Shadow** prüfen. Für **Native** alle anderen schreibenden Regler sperren und die Geräteliste bestätigen. Ein optionales Freigabesignal muss bei der Bestätigung und vor jedem Befehl eingeschaltet sein. Vor Rückgabe an den alten Regler zuerst **Shadow** bestätigen und ausstehende Geräteantworten prüfen. Beim Rückwechsel werden die Startfreigaben gelöscht. Gerätesollwerte bleiben erhalten.

Erforderlich sind HA und Geräte in °C, externe Raumtemperatursensoren mit gültigen °C-Werten, Komfortgrenzen zwischen 16 und 28 °C sowie Geräte mit Einzeltemperatur, gemeldeten Grenzen und 0,5- oder 1-Grad-Raster.

Die App plant je Abruf höchstens einen Sollwertschritt für die gesamte Anlage. Bei mehreren geeigneten Geräten hat die größte Abweichung Vorrang. Die Messwerte müssen mindestens 60 Sekunden auseinanderliegen und innerhalb der letzten zehn Minuten erfasst worden sein. Der jüngste darf höchstens fünf Minuten alt sein. Steigt die Temperatur bereits in Richtung Komfortbereich oder fällt sie entsprechend, wartet die Regelung. Sie erhöht den Sollwert höchstens bis zur oberen Komfortgrenze und senkt ihn höchstens bis zur unteren. Die HA-Integration verwaltet Pausen, Zustand und Gerätebestätigung, prüft die Antwort erneut und sendet Änderungen über `climate.set_temperature`. Zwischen Regelentscheidungen mit Gerätebefehl liegen mindestens 15 Minuten. Die Lüfterregelung erfordert eine eigene Freigabe. Automatisches Abschalten ist nicht enthalten. Kühlung oder ein unklarer Betriebsmodus eines Geräts sperrt Heizschritte für die gesamte Anlage. Bei fehlenden Voraussetzungen oder Backend-Ausfall erfolgen keine neuen Stellbefehle.

**Automatischer Heizstart** gilt nur für die ausgewählten Innengeräte. Der Raum muss mindestens fünf Minuten durchgehend zu kalt sein. Der Startwert liegt auf der ersten Rasterstufe ab Bandmitte innerhalb der Komfortgrenzen. Bei Bedarf wird zuerst der Sollwert im ausgeschalteten Zustand gesetzt. Erst nach Bestätigung und erneuter Prüfung darf `climate.set_hvac_mode` auf Heizen wechseln. Bei gemeinsamem Raumfühler verhindert ein bereits heizendes Gerät einen zweiten Start. Nach manuellem Ausschalten oder gescheitertem Heizstart ist die Rückgabe am Raumdialog erforderlich.

Ein erkannter Handeingriff an Betriebsart, Sollwert oder Lüfter pausiert das betreffende Gerät für 30 Minuten. Fehlt die Bestätigung nach 90 Sekunden, pausiert die Regelung ebenfalls. „Zurück zur Automatik“ hebt nur die noch identische Pause nach dauerhafter Speicherung auf. Die Aktion schaltet nichts. Ein folgender regulärer Abruf prüft den nächsten Schritt. Zum Abschalten die native Heizregelung unter **Neu konfigurieren** deaktivieren. Bereits gesetzte Sollwerte bleiben bestehen.

Die bestehende Heizvorschau bleibt separat aktivierbar und schaltet auch bei eingeschalteter nativer Regelung selbst nichts. Ihr Vorschlag ist keine Ausführungsbestätigung.

Ältere Einträge mit externer Statuskopplung unter **Neu konfigurieren** prüfen. Die frühere Übergabe an einen externen Regler entfällt. Ein Update oder das Entfernen der Integration beendet keine andere Steuerung.

## Lüfterregelung und Lernversuche

Unter **Neu konfigurieren → Lernoptionen** lassen sich die Lüfterhilfe und getrennt davon Lernversuche für die native Regelung freigeben. Beide sind standardmäßig aus. Grenzen und Zeitfenster gelten pro Anlage. Voreingestellt sind 20–40 % von 08 bis 20 Uhr in der Zeitzone von Home Assistant. Die Automatik verwendet nur eindeutig gemeldete Prozentstufen innerhalb beider Grenzen. Auto und benannte Modi bleiben unverändert.

Liegt die Raumtemperatur seit rund zehn Minuten unter der Komfortgrenze und steigt zuletzt nicht mehr, kann ClimatIQ nach 15 Minuten unveränderter Einstellungen die nächste Stufe anfordern. Der Gerätesollwert muss bereits mindestens an der oberen Komfortgrenze liegen. Pro Anlage verändert sich nur ein Lüfter, der Sollwert bleibt dabei gleich. Nach 15 Minuten oder bei Erreichen des Komfortbands fordert ClimatIQ die Ausgangsstufe an. Weniger als 0,05 K Gewinn verlängern die Wartezeit von einer auf sechs Stunden. „Zu laut“ und „Zugluft“ sperren Erhöhungen für 24 Stunden. Auch ein ausgefallener Fühler oder ein Abtauhinweis beendet den Eingriff. Lernversuche brechen bereits nach fünf Minuten ohne neue Raumtemperatur ab. Ein Handeingriff hat Vorrang.

Für Lernversuche muss genau ein Innengerät heizen. Die Anlage benötigt aktuelle Messungen von elektrischer Leistung und Außentemperatur. Der Raum muss stabil in der unteren Hälfte des Komfortbands liegen und zu beiden Grenzen mindestens 0,25 K Abstand halten. Je 20 geeignete Minuten entsteht eine Minute Versuchsguthaben. Die Regelung reserviert 15 Minuten vor dem Befehl und erfasst Verzögerungen bis zur Rückmeldung. Nach Ausfall der Verbindung oder Entzug der Freigabe kann die letzte Stufe bestehen bleiben. Vor dem Abschalten die Rückstellung prüfen.

Der Vergleich umfasst je 15 Minuten davor, währenddessen und danach. ClimatIQ vergleicht den Stromverbrauch und die Temperaturänderung aus Versuch und Nachlauf mit dem Doppelten des Ausgangsfensters. Mindestens 10 % Mehrverbrauch ohne 0,10 K zusätzlichen Gewinn gelten als negativ. Mindestens 0,10 K zusätzlicher Gewinn bei höchstens 5 % Mehrverbrauch oder mindestens 5 % Einsparung bei höchstens 0,04 K geringerem Gewinn gelten als positiv. Eine Einzelbeobachtung liefert keinen Kausalnachweis. Ein negatives Ergebnis sperrt auch die Lüfterhilfe für diese Kombination aus Raum, Stufenpaar, Sollwert und 5-K-Außentemperaturbereich. Bei eindeutigem Ergebnis endet die Erprobung dieser Kombination. Bei unklaren oder abgebrochenen Versuchen wachsen die Wartezeiten, maximal vier Versuche pro Kombination. Die letzten Ergebnisse und das Zeitguthaben stehen im Attribut `fan_decision` des Komfortsensors.

## Live-Protokoll

Unter **Einstellungen → Apps → ClimatIQ → Protokoll** stehen die Uhrzeit in UTC, die Komfortbewertung und je Planungszyklus die Innengeräte in Einrichtungsreihenfolge. `mode=shadow` zeigt nur Vorschläge. Bei `mode=native` prüft HA die Vorschläge erneut. `readback_reported` mit `action=prepare_heat` meldet die Vorbereitung, `action=start_heat` den Wechsel zum Heizmodus. Erst `result=confirmed` bestätigt den jeweiligen Schritt. Das Protokoll enthält Mess- und Sollwerte. Beim Weitergeben auf Datenschutz achten.

## Betrieb und Entfernen

Alle 30 Sekunden erfolgt eine Bewertung je Anlage. Bei einem Ausfall wird der Komfortsensor nicht verfügbar. Nach wiederhergestellter Verbindung aktualisiert sich der Zustand. Unter **Neu konfigurieren** zusätzliche Geräte auswählen. Im Raumdialog lassen sich Geräte entfernen, nach Umbenennung neu zuordnen und Fühler und Grenzen ändern. Bestehende Sensor-IDs bleiben erhalten.

Zum Entfernen Karten bzw. Testdashboard löschen, Integrationseinträge entfernen und danach die App stoppen. Bei manueller Installation den Ordner der Integration entfernen und Home Assistant neu starten. Bereits gesendete manuelle Sollwerte werden dadurch nicht zurückgestellt.

Für andere Systeme lässt sich das Backend im entpackten App-Ordner mit Python 3.13 über `python3 server.py` ausführen. Es lauscht auf allen Interfaces an Port 8099 und hat keine Anmeldung. Nur in einem isolierten, vertrauenswürdigen Netz betreiben. Für das JSON-Format siehe `DOCS.md` der App.
