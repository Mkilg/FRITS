"""Die Beispiel-Werkstatt: FRITS ausprobieren, bevor man eigene Daten eingibt.

Wer FRITS zum ersten Mal öffnet (zum Beispiel nach einem Podcast-Tipp), hat noch keinen
KI-Schlüssel und will auch nicht gleich Name und IBAN eintippen. Ein Klick legt deshalb eine
ausgedachte Werkstatt an: Kim Beispiel, drei Kunden, drei Rechnungen (bezahlt, überfällig,
offen), ein fertiger Entwurf, ein Angebot und ein paar Belege. Jede Seite hat dann etwas zu
zeigen, und Fritte hat Karten für einen ersten Kassensturz.

Sicherheit:
- Angelegt wird nur in einen leeren FRITS-Ordner (``ist_leer``): echte Daten mischen sich nie
  mit Beispieldaten.
- Solange das Beispiel läuft, liegt ``.beispiel.json`` im Ordner. Name, Adresse und IBAN
  lassen sich dann nicht ändern (``angaben_gesperrt``), also entsteht keine echte Rechnung
  unter echtem Namen.
- „Selbst loslegen“ (``aufraeumen``) löscht nur Dinge, die FRITS selbst anlegt, und nur, wenn
  die Marke da ist. Fremde Dateien im Ordner bleiben liegen. Ausgestellte Rechnungen werden in
  FRITS sonst nie gelöscht (GoBD); hier sind sie ausgedacht und tragen den Namen „Beispiel“.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from frits import expenses, store
from frits.billing import Draft, Line, approve, mark_paid, new_draft
from frits.customers import Customer, load_customers, save_note
from frits.quotes import create_quote
from frits.settings import FOLDERS, Settings, Workspace

MARKE = ".beispiel.json"
NAME = "Kim Beispiel"

# What FRITS itself writes into its folder. Only these go on "Selbst loslegen".
_DATEIEN = ("frits.db", "frits.db-journal", "frits.db-wal", "frits.db-shm", "fritte.toml")
_ORDNER = (*FOLDERS, "euer", ".nachtragen")
# The Steuer-Quest keeps the documents Fritz drops there. They may be real even during the
# example, so "Selbst loslegen" never deletes them: they move aside into this folder.
STEUER = "steuer"
STEUER_BEISEITE = "Steuer-Quest aus dem Beispiel"
# Settings that are about how FRITS feels, not about the business: they stay.
_BLEIBT = (
    "provider",
    "models",
    "strict_local",
    "sound",
    "music",
    "effects",
    "haustier",
    "auto_read",
)

KUNDEN = (
    Customer(
        id="stadtbibliothek-musterstadt",
        name="Stadtbibliothek Musterstadt",
        address="Am Markt 3, 12345 Musterstadt",
        email="bibliothek@example.org",
    ),
    Customer(
        id="baeckerei-sonnenschein",
        name="Bäckerei Sonnenschein",
        address="Lindenweg 8, 12345 Musterstadt",
        email="hallo@example.org",
    ),
    Customer(
        id="jonas-muster",
        name="Jonas Muster",
        address="Gartenstraße 12, 12345 Musterstadt",
        email="jonas@example.com",
        privat=True,
    ),
)


def angaben(basis: Settings) -> Settings:
    """Kim's details: complete, so every button works. Feel settings stay as they were."""
    return replace(
        basis,
        name=NAME,
        company="",
        address="Beispielweg 1, 12345 Musterstadt",
        email="kim@example.org",
        phone="",
        # Textbook example IBAN and a made-up tax number: clearly not anyone's account.
        iban="DE89 3704 0044 0532 0130 00",
        bank="",
        bic="",
        steuernummer="123/456/78901",
        ust_id="",
        tax_mode="kleinunternehmer",
        hourly_rate=Decimal(60),
        prices=[{"name": "Workshop (halber Tag)", "unit": "Stk", "price": "240"}],
        setup_done=True,
        setup_schritt="",
    )


def aktiv(ws: Workspace) -> bool:
    return (ws.root / MARKE).is_file()


