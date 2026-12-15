# ClimatIQ

ClimatIQ zeigt Raumkomfort für Single- und Multisplit-Klimaanlagen in Home Assistant. Die lokale App berechnet eine Heizvorschau und schätzt Abtauungen. Die Raumkarte nimmt Komfortmeldungen entgegen, bedient den Gerätesollwert und kann eine Handpause beim verbundenen Regler beenden.

**Entwicklungsstand 0.2.0** · Die Einrichtung sendet keine Stellbefehle. Die Heizvorschau ist optional und startet ausgeschaltet. Die automatische Rückgabe erfordert einen kompatiblen AppDaemon-Ausführer mit signiertem Plan. Ein eigenständiger Planer für neue Installationen und eine Freigabe für unbeaufsichtigten Betrieb stehen noch aus.

## Einstieg

- [Installation, Anlagenverwaltung, Karte und Rückgabe](docs/ac/INTEGRATION.md)
- [Lokale API](app/DOCS.md)
- [Früherer ClimatIQ-Entwurf](README-legacy.md) mit den getrennten Verzeichnissen `climatiq/` und `appdaemon/`. Die alte und die neue Steuerung dürfen nicht gleichzeitig auf dieselben Geräte schreiben.

## Entwicklung

Mit Nix und aktivierten Flakes die Prüfumgebung einrichten und den Stand vor einem Test auf Geräten prüfen.

```sh
nix develop -c just ha-setup
nix develop -c just ha-check
nix develop -c just ac-check
nix develop -c just ha-smoke
```

`ha-check` prüft HTTP, Home Assistant und die Karten in Chromium. `ac-check` prüft Regler und Ausführer mit simulierten Geräten. `ha-smoke` startet Home Assistant mit den entpackten Archiven in einem temporären Verzeichnis auf localhost. Port 18173 muss frei sein. Die Ersteinrichtung benötigt Netzwerkzugriff.

`nix develop -c just ha-package` erstellt unter `dist/` je ein ZIP für Integration, App und optionalen Ausführer. Der Quellbaum ist kein direkt installierbares App-Repository.
