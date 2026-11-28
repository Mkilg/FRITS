"""Kims Beispiel-Werkstatt: try FRITS without own data, then clear it away safely."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from frits import beispiel, store
from frits.billing import approve
from frits.settings import Settings, Workspace
from frits.web.app import create_app

HEUTE = date(2026, 11, 28)


def _kein_modell():
    raise RuntimeError("kein Sprachmodell im Test")


@pytest.fixture
def leer(tmp_path):
    return Workspace(tmp_path / "FRITS").ensure()


@pytest.fixture
def client(leer, monkeypatch):
    monkeypatch.setattr("frits.system.open_path", lambda path: True)
    app = create_app(leer, nlp_loader=_kein_modell, today=lambda: HEUTE)
    with TestClient(app) as c:
        c.token = app.state.token
        yield c


def post(client, url, **data):
    return client.post(url, data={"token": client.token, **data}, follow_redirects=True)


def test_the_welcome_offers_trying_first_in_an_empty_frits(client):
    page = client.get("/setup/welcome").text
    assert "Erst mal ausprobieren" in page and 'formaction="/beispiel"' in page
    assert 'value="next"' in page  # "Gleich selbst einrichten" still goes on to step 2


def test_one_click_fills_every_place_and_heute_guides(client, leer):
    heute = post(client, "/beispiel")
    assert str(heute.url).endswith("/")
    assert beispiel.aktiv(leer)
    assert "Probier mal · 0 von 5" in heute.text
    assert "Kims Werkstatt" in heute.text
    assert "Selbst loslegen" in heute.text
    rechnungen = client.get("/invoices").text
    assert "Beispiel-Werkstatt:" in rechnungen  # the strip on every page but Heute
    for nummer in ("2026-0001", "2026-0002", "2026-0003"):
        assert nummer in rechnungen
    assert "Bäckerei Sonnenschein" in client.get("/customers").text
    assert "Buchhandlung am Eck" in client.get("/expenses").text
    assert "AN-2026-0001" in client.get("/quotes").text


def test_the_tour_ticks_itself_when_things_really_happen(client, leer):
    post(client, "/beispiel")
    conn = store.connect(leer.db)
    data = beispiel._marke(leer)
    approve(conn, data["entwurf"], Settings.load(leer.settings_file), leer.invoices, HEUTE)
    post(client, f"/invoices/{data['offen']}/paid", paid=HEUTE.isoformat())
    client.get(f"/euer?year={data['euer_jahr']}")
    fertig = [p["fertig"] for p in beispiel.rundgang(leer, conn)]
    assert fertig == [True, False, True, False, True]
    assert "Probier mal · 3 von 5" in client.get("/").text


def test_kims_details_stay_kims_while_the_example_runs(client, leer):
    post(client, "/beispiel")
    seite = post(
        client, "/settings", name="Echte Person", address="Echtweg 2", iban="DE89370400440532013000"
    )
    assert "Name, Adresse und IBAN bleiben Kims" in seite.text
    assert Settings.load(leer.settings_file).name == beispiel.NAME


def test_selbst_loslegen_clears_the_example_and_starts_the_setup(client, leer):
    post(client, "/sound")  # how FRITS sounds is kept
    post(client, "/beispiel")
    (leer.root / "meine-notiz.txt").write_text("gehört nicht FRITS", encoding="utf-8")
    seite = client.get("/beispiel/ende").text
    assert "3 Kunden, 3 Rechnungen, 1 Entwurf, 1 Angebot und 4 Ausgaben" in seite
    weiter = post(client, "/beispiel/ende")
    assert str(weiter.url).endswith("/setup/business_details")
    assert not beispiel.aktiv(leer)
    neu = Settings.load(leer.settings_file)
    assert neu.name == "" and neu.sound and not neu.setup_done
    assert (leer.root / "meine-notiz.txt").exists()  # a file FRITS didn't write stays
    conn = store.connect(leer.db)
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert beispiel.ist_leer(leer, conn)
    assert "Erst mal ausprobieren" in client.get("/setup/welcome").text


def test_steuer_quest_files_are_never_deleted(client, leer):
    post(client, "/beispiel")
    beleg = leer.root / "steuer" / "2025" / "lohnsteuerbescheinigung.pdf"
    beleg.parent.mkdir(parents=True)
    beleg.write_bytes(b"%PDF echt")
    assert "1 Datei" in client.get("/beispiel/ende").text
    post(client, "/beispiel/ende")
    beiseite = leer.root / beispiel.STEUER_BEISEITE / "2025" / "lohnsteuerbescheinigung.pdf"
    assert beiseite.read_bytes() == b"%PDF echt"


def test_never_mixed_with_real_data(tmp_path):
    ws = Workspace(tmp_path / "FRITS").ensure()
    (ws.customers / "echt.md").write_text("---\ntype: kunde\nname: Echte Kundin\n---\n")
    conn = store.connect(ws.db)
    assert not beispiel.ist_leer(ws, conn)
    with pytest.raises(ValueError):
        beispiel.anlegen(ws, conn, Settings(), HEUTE)
    with pytest.raises(ValueError):
        beispiel.aufraeumen(ws, Settings())  # no mark, nothing is deleted
    assert (ws.customers / "echt.md").exists()


def test_no_example_offered_once_there_is_real_work(client, leer):
    (leer.customers / "echt.md").write_text("---\ntype: kunde\nname: Echte Kundin\n---\n")
    assert "Erst mal ausprobieren" not in client.get("/setup/welcome").text
    seite = post(client, "/beispiel")
    assert "nur in einem leeren FRITS" in seite.text
    assert not beispiel.aktiv(leer)


def test_heute_after_later_offers_the_example_too(client):
    post(client, "/setup-spaeter")
    assert "Mit Beispieldaten ausprobieren" in client.get("/").text


def test_works_early_in_january(tmp_path):
    """41 days back is last year: numbers start at -0001 in each year, nothing breaks."""
    ws = Workspace(tmp_path / "FRITS").ensure()
    conn = store.connect(ws.db)
    data = beispiel.anlegen(ws, conn, Settings(), date(2027, 1, 10))
    assert data["bezahlt"] == "2026-0001" and data["offen"] == "2027-0001"
    assert data["euer_jahr"] == 2026


def test_after_a_reminder_heute_does_not_ask_for_it_again(client, leer):
    post(client, "/beispiel")
    data = beispiel._marke(leer)
    assert "Erinnerung vorbereiten" not in client.get("/").text  # the draft comes first
    approve(
        store.connect(leer.db),
        data["entwurf"],
        Settings.load(leer.settings_file),
        leer.invoices,
        HEUTE,
    )
    assert "Bäckerei Sonnenschein hat noch nicht bezahlt" in client.get("/").text
    post(client, f"/invoices/{data['ueberfaellig']}/remind")
    assert "Bäckerei Sonnenschein hat noch nicht bezahlt" not in client.get("/").text
