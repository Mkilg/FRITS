"""Der erste Start für Neue (Tester 28.11., vier Personas in der Browser-Version)."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from frits import setup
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


def test_a_reload_mid_setup_comes_back_to_the_same_step(client, leer):
    """The browser version starts at "/": in step 5 that skipped steps 5 to 10."""
    client.get("/setup/business_details")
    post(
        client,
        "/setup/business_details",
        name="Fliesen Meyer",
        address="Weg 1, 12345 Ort",
        iban="DE89370400440532013000",
        hourly_rate="55",
    )
    assert Settings.load(leer.settings_file).is_complete
    neu = client.get("/")
    assert str(neu.url).endswith("/setup/tax_status")
    post(client, "/setup/done")
    current = Settings.load(leer.settings_file)
    assert current.setup_done and current.setup_schritt == ""
    assert str(client.get("/").url).endswith("/")


def test_a_reload_early_in_setup_does_not_start_over(client):
    client.get("/setup/choose_ai")
    assert str(client.get("/").url).endswith("/setup/choose_ai")


def test_older_installs_without_a_remembered_step_keep_working(client, leer):
    Settings(
        name="Fritz",
        address="Weg 1, 12345 Ort",
        iban="DE89370400440532013000",
        hourly_rate=40,
    ).save(leer.settings_file)
    assert str(client.get("/").url).endswith("/")


def test_the_old_invoice_suggests_the_tax_status():
    mit = setup.own_details("Rechnung\nNetto 100,00 €\nzzgl. 19 % USt 19,00 €", None)
    assert mit["tax_mode"] == "regelbesteuerung"
    klein = setup.own_details("Gemäß § 19 UStG wird keine Umsatzsteuer berechnet.", None)
    assert klein["tax_mode"] == "kleinunternehmer"
    assert "tax_mode" not in setup.own_details("Summe 100,00 €", None)


def test_the_imported_tax_status_reaches_step_5(leer):
    app = create_app(leer, nlp_loader=lambda: None, today=lambda: HEUTE)
    with TestClient(app) as c:
        c.token = app.state.token
        seite = post(
            c,
            "/setup/business_details/import",
            text="Fliesen Meyer\nWeg 1\n12345 Ort\nzzgl. MwSt. 19 % 38,00 €",
        )
    assert '<input type="hidden" name="tax_mode" value="regelbesteuerung">' in seite.text


def test_without_ai_is_a_way_of_its_own(client, leer):
    seite = client.get("/setup/choose_ai").text
    assert "Erst mal ohne KI" in seite and 'value="ohne_ki"' in seite
    weiter = post(client, "/setup/choose_ai", action="ohne_ki", provider="claude")
    assert str(weiter.url).endswith("/setup/business_details")
    assert "erst mal ohne KI" in weiter.text
    schluessel = client.get("/setup/store_key").text
    assert schluessel.index("Erst mal ohne KI?") < schluessel.index("API-Schlüssel bekommst")
    assert "kein API-Schlüssel" in schluessel


def test_steuernummer_says_why_it_matters(client):
    assert "brauchst du für jede Rechnung" in client.get("/setup/tax_status").text


def test_not_self_employed_finds_the_course(client):
    assert 'href="/lernen"' in client.get("/setup/welcome").text


def test_heute_for_someone_brand_new_starts_with_the_first_invoice(client, leer):
    Settings(
        name="Fritz",
        address="Weg 1, 12345 Ort",
        iban="DE89370400440532013000",
        hourly_rate=40,
        setup_done=True,
    ).save(leer.settings_file)
    seite = client.get("/").text
    naechstes = seite[seite.index('id="als-naechstes"') :]
    naechstes = naechstes[: naechstes.index("</section>")]
    assert "Deine erste Rechnung" in naechstes and 'action="/drafts/new"' in naechstes
    assert "Steuer-Quest anfangen" in naechstes  # the quest stays one click away
    assert "Mit Beispieldaten ausprobieren" in naechstes
