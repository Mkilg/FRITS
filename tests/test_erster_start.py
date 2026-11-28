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
    assert str(weiter.url).endswith("/setup/redaction_test")  # the key is skipped, lessons stay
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


# ----- Testrunde 2 (Leonie am Handy, Sanne Design), 28.11. -----


def test_own_details_come_before_the_ai():
    assert setup.STEPS.index("business_details") < setup.STEPS.index("choose_ai")
    assert setup.STEPS.index("tax_status") < setup.STEPS.index("store_key")
    assert setup.zaehler("welcome") == (1, 7)
    assert setup.zaehler("trick_document") == setup.zaehler("store_key")  # lessons don't count


def test_the_counter_says_7_and_lessons_count_apart(client):
    assert "Schritt 2 von 7" in client.get("/setup/business_details").text
    assert "Lern-Teil 2 von 3" in client.get("/setup/trick_document").text


def test_first_invoice_without_ai_is_no_dead_end(client):
    seite = client.get("/setup/first_invoice").text
    assert "Ohne KI schreibst du sie selbst" in seite
    assert "Rechnung schreiben" in seite
    assert "/inbox/upload" not in seite  # no dropzone that promises a draft from a note


def test_a_note_without_ai_offers_to_enter_it_by_hand(client, leer):
    post(client, "/setup-spaeter")
    seite = post(client, "/inbox/upload", text="2 Std Beratung bei Frau Muster", back="/")
    assert "Ohne KI lese ich es nicht von selbst" in seite.text
    assert 'class="flash warn' in seite.text
    assert 'form="inbox-selbst"' in seite.text and 'id="inbox-selbst"' in seite.text
    weiter = post(client, "/inbox/selbst")
    assert str(weiter.url).endswith("/check-me")


def test_done_names_what_is_missing_and_heute_agrees(client):
    seite = client.get("/setup/done").text
    assert "Für die erste fertige Rechnung fehlt noch" in seite
    assert 'href="/setup/business_details?fehlt=1#iban"' in seite
    assert 'href="/setup/tax_status?fehlt=1#steuernummer"' in seite
    fertig = post(client, "/setup/done", action="next")
    assert "Alles eingerichtet" not in fertig.text
    assert "fehlt noch: Name, Adresse, IBAN" in fertig.text


def test_done_says_alles_eingerichtet_when_nothing_is_missing(client, leer):
    Settings(
        name="Jule Licht",
        address="Hofweg 1, 12345 Musterstadt",
        iban="DE89370400440532013000",
        hourly_rate=60,
        steuernummer="123/456/78901",
    ).save(leer.settings_file)
    assert "fehlt noch" not in client.get("/setup/done").text
    assert "Alles eingerichtet." in post(client, "/setup/done", action="next").text


def test_missing_fields_are_marked_when_coming_from_done(client):
    assert "fehlt noch" not in client.get("/setup/business_details").text
    seite = client.get("/setup/business_details?fehlt=1").text
    assert seite.count('<span class="tag fehlt">fehlt noch</span>') == 4
    assert 'id="iban"' in seite and 'autocapitalize="characters"' in seite
    assert 'inputmode="tel"' in seite


def test_on_a_phone_in_the_browser_it_says_geraet(client, monkeypatch):
    monkeypatch.setattr("frits.umgebung.IM_BROWSER", True)
    seite = client.get("/setup/business_details").text
    assert "nur auf diesem Gerät" in seite and "diesem Computer" not in seite
    assert "auf deinem Gerät" in client.get("/setup/redaction_test").text
    ki = client.get("/setup/choose_ai").text
    assert "choice big nur-maus" in ki  # no local AI offered on a phone


def test_welcome_has_a_real_second_button(client):
    seite = client.get("/setup/welcome").text
    assert '<button class="zweit" name="action" value="next">Selbst einrichten</button>' in seite