def _marke(ws: Workspace) -> dict:
    try:
        return json.loads((ws.root / MARKE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _marke_schreiben(ws: Workspace, data: dict) -> None:
    (ws.root / MARKE).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def ist_leer(ws: Workspace, conn) -> bool:
    """Nothing of Fritz's own yet: no invoice, draft, quote, receipt, customer or waiting file."""
    if aktiv(ws):
        return False
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table in ("invoices", "drafts", "quotes", "expenses", "credits", "steuer_dateien"):
        if table in tables and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            return False
    if load_customers(ws.customers):
        return False
    for name in (*_ORDNER, STEUER):
        if name.startswith("."):
            continue
        if _dateien(ws.root / name):
            return False
    return True


def _dateien(folder: Path) -> int:
    """Files in a folder and below, without hidden ones (".DS_Store")."""
    if not folder.is_dir():
        return 0
    return sum(1 for p in folder.rglob("*") if p.is_file() and not p.name.startswith("."))


def _zeile(text: str, tag: date, menge: str, einheit: str, preis: str) -> Line:
    return Line(text, tag.isoformat(), Decimal(menge), einheit, Decimal(preis))


def _entwurf(kunde: Customer, zeilen: list[Line], quelle: str, kind: str = "invoice") -> Draft:
    return Draft(
        customer_id=kunde.id,
        customer_name=kunde.display_name,
        customer_address=kunde.address,
        lines=zeilen,
        questions=[],
        warnings=[],
        source_file=quelle,
        kind=kind,
    )


def anlegen(ws: Workspace, conn, settings: Settings, heute: date | None = None) -> dict:
    """Fill an empty FRITS folder with Kim's workshop. Returns what the tour points at."""
    heute = heute or date.today()
    if not ist_leer(ws, conn):
        raise ValueError("Die Beispiel-Werkstatt passt nur in einen leeren FRITS-Ordner.")
    ws.ensure()
    kim = angaben(settings)
    kim.save(ws.settings_file)
    for kunde in KUNDEN:
        save_note(ws.customers, kunde)
    bib, baeckerei, jonas = KUNDEN

    def rechnung(kunde, zeilen, tag, quelle):
        draft_id = new_draft(conn, _entwurf(kunde, zeilen, quelle))
        number, _ = approve(conn, draft_id, kim, ws.invoices, today=tag)
        return number

    t1, t2, t3 = heute - timedelta(days=41), heute - timedelta(days=24), heute - timedelta(days=4)
    bezahlt = rechnung(
        bib,
        [
            _zeile(
                "Schreibwerkstatt für Kinder (halber Tag)",
                t1 - timedelta(days=3),
                "2",
                "Stk",
                "240",
            ),
            _zeile("Fahrt zur Bibliothek und zurück", t1 - timedelta(days=3), "24", "km", "0.30"),
        ],
        t1,
        "Mail der Bibliothek",
    )
    mark_paid(conn, bezahlt, t1 + timedelta(days=11))
    ueberfaellig = rechnung(
        baeckerei,
        [
            _zeile("Produktfotos für die neue Website", t2 - timedelta(days=2), "4", "h", "60"),
            _zeile("Bildbearbeitung", t2 - timedelta(days=1), "2", "h", "60"),
        ],
        t2,
        "Notiz vom Fototermin",
    )
    offen = rechnung(
        jonas,
        [_zeile("Lektorat Familienchronik", t3 - timedelta(days=1), "3", "h", "60")],
        t3,
        "Mail von Jonas",
    )
    entwurf = new_draft(
        conn,
        _entwurf(
            baeckerei,
            [
                _zeile("Fotos vom Sommerfest", heute - timedelta(days=2), "3", "h", "60"),
                _zeile("Plakat gestalten", heute - timedelta(days=1), "1.5", "h", "60"),
            ],
            "Notiz: Sommerfest Bäckerei",
        ),
    )
    angebot, _ = create_quote(
        conn,
        _entwurf(
            bib,
            [_zeile("Lesung mit Schreibwerkstatt", heute + timedelta(days=60), "1", "Stk", "240")],
            "Anfrage der Bibliothek",
            kind="quote",
        ),
        kim,
        ws.quotes,
        today=heute - timedelta(days=6),
    )
    for tage, wer, was, betrag, satz, kategorie in (
        (38, "Bahn", "Fahrkarte zur Schreibwerkstatt", "38.90", "0.07", "reisekosten"),
        (30, "Schreibwaren Müller", "Druckerpapier und Stifte", "23.45", "0.19", "buero"),
        (20, "Foto-Software", "Abo Bildbearbeitung, ein Monat", "11.89", "0.19", "software"),
        (9, "Buchhandlung am Eck", "Fachbuch Porträtfotografie", "29.90", "0.07", "fortbildung"),
    ):
        expenses.add_expense(
            ws.db,
            expenses.Expense(
                date=heute - timedelta(days=tage),
                vendor=wer,
                description=was,
                gross=Decimal(betrag),
                vat_rate=Decimal(satz),
                category=kategorie,
            ),
        )
    data = {
        "angelegt": store.now(),
        "entwurf": entwurf,
        "bezahlt": bezahlt,
        "ueberfaellig": ueberfaellig,
        "offen": offen,
        "angebot": angebot,
        "euer_jahr": (t1 + timedelta(days=11)).year,  # the EÜR counts the day the money came
        "gesehen": [],
    }
    _marke_schreiben(ws, data)
    return data


def gesehen(ws: Workspace, was: str) -> None:
    """Note that a tour stop was visited (only while the example runs)."""
    if not aktiv(ws):
        return
    data = _marke(ws)
    if was not in data.get("gesehen", []):
        data["gesehen"] = [*data.get("gesehen", []), was]
        _marke_schreiben(ws, data)


def rundgang(ws: Workspace, conn) -> list[dict]:
    """The "Probier mal" list on Heute: each stop ticks itself when it really happened."""
    if not aktiv(ws):
        return []
    data = _marke(ws)

    def eins(sql: str, *args) -> bool:
        try:
            return bool(conn.execute(sql, args).fetchone())
        except Exception:  # noqa: BLE001 - e.g. the game tables before Fritte's first visit
            return False

    entwurf = data.get("entwurf")
    return [
        {
            "text": "Mach die Rechnung aus dem Entwurf fertig",
            "warum": "So wird aus einer Notiz eine Rechnung mit Nummer und PDF.",
            "ziel": f"/drafts/{entwurf}",
            "fertig": eins("SELECT 1 FROM drafts WHERE id = ? AND status = 'approved'", entwurf),
        },
        {
            "text": "Erinner die Bäckerei an ihre Rechnung",
            "warum": "Freundlich, mit neuem Zahlungsziel. FRITS schreibt den Brief.",
            "ziel": f"/invoices#r-{data.get('ueberfaellig', '')}",
            "fertig": eins("SELECT 1 FROM reminders LIMIT 1"),
        },
        {
            "text": "Trag ein, dass Jonas bezahlt hat",
            "warum": "Ein Klick, sobald das Geld auf dem Konto ist.",
            "ziel": f"/invoices#r-{data.get('offen', '')}",
            "fertig": eins(
                "SELECT 1 FROM invoices WHERE paid_date IS NOT NULL AND number != ?",
                data.get("bezahlt", ""),
            ),
        },
        {
            "text": "Mach Frittes ersten Kassensturz",
            "warum": "Erledigter Papierkram wird zu Karten, die Karten zu Salzkörnern.",
            "ziel": "/fritte#kassensturz",
            "fertig": eins("SELECT 1 FROM spiel_kassenstuerze LIMIT 1"),
        },
        {
            "text": "Schau in die EÜR",
            "warum": "Einnahmen minus Ausgaben: was am Ende fürs Finanzamt zählt.",
            "ziel": f"/euer?year={data.get('euer_jahr', '')}",
            "fertig": "euer" in data.get("gesehen", []),
        },
    ]


def angaben_gesperrt(ws: Workspace, alt: Settings, neu: Settings) -> bool:
    """While the example runs, Kim's name, address and IBAN stay Kim's."""
    if not aktiv(ws):
        return False
    return (alt.name, alt.company, alt.address, alt.iban) != (
        neu.name,
        neu.company,
        neu.address,
        neu.iban,
    )


def zusammenfassung(ws: Workspace, conn) -> dict:
    """What "Selbst loslegen" will remove, in numbers Fritz can check."""

    def zahl(sql: str) -> int:
        try:
            return conn.execute(sql).fetchone()[0]
        except Exception:  # noqa: BLE001
            return 0

    return {
        "kunden": len(load_customers(ws.customers)),
        "rechnungen": zahl("SELECT COUNT(*) FROM invoices"),
        "entwuerfe": zahl("SELECT COUNT(*) FROM drafts WHERE status = 'draft'"),
        "angebote": zahl("SELECT COUNT(*) FROM quotes"),
        "ausgaben": zahl("SELECT COUNT(*) FROM expenses WHERE struck IS NULL"),
        "steuer_dateien": _dateien(ws.root / STEUER),
    }


def aufraeumen(ws: Workspace, settings: Settings) -> None:
    """End the example: remove what FRITS wrote, keep how FRITS feels. Only with the mark."""
    if not aktiv(ws):
        raise ValueError("Hier läuft keine Beispiel-Werkstatt, also lösche ich nichts.")
    for name in _DATEIEN:
        (ws.root / name).unlink(missing_ok=True)
    for name in _ORDNER:
        folder = ws.root / name
        if folder.is_dir():
            shutil.rmtree(folder)
    steuer = ws.root / STEUER
    if _dateien(steuer):
        ziel = ws.root / STEUER_BEISEITE
        n = 2
        while ziel.exists():
            ziel = ws.root / f"{STEUER_BEISEITE} {n}"
            n += 1
        steuer.rename(ziel)
    elif steuer.is_dir():
        shutil.rmtree(steuer)
    frisch = Settings(**{k: getattr(settings, k) for k in _BLEIBT})
    frisch.save(ws.settings_file)
    (ws.root / MARKE).unlink(missing_ok=True)
    ws.ensure()
