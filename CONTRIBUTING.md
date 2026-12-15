# Zu ClimatIQ beitragen

ClimatIQ besteht aus einer Home-Assistant-Integration und einer separaten lokalen
App. Installationsanleitung und Betriebsgrenzen stehen in
[docs/ac/INTEGRATION.md](docs/ac/INTEGRATION.md).

## Öffentliche Projektstruktur

- `custom_components/climatiq/`: Integration, Konfigurationsdialog und Karten.
- `app/`: lokale Berechnung und die mitgelieferten öffentlichen Reglermodule.
- `integration_tests/`: synthetische Tests für App, Integration und Oberfläche.
- `scripts/package_ha.py`: erstellt die getrennten Installationsarchive.
- `docs/ac/INTEGRATION.md` und Screenshots: öffentliche Benutzerdokumentation.

Die Integration wird als Custom Integration verteilt, nicht als installierbares
Python-Paket aus diesem Repository. Die App hat ihr eigenes Container-Image.
`pyproject.toml` enthält nur Werkzeugkonfiguration; eine gemeinsame
`requirements.txt` für die frühere Implementierung gibt es nicht mehr.

## Umgebung und Prüfungen

Nix mit aktivierten Flakes und `just` verwenden. Tooling nicht global installieren.

```sh
nix develop -c just
nix develop -c just ha-setup
nix develop -c just ha-check
nix develop -c just ha-smoke
```

`ha-setup` richtet die deklarierte Python-/Browser-Testumgebung ein und benötigt
beim ersten Mal Downloads. `ha-check` prüft Packaging, Python-Code, App-HTTP,
HA-Integration und Karten im Browser. `ha-smoke` prüft die Installationsarchive in
einer isolierten lokalen HA-Instanz; es verbindet sich nicht mit einer laufenden
Hausinstallation. Die Einrichtung seiner Testumgebung kann Downloads benötigen.

Für einen gezielten Test in der bereits eingerichteten Umgebung:

```sh
nix develop -c .venv/bin/python -m pytest -c /dev/null -p no:cacheprovider --asyncio-mode=auto -q integration_tests/test_integration.py
```

Tests verwenden synthetische Zustände und gemockte Schnittstellen. Für
Oberflächenänderungen auch schmale Ansichten, HA-Sprache, Themes und
Tastaturbedienung prüfen. Formatierung und Linting erfolgen mit Ruff.

## Private Daten und Arbeitsabläufe

`/ac_optimizer/` ist ein privater Arbeitsbereich und wird vollständig ignoriert.
Aktive öffentliche Reglermodule liegen unter `app/`; private Analysen und deren
Tests gehören nicht in öffentliche Commits. Lokale Daten, Modelle,
Zugangsdaten und die in `.gitignore` einzeln aufgeführten privaten Dokumente unter
`docs/ac/` bleiben ausgeschlossen. Öffentliche Integrationsdoku und Screenshots
unter `docs/ac/` bleiben versioniert.

Vor einem Beitrag die tatsächlich ausgewählten Dateien mit
`git diff --cached --name-only` und `git diff --cached` prüfen. Keine echten
Entity-IDs, Messreihen, Zugangsdaten oder personenbezogenen Angaben ergänzen.
Eine Ignore-Regel entfernt bereits versionierte Dateien nicht aus dem Index.

## Abgelöster Prototyp

Die frühere Implementierung unter `climatiq/` und `appdaemon/` einschließlich
ihres Testbaums `tests/`, alter Analyseskripte, Datenbilder und Sprint-Dokumente
ist entfernt. Ihre Tests importierten ausschließlich das alte Python-Paket;
die aktuelle HA-/App-Teststrecke läuft unter `integration_tests/`. Der separate
Legacy-Workflow `.github/workflows/ci.yml` und dessen ML-/InfluxDB-/AppDaemon-
Abhängigkeiten sind damit ebenfalls entfallen. `scripts/package_ha.py` und die
aktuelle HA-CI bleiben erhalten. Die Git-Historie wird nicht umgeschrieben.
