"""The FRITS app in the browser. It runs only on Fritz's computer (127.0.0.1) and only he can use it.

Every page is plain HTML rendered here. Every button that changes something is a form POST
that carries a secret token, so another website open in the same browser can't press
FRITS's buttons for him (that attack is called CSRF).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import secrets
import shutil
import signal
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from importlib.resources import as_file, files
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, PackageLoader, select_autoescape
from markupsafe import Markup
from PIL import Image
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from frits import (
    __version__,
    about,
    aufgaben,
    beispiel,
    emails,
    euer,
    expenses,
    frueher,
    gutschriften,
    haustier,
    setup,
    sicherung,
    store,
    system,
    umgebung,
    ustva,
)
from frits.beleg import category_patterns, reduced_pattern
from frits.billing import (
    CUSTOMER_TAX,
    DEFAULT_PATTERN,
    DOMESTIC_RATES,
    EARLIER_TAX,
    BillingError,
    Draft,
    EarlierNumberError,
    NumberGap,
    add_earlier,
    approve,
    blockers,
    cancel,
    copy_invoice,
    discard_draft,
    draft_totals,
    earlier_limit_notes,
    limit_check,
    limit_crossing,
    limit_notes_after,
    list_invoices,
    load_draft,
    mark_paid,
    new_draft,
    next_number,
    parse_amount,
    quote_limit_problems,
    reviewed_line,
    save_draft,
    service_period,
    set_customer,
    storno_limit_note,
    unit_price,
    valid_pattern,
)
from frits.customers import (
    COUNTRIES,
    EU_COUNTRIES,
    Customer,
    load_customers,
    note_id,
    save_note,
    vat_place,
)
from frits.ingest import IMAGE_TYPES, SUPPORTED, IngestError, extract_text
from frits.providers import KEY_ENV, ProviderError, get_api_key, make_provider, store_api_key
from frits.quotes import accept_quote, create_quote, decline_quote, list_quotes
from frits.reminders import create_reminder
from frits.render import eur, qty
from frits.settings import Settings, Workspace
from frits.spiel import abspann, tagesziel
from frits.spiel import stand as spiel_stand
from frits.web.haustier import fritte_datei, karten_bild, register_haustier

# Paul (Runde 2): Übersetzer rechnen nach Wort, Normseite und Zeile ab. "Nachlass" is a
# deduction line (Marie, 28.11.): the price is typed without a minus, the line counts negative.
UNITS = ("Std", "km", "Stk", "pauschal", "Wort", "Normseite", "Zeile", "Nachlass")
PROVIDERS = {
    "claude": "Claude (Anthropic)",
    "openai": "OpenAI",
    "openrouter": "OpenRouter",
    "ollama": "Lokale KI (Ollama, ohne Internet)",
}
FALLBACK_LINES = {
    "draft_ready": ("done", "Dein Entwurf ist fertig. Schau ihn dir an, wenn es dir passt."),
    "needs_you": ("warning", "Hier brauche ich kurz deine Entscheidung. Keine Eile."),
    "welcome_back": (
        "welcome",
        "Schön, dass du da bist. Hier ist, was seit letztem Mal passiert ist.",
    ),
    "first_visit": (
        "welcome",
        "Schön, dass du da bist! Hier siehst du jeden Tag, was als Nächstes dran ist.",
    ),
    "error_calm": (
        "warning",
        "Das hat nicht geklappt. Deine Daten sind sicher, nichts ist verloren.",
    ),
    "feierabend": ("feierabend", "Alles notiert, nichts geht verloren. Feierabend!"),
    "invoice_sent": ("done", "Erledigt! Die Rechnung ist raus. Ein Punkt weniger im Kopf."),
}


# ---------- mascot and sounds come from their own modules when installed ----------


def mascot_markup(mood: str) -> Markup:
    try:
        from frits.mascot import mascot_svg

        return Markup(mascot_svg(mood))
    except (ImportError, ValueError, FileNotFoundError):
        return Markup('<span class="fry-fallback" aria-hidden="true">🍟</span>')


# Painted pictures (static/bilder/<name>.png) replace the drawn ones once they are there.
MOOD_PICTURES = {
    "welcome": "fritte-willkommen",
    "thinking": "fritte-nachdenken",
    "done": "fritte-fertig",
    "warning": "fritte-achtung",
    "feierabend": "fritte-feierabend",
}


def painted_pictures(static: Path) -> dict[str, str]:
    """Picture name -> its address, e.g. "fritte-fertig" -> "/static/bilder/fritte-fertig.webp"."""
    folder = Path(static) / "bilder"
    if not folder.is_dir():
        return {}
    found = {}
    for path in sorted(folder.iterdir()):
        # Only plain names, so a file name can never break the page.
        if path.suffix in (".png", ".webp") and re.fullmatch(r"[a-z0-9-]+", path.stem):
            found.setdefault(path.stem, f"/static/bilder/{path.name}")
    return found


def picture_tag(static: Path, pictures: dict[str, str]):
    """<img> for a painted picture with its own width and height, so the page keeps the
    space for it while it loads (CSS sets the shown width, the browser keeps the ratio)."""

    def tag(name: str, css_class: str) -> Markup:
        url = pictures.get(name)
        if url is None:
            return Markup("")
        try:
            with Image.open(Path(static) / "bilder" / url.rsplit("/", 1)[1]) as im:
                width, height = im.size
        except OSError:
            return Markup('<img class="{}" src="{}" alt="">').format(css_class, url)
        return Markup('<img class="{}" src="{}" alt="" width="{}" height="{}">').format(
            css_class, url, width, height
        )

    return tag


# A small drawn salt shaker instead of the 🧂 emoji (sits in the text like a letter)
SALZ = Markup(
    '<svg class="salz-zeichen" viewBox="0 0 16 20" width="13" height="16" aria-hidden="true">'
    '<path d="M4.2 7.5h7.6l1 9.3a2 2 0 0 1-2 2.2H5.2a2 2 0 0 1-2-2.2z" fill="#f6ecd2" stroke="currentColor" '
    'stroke-width="1.3"/><path d="M4.4 7.5 5 3.6a1.5 1.5 0 0 1 1.5-1.3h3a1.5 1.5 0 0 1 1.5 1.3l.6 3.9" '
    'fill="#b9b2a6" stroke="currentColor" stroke-width="1.3"/>'
    '<circle cx="7" cy="4.6" r=".55" fill="currentColor"/><circle cx="9" cy="4.6" r=".55" fill="currentColor"/>'
    '<path d="M5 12.5c2 .8 4 .8 6 0" fill="none" stroke="#d9c9a2" stroke-width="1.1"/></svg>'
)


def salz_oder_bild(pictures: dict[str, str]) -> Markup:
    """The painted salt shaker once it exists, until then the drawn one."""
    url = pictures.get("symbol-salz")
    if url:
        return Markup(
            '<img class="salz-zeichen salz-bild" src="{}" alt="" width="18" height="18">'
        ).format(url)
    return SALZ


def zeichen_oder_bild(pictures: dict[str, str]):
    """A painted symbol-<name> picture once Marie has painted it, until then the emoji."""

    def zeichen(name: str, emoji: str) -> Markup:
        url = pictures.get(f"symbol-{name}")
        if url:
            return Markup(
                '<img class="zeichen-bild" src="{}" alt="" width="22" height="22">'
            ).format(url)
        return Markup('<span class="zeichen-emoji" aria-hidden="true">{}</span>').format(emoji)

    return zeichen


NAV_SYMBOLS = {
    "/": "symbol-eingang",
    "/drafts": "symbol-entwuerfe",
    "/invoices": "symbol-rechnungen",
    "/quotes": "symbol-angebote",
    "/expenses": "symbol-ausgaben",
    "/customers": "symbol-kunden",
    "/steuer": "symbol-steuer",
    "/settings": "symbol-einstellungen",
}
STAMP_PICTURES = {"stempel-rund": ".stempel", "stempel-oval": ".stempel.stempel-fertig"}
# The painted stamps are a ring and an oval: the word sits in the middle.
STAMP_SHAPES = {
    "stempel-rund": "width: 5.4rem; height: 5.4rem; padding: 0; font-size: 0.62rem;"
    " letter-spacing: 0.05em; display: inline-flex; align-items: center; justify-content: center;",
    "stempel-oval": "width: 7.2rem; height: 4.4rem; padding: 0; font-size: 0.75rem;",
}


def picture_css(pictures: dict[str, str]) -> Markup:
    """CSS that puts the painted pictures in place. Without pictures FRITS looks the same,
    just with plain colours instead of painted ones."""

    def url(name: str) -> str:
        return f"url({pictures[name]})"

    rules = []
    if "schreibtisch-tag" in pictures:
        rules.append(f":root {{ --tisch-bild: {url('schreibtisch-tag')}; }}")
    if "feierabend-tisch" in pictures:
        rules.append(f":root {{ --feierabend-bild: {url('feierabend-tisch')}; }}")
    for href, name in NAV_SYMBOLS.items():
        if name in pictures:
            rules.append(
                f'nav a[href="{href}"]::before {{ display: inline-block; background-image: {url(name)}; }}'
            )
    for name, selector in STAMP_PICTURES.items():
        if name in pictures:
            rules.append(
                f"body {selector} {{ background: {url(name)} center / 100% 100% no-repeat;"
                f" border-color: transparent; {STAMP_SHAPES[name]} }}"
            )
    return Markup("\n".join(rules))


def mascot_or_picture(pictures: dict[str, str]):
    def mascot(mood: str) -> Markup:
        name = MOOD_PICTURES.get(mood)
        if name in pictures:
            # Fixed size in the HTML, so nothing jumps while the picture loads
            return Markup('<img class="fritte" src="{}" alt="" width="84" height="112">').format(
                pictures[name]
            )
        return mascot_markup(mood)

    return mascot


def mascot_line(key: str) -> tuple[str, str]:
    try:
        from frits.mascot import line

        data = line(key)
        return data["mood"], data["text"]
    except (ImportError, KeyError, FileNotFoundError):
        return FALLBACK_LINES.get(key, FALLBACK_LINES["welcome_back"])


def _sounds_dir():
    try:
        from frits.sounds import sounds_dir
    except ImportError:
        return None
    folder = sounds_dir()
    return folder if folder.is_dir() else None


def _music_moods() -> dict:
    try:
        from frits.sounds import MOODS
    except ImportError:
        return {}
    return MOODS


def _music_track(mood: str, path: str) -> str:
    try:
        from frits.sounds import track_for
    except ImportError:
        return "buero-block"
    return track_for(mood, path)


# ---------- formatting for templates ----------


def de_date(value: str | date | None) -> str:
    if not value:
        return ""
    day = date.fromisoformat(value[:10]) if isinstance(value, str) else value
    return day.strftime("%d.%m.%Y")


def de_number(value: Decimal | None) -> str:
    return "" if value is None else qty(value)


def _templates() -> Jinja2Templates:
    env = Environment(
        loader=PackageLoader("frits.web", "templates"),
        autoescape=select_autoescape(["html"]),
    )
    env.filters.update(eur=lambda v: eur(Decimal(v)) if v not in (None, "") else "", qty=de_number)
    env.filters["de_date"] = de_date
    env.filters["price_in"] = price_in
    env.filters["elster"] = elster_amount
    env.globals.update(
        mascot=mascot_markup,
        units=UNITS,
        customer_tax=CUSTOMER_TAX,
        countries=COUNTRIES,
        providers=PROVIDERS,
        supported=",".join(sorted(SUPPORTED)),
        im_browser=lambda: umgebung.IM_BROWSER,
        geraet=umgebung.geraet,
        info_i=info_i,
    )
    return Jinja2Templates(env=env)


def info_i(text, titel: str | None = None) -> Markup:
    """Marie (3.11.): what must be said but isn't needed every time hides behind a small
    "i". Only inline elements (span, button), so it may stand inside a sentence, a <p>, a
    label or a legend without breaking it. frits.js opens and closes it on a tap.
    text is escaped unless it is Markup (``info_i("<b>…</b>" | safe)``).
    Without a titel the button is called "Mehr dazu", and frits.js names it after the
    heading or sentence it stands in ("Mehr zu: Deine Unterlagen"), so a screen reader
    does not hear the same "Mehr dazu" many times (Nora, Runde 2)."""
    nr = f"info-{next(_INFO_NR)}"
    auto = Markup(" data-name-auto") if titel is None else ""
    return Markup(
        '<span class="info-i"><button type="button" class="info-i-knopf" aria-expanded="false"'
        ' aria-controls="{2}" title="{0}" aria-label="{0}"{3}>i</button>'
        '<span class="info-i-text" role="note" id="{2}">{1}</span></span>'
    ).format(titel or "Mehr dazu", text, nr, auto)


# every "i" gets its own id, so the button can name its text (aria-controls, Lena Runde 62)
_INFO_NR = itertools.count(1)


# ---------- the app ----------


def _stop_server() -> None:
    # Ask uvicorn to shut down the same way Ctrl+C does, a moment after the page is sent.
    threading.Timer(0.5, os.kill, args=(os.getpid(), signal.SIGINT)).start()


def kurzer_pfad(pfad: Path) -> str:
    """Ein Pfad so, wie ihn der Finder-Nutzer kennt: ~/Documents/FRITS statt /Users/fritz/..."""
    try:
        return "~/" + str(pfad.relative_to(Path.home()))
    except ValueError:
        return str(pfad)


def create_app(
    ws: Workspace | None = None,
    provider_factory: Callable[[Settings], object] | None = None,
    nlp_loader: Callable[[], object] | None = None,
    today: Callable[[], date] = date.today,
    stop: Callable[[], None] = _stop_server,
) -> FastAPI:
    ws = (ws or Workspace.default()).ensure()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        app.state.files.close()

    app = FastAPI(title="FRITS", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.token = secrets.token_urlsafe(32)
    app.state.flashes = []
    app.state.undo = None  # the last step that can still be taken back
    app.state.nlp = None
    app.state.tab_waiting = False  # a "FRITS ist aus" tab is waiting to come back
    app.state.loading_page = False  # the Mac app's loading page found FRITS
    app.state.files = ExitStack()
    templates = _templates()

    def settings() -> Settings:
        return Settings.load(ws.settings_file)

    def provider_for(current: Settings):
        if provider_factory:
            return provider_factory(current)
        if current.strict_local and current.provider != "ollama":
            raise ProviderError("Strikter Modus ist an: Es wird nur die lokale KI benutzt.")
        return make_provider(current.provider, current.models)

    def ai_ready(current: Settings) -> bool:
        """Can FRITS hand redacted text to an AI right now? (Ollama is checked when used.)"""
        if provider_factory or current.provider == "ollama":
            return True
        if current.strict_local or current.provider not in KEY_ENV:
            return False
        return bool(get_api_key(current.provider))

    nlp_lock = threading.Lock()

    def nlp():
        # Loaded once, also when the background warm-up (web.serve) and a first "Jetzt lesen"
        # ask at the same moment.
        with nlp_lock:
            if app.state.nlp is None:
                from frits.redact import load_ner

                app.state.nlp = (nlp_loader or load_ner)()
        return app.state.nlp

    app.state.nlp_laden = nlp

    def db():
        return store.connect(ws.db)

    def customers() -> list[Customer]:
        return load_customers(ws.customers)

    def customer_by(value: str | None) -> Customer | None:
        """Find a customer by note id or by the name printed on an invoice."""
        return next((c for c in customers() if value in (c.id, c.display_name, c.name)), None)

    def flash(
        text: str,
        kind: str = "ok",
        cue: str | None = None,
        stamp: str | None = None,
        undo: dict | None = None,
        link: tuple[str, str] | None = None,
        aktion: dict | None = None,
        feld: str | None = None,
        knopf: tuple[str, str, str, str] | None = None,
    ) -> None:
        """A short note on the next page. `stamp` puts an ink stamp on it, e.g. "Bezahlt".
        `undo` remembers how to take the step back and puts a "Rückgängig" button on the note:
        undo beats "Are you sure?" (people click OK by habit; a way back always works).
        `aktion` puts a way forward on the note (Steuer-Quest): {"url", "knopf", "felder",
        "link", "link_text"}; the note then stays until it is closed."""
        if undo:
            app.state.undo = undo
        mehr = ""
        if kind == "warnung" and len(text) > 160:
            # Lena (Runde 82/85): at 320×568 a long warning pushed its button under the tab
            # bar. The first sentence and the button stay in sight, the rest folds away.
            cut = text.find(". ", 40)
            if cut > 0:
                text, mehr = text[: cut + 1], text[cut + 2 :]
        note = {"text": text, "kind": kind, "cue": cue, "stamp": stamp, "undo": bool(undo)}
        note["mehr"] = mehr
        if link:
            note["link"], note["link_text"] = link
        note["aktion"] = aktion
        note["feld"] = feld  # the form field this note is about: marked red and focused
        # (form id, name, value, label): a button that sends that form again with name=value
        note["knopf"] = knopf
        app.state.flashes.append(note)

    app.state.hinweise = []  # small notes other parts add to any page, e.g. Fritte's cards

    def page(request: Request, name: str, **context) -> HTMLResponse:
        current = settings()
        flashes, app.state.flashes = app.state.flashes, []
        for hinweis in app.state.hinweise:
            flashes += hinweis(request.url.path, current)
        nav = context.pop("nav", None) or request.url.path  # which menu entry is lit
        context.update(
            request=request,
            token=app.state.token,
            settings=current,
            flashes=flashes,
            sounds=app.state.sounds_url if current.sound else None,
            music=_music_track(current.music, request.url.path),
            moods=_music_moods(),
            nav=nav,
            ai_on=ai_ready(current),
            beispiel_aktiv=beispiel.aktiv(ws),
        )
        return templates.TemplateResponse(request, name, context)

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    # Sounds and music, if that part of FRITS is installed
    app.state.sounds_url = None
    folder = _sounds_dir()
    if folder is not None:
        path = app.state.files.enter_context(as_file(folder))
        app.mount("/static/sounds", StaticFiles(directory=path), name="sounds")
        app.state.sounds_url = "/static/sounds/"
    static = app.state.files.enter_context(as_file(files("frits.web") / "static"))
    app.mount("/static", StaticFiles(directory=static), name="static")
    pictures = painted_pictures(static)
    templates.env.globals.update(
        mascot=mascot_or_picture(pictures),
        picture=pictures.get,
        picture_tag=picture_tag(static, pictures),
        salz=salz_oder_bild(pictures),
        zeichen=zeichen_oder_bild(pictures),
        picture_css=picture_css(pictures),
        karten_bild=karten_bild,
    )

    @app.middleware("http")
    async def only_this_computer(request: Request, call_next):
        # A web page can make the browser talk to 127.0.0.1 under a different name
        # (DNS rebinding). FRITS only answers when it's called by its real name.
        host = (request.headers.get("host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost", "testserver"):
            return HTMLResponse("FRITS antwortet nur auf diesem Computer.", status_code=403)
        return await call_next(request)

    @app.exception_handler(StarletteHTTPException)
    async def friendly_error(request: Request, exc: StarletteHTTPException):
        """Plain words instead of {"detail": "Not Found"}."""
        ziel = (exc.headers or {}).get("Location")
        if 300 <= exc.status_code < 400 and ziel:
            return RedirectResponse(ziel, status_code=exc.status_code)
        if exc.status_code == 404:
            titel, text = (
                "Diese Seite gibt es nicht",
                ("Vielleicht ist sie umgezogen, oder der Link war nicht ganz vollständig."),
            )
        elif exc.status_code == 403:
            titel, text = "Das hat nicht geklappt", str(exc.detail)
        else:
            titel, text = "Das hat nicht geklappt", "Versuch es gleich noch einmal."
        response = page(request, "fehler.html", titel=titel, text=text)
        response.status_code = exc.status_code
        return response

    @app.exception_handler(OverflowError)
    async def zu_grosse_zahl(request: Request, exc: OverflowError):
        """Lena (Runde 74/75): /reminders/-99999999999999999999/pdf and the like ended in an
        OverflowError (500), SQLite stores at most 19 digits. Such a number is never a real
        entry, so it is a missing page."""
        response = page(
            request,
            "fehler.html",
            titel="Diese Seite gibt es nicht",
            text="Vielleicht ist sie umgezogen, oder der Link war nicht ganz vollständig.",
        )
        response.status_code = 404
        return response

    def _jahr(year: int) -> int:
        """A year FRITS can make sense of; anything else (0, -1, 1_000) is a missing page and
        never writes files (Lena Runde 75)."""
        if not 2000 <= year <= today().year + 1:
            raise HTTPException(404)
        return year

    @app.exception_handler(RequestValidationError)
    async def wrong_address(request: Request, exc: RequestValidationError):
        """A typo in an address (e.g. /steuer/abc) is a missing page, not a JSON error."""
        if request.method != "GET":
            return await request_validation_exception_handler(request, exc)
        response = page(
            request,
            "fehler.html",
            titel="Diese Seite gibt es nicht",
            text="Vielleicht ist sie umgezogen, oder der Link war nicht ganz vollständig.",
        )
        response.status_code = 404
        return response

    async def check_token(request: Request) -> None:
        form = await request.form()
        if not secrets.compare_digest(str(form.get("token", "")), app.state.token):
            raise HTTPException(403, "Ungültiges Formular. Bitte lade die Seite neu.")

    guarded = [Depends(check_token)]

    # ----- Heute -----

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        conn = db()
        current = settings()
        if not current.setup_done and (not current.is_complete or current.setup_schritt):
            # Mid-setup (Tester 28.11.: a reload in step 5 skipped steps 5 to 10, so a
            # tradesman with 19 % VAT stayed a Kleinunternehmer): back to the step he was on.
            schritt = current.setup_schritt if current.setup_schritt in setup.STEPS else "welcome"
            return back(f"/setup/{schritt}")
        drafts = _open_drafts(conn, current, today().year)
        invoices = list_invoices(conn, today())
        # A reminder with a new due date that hasn't passed yet: nothing to do until then,
        # so Heute doesn't ask for the same reminder again (seen in the Beispiel-Werkstatt).
        overdue = [
            i
            for i in invoices
            if i["status"] == "überfällig"
            and not (i["reminded_until"] and i["reminded_until"] >= today().isoformat())
        ]
        waiting = _inbox_files(ws)
        check_me = _check_me_files(ws)
        receipts = open_receipts(conn)
        if not current.is_complete:
            moment = ("welcome", "Hallo! Bevor wir loslegen: Trag kurz deine Angaben ein.")
        elif drafts or check_me:
            moment = mascot_line("needs_you" if check_me else "draft_ready")
            ready = sum(1 for d in drafts if d["ready"])
            if not check_me and ready < len(drafts):
                moment = (
                    moment[0],
                    "Da liegt ein Entwurf, der noch etwas von dir braucht. Schau ihn dir an, "
                    "wenn es dir passt."
                    if len(drafts) == 1
                    else "Da liegen Entwürfe, die noch etwas von dir brauchen. Schau sie dir "
                    "an, wenn es dir passt."
                    if ready == 0
                    else f"{ready} von {len(drafts)} Entwürfen sind fertig, die anderen brauchen "
                    "noch etwas von dir.",
                )
            elif not check_me and len(drafts) > 1:
                moment = (
                    moment[0],
                    f"Deine {len(drafts)} Entwürfe sind fertig. Schau sie dir an, wenn es dir passt.",
                )
        else:
            # Nothing written or filed yet: no "seit letztem Mal" on the very first visit (Lena)
            fresh = not invoices and not receipts and not waiting
            moment = mascot_line("first_visit" if fresh else "welcome_back")
        naechstes = _naechstes(current, check_me, waiting, drafts, overdue, receipts)
        quest_auftrag = None
        if not naechstes:
            # Nothing on the work desk: the Steuer-Quest may have the next real step (it is
            # tax paperwork too). A hiccup in the quest never breaks Heute.
            frage = getattr(app.state, "quest_auftrag", None)
            try:
                quest_auftrag = frage(conn) if frage else None
            except Exception:  # noqa: BLE001
                quest_auftrag = None
            if quest_auftrag:
                naechstes = "quest"
            nie_gespielt = frage is None or (quest_auftrag or {}).get("art") == "start"
            if not invoices and not waiting and nie_gespielt:
                # Brand new (Tester 28.11.: Heute showed "Steuer 2025: Leg los" first): the
                # first invoice is what FRITS is for. Someone already playing the quest keeps it.
                naechstes = "erste"
        probier = beispiel.rundgang(ws, conn)
        if probier:
            # Kim's example workshop: Fritte is the guide, the list below says what to try
            offen = sum(1 for p in probier if not p["fertig"])
            if offen == len(probier):
                moment = (
                    "welcome",
                    (
                        "Das ist Kims Werkstatt, alles ausgedacht. Unten steht, was du "
                        "ausprobieren kannst. Kaputt machen kannst du nichts."
                    ),
                )
            elif offen:
                moment = ("welcome", f"Gut gemacht! Noch {offen} Sachen zum Ausprobieren.")
            else:
                moment = ("done", "Du hast alles ausprobiert! Bereit für deine eigene Werkstatt?")
        return page(
            request,
            "home.html",
            naechstes=naechstes,
            probier=probier,
            beispiel_moeglich=naechstes in ("angaben", "erste") and beispiel.ist_leer(ws, conn),
            quest_auftrag=quest_auftrag,
            drafts=drafts,
            overdue=overdue,
            open_count=sum(1 for i in invoices if i["status"] in ("offen", "überfällig")),
            waiting=waiting,
            check_me=check_me,
            receipts=receipts,
            mood=moment[0],
            moment=moment[1],
            ai_ready=ai_ready(current),
            f=haustier.ansehen(conn, today(), fritte_datei(ws.root), current.vorsatz)
            if current.haustier
            else None,
            liste=aufgaben.liste(conn, today()),
            liste_rest=_liste_rest(),
            heute=today().isoformat(),
            karten_uebrig=aufgaben.karten_uebrig(conn, today()) if current.haustier else 0,
            # after ansehen() above, which notices today's new paperwork
            tagesziel=tagesziel.zaehlen(conn, today()) if current.haustier else None,
            pro_tag=aufgaben.PRO_TAG,
        )

    def _naechstes(current, check_me, waiting, drafts, overdue, receipts) -> str:
        """The one step Heute puts first, with the page's only primary button.

        A single clear next step beats a page of equal boxes (Hick's law, "one primary action"):
        Fritz sees what to do now, the rest waits quietly below. Order: what blocks everything
        (own details, a file FRITS could not read), then money coming in, then receipts.
        "" means nothing is urgent, and Heute says so.
        """
        if not current.is_complete:
            return "angaben"
        if check_me:
            return "ansehen"
        if waiting and ai_ready(current):
            return "lesen"
        if drafts:
            return "entwurf"
        if overdue:
            return "erinnern"
        if receipts:
            return "beleg"
        return ""

    # ----- Deine Liste (on Heute) -----

    app.state.liste_rest = ""  # points that didn't fit, shown again in the field once

    def _liste_rest() -> str:
        rest, app.state.liste_rest = app.state.liste_rest, ""
        return rest

    def _punkt_text(text: str) -> str:
        return text if len(text) <= 60 else text[:59].rstrip() + "…"

    @app.post("/aufgaben", dependencies=guarded)
    async def aufgaben_neu(request: Request):
        """Typed text becomes points: split here; one long sentence by the AI, redacted."""
        from frits.redact import LeakError

        text = str((await request.form()).get("text", "")).strip()
        punkte = aufgaben.aufteilen(text)
        if not punkte:
            flash("Schreib einfach auf, was ansteht. Jede Zeile wird ein Punkt.")
            return back("/#liste")
        current = settings()
        ki = ""
        if aufgaben.braucht_ki(punkte) and ai_ready(current):
            try:
                people = [*customers(), current.owner] if current.name else customers()
                punkte = aufgaben.ki_aufteilen(
                    text,
                    provider_for(current),
                    people,
                    nlp(),
                    protokoll=lambda usage, sha: store.log_ai_call(db(), None, usage, sha),
                )
                ki = " Die KI hat deinen Satz aufgeteilt, die Namen waren vorher geschwärzt."
            except LeakError:
                ki = " Aufgeteilt habe ich ihn nicht: Da war etwas, das ich nicht sicher schwärzen konnte."
            except (ProviderError, RuntimeError, ValueError):
                ki = " Die KI war gerade nicht erreichbar, also steht er als ein Punkt da."
        conn = db()
        neu, rest = aufgaben.hinzufuegen(conn, punkte, today())
        if rest:
            app.state.liste_rest = "\n".join(rest)
            flash(
                (f"{neu} von {neu + len(rest)} Punkten stehen auf der Liste. " if neu else "")
                + f"Mehr als {aufgaben.MAX_OFFEN} offene Punkte helfen nicht. "
                "Der Rest wartet unten im Feld." + ki
            )
        elif neu:
            flash(
                ("1 Punkt steht" if neu == 1 else f"{neu} Punkte stehen") + " auf der Liste." + ki
            )
        else:
            flash("Das steht schon auf deiner Liste.")
        return back("/#liste")

    @app.post("/aufgaben/{pid}/abhaken", dependencies=guarded)
    async def aufgabe_abhaken(request: Request, pid: int):
        ziel = str((await request.form()).get("back") or "")
        if not ziel.startswith("/") or ziel.startswith("//"):
            ziel = "/#liste"
        conn = db()
        current = settings()
        text = aufgaben.text_von(conn, pid)
        ergebnis = aufgaben.abhaken(conn, pid, today(), spiel=current.haustier)
        if ergebnis is None or text is None:
            return back(ziel)
        if ergebnis == "karte":
            uebrig = aufgaben.karten_uebrig(conn, today())
            nachsatz = (
                " Für Fritte liegt eine Karte bereit."
                if uebrig
                else " Für Fritte liegt eine Karte bereit, das war die letzte für heute."
            )
        elif ergebnis == "voll":
            nachsatz = (
                f" Fürs Spiel zählen {aufgaben.PRO_TAG} am Tag, der Rest ist einfach gut erledigt."
            )
        else:
            nachsatz = ""
        flash(f"Erledigt: {_punkt_text(text)}.{nachsatz}", cue="done")
        return back(ziel)

    @app.post("/aufgaben/{pid}/zurueck", dependencies=guarded)
    def aufgabe_zurueck(pid: int):
        conn = db()
        if aufgaben.zuruecknehmen(conn, pid):
            flash("Wieder offen. Eine Karte, die noch wartete, ist mit weg.")
        return back("/#liste")

    @app.post("/aufgaben/{pid}/streichen", dependencies=guarded)
    def aufgabe_streichen(pid: int):
        conn = db()
        aufgaben.vorbereiten(conn)
        row = conn.execute(
            "SELECT id, text, erstellt, erledigt FROM aufgaben WHERE id = ? AND erledigt IS NULL",
            (pid,),
        ).fetchone()
        if row:  # only open points: a ticked one is taken back with "noch nicht erledigt"
            aufgaben.streichen(conn, pid)
            flash(
                f"Gestrichen: {_punkt_text(row[1])}.", undo={"kind": "aufgabe", "row": tuple(row)}
            )
        return back("/#liste")

    @app.post("/inbox/process", dependencies=guarded)
    def process_inbox():
        return read_inbox("/")

    def read_inbox(target: str, after_upload: bool = False) -> RedirectResponse:
        """Read everything waiting in the inbox: redact here, then the AI sees placeholders only."""
        from frits.pipeline import process_file

        current = settings()
        files_waiting = _inbox_files(ws)
        if not files_waiting:
            flash("Der Eingang ist leer. Zieh eine Notiz, E-Mail oder ein Foto auf das Feld.")
            return back(target)
        try:
            provider = provider_for(current)
            model = nlp()
        except (ProviderError, RuntimeError) as exc:
            if after_upload:
                # Fritz just handed something over: keep him where he is, the file is safe.
                flash(f"{exc} Die Datei liegt sicher im Eingang.", "error")
                return back(target)
            flash(str(exc), "error")
            return back("/settings" if isinstance(exc, ProviderError) else target)
        counts = {"drafted": 0, "check-me": 0, "receipt": 0, "frueher": 0, "skipped": 0}
        drafted: list[int] = []
        earlier: list[str] = []
        for path in files_waiting:
            outcome = process_file(path, ws, current, provider, model, today())
            counts[outcome.status] += 1
            if outcome.draft_id:
                drafted.append(outcome.draft_id)
            if outcome.staged:
                earlier.append(outcome.staged)
                flash(
                    f"{_upload_name(path)}: Das ist deine eigene Rechnung von früher, keine "
                    "Ausgabe. Ich habe sie ohne KI gelesen.",
                    link=(f"/invoices?frueher={outcome.staged}#frueher", "Prüfen und nachtragen"),
                )
            if outcome.status == "check-me" and path.exists():
                flash(f"{path.name}: {outcome.message}", "error")
                break  # e.g. the AI isn't reachable: the next files would fail the same way
            if outcome.status == "check-me":
                flash(
                    f"{path.name}: {outcome.message}", link=("/check-me", "Ansehen und einordnen")
                )
            if outcome.status == "skipped" and outcome.link:
                flash(f"{_upload_name(path)}: {outcome.message}", link=outcome.link)
            elif outcome.status == "skipped" and outcome.sha256:
                text, link = where_known(db(), outcome.sha256)
                flash(f"{_upload_name(path)}: {text}", link=link)
        parts = []
        if counts["drafted"]:
            parts.append(
                "1 neuer Entwurf"
                if counts["drafted"] == 1
                else f"{counts['drafted']} neue Entwürfe"
            )
        if counts["receipt"]:
            parts.append("1 Beleg" if counts["receipt"] == 1 else f"{counts['receipt']} Belege")
        if counts["frueher"]:
            parts.append(
                "1 Rechnung von früher"
                if counts["frueher"] == 1
                else f"{counts['frueher']} Rechnungen von früher"
            )
        if counts["check-me"]:
            parts.append(f"{counts['check-me']} zum Prüfen")
        if parts or not counts["skipped"]:  # known files already said where they are
            flash("Fertig gelesen: " + (", ".join(parts) or "nichts Neues") + ".", cue="done")
        if target == "/" and not counts["check-me"]:
            # Exactly one thing to do next? Then go there instead of making Fritz look for it.
            if len(drafted) == 1 and not counts["receipt"] and not earlier:
                return back(f"/drafts/{drafted[0]}")
            if len(earlier) == 1 and not drafted and not counts["receipt"]:
                return back(f"/invoices?frueher={earlier[0]}#frueher")
            if (
                counts["receipt"]
                and not drafted
                and not earlier
                and (waiting := open_receipts(db()))
            ):
                # the one just read, not an older one still waiting
                return back(f"/expenses?receipt={waiting[-1]['id']}#neu")
        return back(target)

    @app.post("/open/{folder}", dependencies=guarded)
    async def open_folder(request: Request, folder: str):
        places = {
            "inbox": ws.inbox,
            "invoices": ws.invoices,
            "quotes": ws.quotes,
            "customers": ws.customers,
            "check-me": ws.check_me,
            "home": ws.root,
        }
        if folder not in places or not system.open_path(places[folder]):
            flash(f"Den Ordner findest du hier: {places.get(folder, ws.root)}")
        target = str((await request.form()).get("back") or "")
        if target.startswith("/") and not target.startswith("//"):
            return back(target)
        return back("/" if folder != "customers" else "/customers")

    @app.post("/inbox/upload", dependencies=guarded)
    async def inbox_upload(request: Request):
        """Files dropped or pasted into the browser land in the inbox folder, as if dragged
        there in Finder. Pasted text becomes a small note file."""
        form = await request.form()
        target = _local(form.get("back"))
        saved, problems = await _saved_uploads(form, ws.inbox)
        if saved and "lesen_lassen" in form and settings().auto_read and not problems:
            # Dropped on Heute: read right away (Einstellungen › KI can switch that off).
            return read_inbox(target, after_upload=True)
        if saved:
            names = ", ".join(p.name for p in saved)
            if ai_ready(settings()):
                flash(f"Im Eingang: {names}. Drück „Jetzt lesen lassen“, wenn du so weit bist.")
            else:
                # Not green and not a dead end (tester Leonie, 28.11.): without an AI nothing
                # will read it, so offer to look at it and write the invoice by hand.
                flash(
                    f"Im Eingang: {names}. Ohne KI lese ich es nicht von selbst. "
                    "Schau es dir an und trag es selbst ein, das geht auch ohne KI.",
                    "warn",
                    knopf=("inbox-selbst", "action", "selbst", "Ansehen und selbst eintragen"),
                )
        for problem in problems:
            flash(problem, "error")
        if not saved and not problems:
            flash("Es kam nichts an. Zieh eine Datei auf das Feld oder füg Text ein.", "error")
        return back(target)

    def _check_me_aufraeumen(conn) -> None:
        """A file that already lies in the Steuer-Quest needs no decision: put it away."""
        for path in sorted(ws.check_me.iterdir()):
            if not path.is_file() or path.name.endswith(".grund.txt") or path.name.startswith("."):
                continue
            jahr = _in_der_steuer_quest(conn, path)
            if jahr:
                _check_me_done(path, "steuer")
                flash(f"{path.name} liegt schon in der Steuer-Quest {jahr}. Ich habe es weggelegt.")

    @app.get("/check-me", response_class=HTMLResponse)
    def check_me_page(request: Request):
        conn = db()
        _check_me_aufraeumen(conn)
        return page(request, "check_me.html", files=_check_me_files(ws, conn))

    def _check_me_file(name) -> Path:
        path = (ws.check_me / Path(str(name or "")).name).resolve()
        if not path.is_file() or ws.check_me.resolve() not in path.parents:
            raise HTTPException(404)
        if path.name.endswith(".grund.txt"):
            raise HTTPException(404)
        return path

    @app.get("/check-me/datei")
    def check_me_file(name: str = ""):
        """Look at the file first, here on this computer, to decide where it belongs."""
        return FileResponse(_check_me_file(name), content_disposition_type="inline")

    def _check_me_done(path: Path, status: str) -> tuple[Path, int]:
        """Move a file out of "Zum Prüfen" into "erledigt" and note what it became."""
        from frits.pipeline import _move, file_hash

        conn = db()
        digest = file_hash(path)
        path.with_name(path.name + ".grund.txt").unlink(missing_ok=True)
        target = _move(path, ws.done)
        row = conn.execute("SELECT id FROM jobs WHERE sha256 = ?", (digest,)).fetchone()
        if row:
            conn.execute(
                "UPDATE jobs SET status = ?, filename = ? WHERE id = ?",
                (status, target.name, row["id"]),
            )
            return target, row["id"]
        return target, store.add_job(conn, digest, target.name, status)

    @app.post("/check-me/beleg", dependencies=guarded)
    async def check_me_receipt(request: Request):
        """It's a ticket or a receipt: enter it on Ausgaben. FRITS reads amount and date here,
        no AI involved, so nothing has to be redacted."""
        path = _check_me_file((await request.form()).get("name"))
        _, job_id = _check_me_done(path, "receipt")
        flash(
            "Als Beleg übernommen. Ich lese ihn hier auf deinem Computer, ohne KI. "
            "Bitte prüfen und speichern."
        )
        return back(f"/expenses?receipt={job_id}#neu")

    @app.post("/check-me/notfall", dependencies=guarded)
    async def check_me_chat(request: Request):
        """A letter or a notice: open it in the chat, redacted, to understand it. If something
        can't be redacted safely, the chat opens anyway with the file waiting in it.
        The file stays under "Zum Prüfen" until Fritz puts it away."""
        path = _check_me_file((await request.form()).get("name"))
        key, problems = await run_in_threadpool(app.state.notfall_mit_datei, path, path.name)
        for p in problems:
            flash(p, "warn" if key else "error")
        if key is None:
            return back("/check-me")
        return back(f"/chat/{key}#unterlagen")

    @app.post("/inbox/selbst", dependencies=guarded)
    def inbox_by_hand():
        """Without an AI the inbox would wait forever (testers Ahmet and Jule, 2026-11-28): the
        files go to "Bitte einmal ansehen", where Fritz can look at each one and write the
        invoice or the receipt himself, or put it away. "Nochmal versuchen" brings it back later."""
        from frits.pipeline import _move

        moved = 0
        for path in _inbox_files(ws):
            target = _move(path, ws.check_me)
            target.with_name(target.name + ".grund.txt").write_text(
                "Noch keine KI verbunden. Schau sie dir an und mach selbst eine Rechnung oder "
                "einen Beleg daraus, oder leg sie weg.",
                encoding="utf-8",
            )
            moved += 1
        if moved:
            flash(
                f"{moved} {'Datei liegt' if moved == 1 else 'Dateien liegen'} jetzt hier zum Ansehen."
            )
        return back("/check-me" if moved else "/")

    @app.post("/check-me/weglegen", dependencies=guarded)
    async def check_me_away(request: Request):
        path = _check_me_file((await request.form()).get("name"))
        target, _ = _check_me_done(path, "check-me-ignored")
        flash(f"Verworfen. {target.name} liegt jetzt im Ordner „erledigt“ und zählt nirgends mit.")
        return back("/check-me")

    @app.post("/check-me/retry", dependencies=guarded)
    async def check_me_retry(request: Request):
        name = (await request.form()).get("name", "")
        path = ws.check_me / Path(str(name)).name
        if not path.is_file():
            raise HTTPException(404)
        from frits.pipeline import _move, file_hash

        conn = db()
        conn.execute(
            "DELETE FROM jobs WHERE sha256 = ? AND status = 'check-me'", (file_hash(path),)
        )
        path.with_name(path.name + ".grund.txt").unlink(missing_ok=True)
        _move(path, ws.inbox)
        flash(f"{path.name} liegt wieder im Eingang.")
        return back("/")

    # ----- Entwürfe -----

    @app.get("/drafts", response_class=HTMLResponse)
    def drafts_page(request: Request):
        return page(request, "drafts.html", drafts=_open_drafts(db(), settings(), today().year))

    @app.post("/drafts/new", dependencies=guarded)
    async def drafts_new(request: Request):
        form = await request.form()
        kind = "quote" if form.get("kind") == "quote" else "invoice"
        customer = customer_by(str(form.get("customer", "")))
        conn = db()
        # Paul (Runde 2): Jeder Klick auf „+ Neue Rechnung“ ließ einen leeren Entwurf liegen.
        # Ein leerer Entwurf von Hand wird wieder benutzt statt einen zweiten anzulegen.
        for row in conn.execute(
            "SELECT id, data FROM drafts WHERE status = 'draft' AND job_id IS NULL ORDER BY id DESC"
        ):
            alt = Draft.from_json(row["data"])
            leer = not (alt.lines or alt.customer_id or alt.customer_name)
            if alt.source_file == "von Hand" and alt.kind == kind and leer:
                set_customer(alt, customer)
                save_draft(conn, row["id"], alt)
                return back(f"/drafts/{row['id']}")
        draft = Draft(None, None, None, [], [], [], "von Hand", kind=kind)
        set_customer(draft, customer)
        return back(f"/drafts/{new_draft(conn, draft)}")

    @app.get("/drafts/{draft_id}", response_class=HTMLResponse)
    def draft_page(request: Request, draft_id: int):
        conn = db()
        try:
            draft, row = load_draft(conn, draft_id)
        except BillingError:
            raise HTTPException(404) from None
        current = settings()
        job = None
        original = None
        if row["job_id"]:
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
            source = ws.done / draft.source_file
            if source.is_file():
                try:
                    original = extract_text(source).text
                except IngestError:
                    original = None
        problems, limit_warnings, limit_blocked = [], [], False
        if row["status"] == "draft":
            problems = blockers(draft, current)
            if draft.kind != "quote":
                extra, limit_warnings = limit_check(
                    conn, current, today().year, draft_totals(draft, current).net
                )
            else:
                extra = quote_limit_problems(conn, current, today().year)
            problems += extra
            limit_blocked = bool(extra)
        return page(
            request,
            "draft.html",
            draft=draft,
            row=row,
            sums=draft_totals(draft, current),
            period=service_period(draft.lines),
            problems=problems,
            limit_warnings=limit_warnings,
            limit_blocked=limit_blocked,
            vat_rates=DOMESTIC_RATES,
            draft_hints=_draft_hints(draft, customer_by(draft.customer_id)),
            customers=customers(),
            original=original,
            sent_text=job["sent_text"] if job else None,
        )

    @app.post("/drafts/{draft_id}", dependencies=guarded)
    async def draft_save(request: Request, draft_id: int):
        form = await request.form()
        conn = db()
        action = form.get("action", "save")
        if action == "answer":
            return draft_answer(draft_id, str(form.get("answers") or ""))
        try:
            draft, _ = load_draft(conn, draft_id)
            _apply_form(draft, form, customer_by, settings())
            save_draft(conn, draft_id, draft)
        except BillingError as exc:
            flash(str(exc), "error", feld=getattr(exc, "feld", None))
            return back(f"/drafts/{draft_id}")
        current = settings()
        if action == "approve":
            try:
                number, _ = approve(conn, draft_id, current, ws.invoices, today())
            except BillingError as exc:
                flash(str(exc), "error")
                return back(f"/drafts/{draft_id}")
            row = conn.execute("SELECT job_id FROM drafts WHERE id = ?", (draft_id,)).fetchone()
            if row["job_id"]:
                from frits.pipeline import forget_mapping

                forget_mapping(ws, row["job_id"])
            flash(
                f"Rechnung {number} ist fertig. Ein Punkt weniger im Kopf.",
                cue="rechnung",
                stamp="Fertig",
            )
            late = ustva.late_notice(ws.db, current, number, today())
            if late:
                flash(late, "error")
            return back(f"/invoices#r-{number}")
        if action == "quote":
            try:
                number, _ = create_quote(conn, draft, current, ws.quotes, today())
            except BillingError as exc:
                flash(str(exc), "error")
                return back(f"/drafts/{draft_id}")
            discard_draft(conn, draft_id)
            flash(f"Angebot {number} ist fertig.", cue="done", stamp="Fertig")
            return back(f"/quotes#a-{number}")
        flash("Gespeichert.")
        return back(f"/drafts/{draft_id}")

    def draft_answer(draft_id: int, answers: str):
        """The answers to "Fragen an dich", in Fritz's words: the AI reads the note again."""
        from frits.pipeline import AnswerError, answer_questions

        if not answers.strip():
            flash("Schreib deine Antworten in das Feld unter den Fragen.", "error")
            return back(f"/drafts/{draft_id}#fragen")
        current = settings()
        try:
            answer_questions(db(), ws, current, provider_for(current), nlp(), draft_id, answers)
        except (AnswerError, ProviderError, RuntimeError, BillingError) as exc:
            flash(str(exc), "error")
            return back(f"/drafts/{draft_id}#fragen")
        flash(
            "Neu vorgeschlagen, mit deinen Antworten. Bitte schau die Positionen noch einmal an.",
            cue="done",
        )
        return back(f"/drafts/{draft_id}")

    @app.post("/drafts/{draft_id}/discard", dependencies=guarded)
    def draft_discard(draft_id: int):
        try:
            discard_draft(db(), draft_id)
            flash(
                "Entwurf verworfen. Es wurde keine Nummer verbraucht.",
                undo={"kind": "draft", "id": draft_id},
            )
        except BillingError as exc:
            flash(str(exc), "error")
        return back("/drafts")

    # ----- Rechnungen -----

    @app.get("/invoices", response_class=HTMLResponse)
    def invoices_page(request: Request, frueher: str | None = None):
        staged = staged_review(frueher) if frueher else None
        if frueher and staged is None:
            flash("Das Dokument ist nicht mehr da. Zieh es bitte noch einmal auf das Feld.")
        alle = list_invoices(db(), today())
        offen = [i for i in alle if i["status"] in ("offen", "überfällig")]
        return page(
            request,
            "invoices.html",
            invoices=alle,
            # Tester Paul (2026-11-28): „Wie viel ist noch offen?“ stand nirgends
            offen_anzahl=len(offen),
            offen_summe=sum((Decimal(str(i["gross"])) for i in offen), Decimal(0)),
            ueberfaellig=sum(1 for i in offen if i["status"] == "überfällig"),
            credits=gutschriften.listing(db()),
            today_iso=today().isoformat(),
            earlier_tax=EARLIER_TAX,
            earlier_default="klein" if settings().tax_mode != "regelbesteuerung" else "19",
            staged=staged,
            waiting_earlier=waiting_earlier(frueher),
        )

    # An old invoice dropped on the page waits in ws.staging/<token>/ while Fritz checks
    # what FRITS read from it: the file itself and "gelesen.json" with the guesses.

    def staged_folder(token: str | None, strict: bool = True) -> Path | None:
        """The waiting folder for `token`. A token that isn't one FRITS made is refused
        (400) when `strict`; a well-formed one that is gone (entered, discarded, older than a
        day) gives None."""
        if not token or not STAGED_TOKEN.fullmatch(token):
            if strict:
                raise HTTPException(400, "Dieses Dokument kenne ich nicht.")
            return None
        root = ws.staging.resolve()
        folder = (root / token).resolve()
        if folder.parent != root or not (folder / "gelesen.json").is_file():
            return None
        return folder

    def staged_file(folder: Path) -> Path | None:
        found = json.loads((folder / "gelesen.json").read_text(encoding="utf-8"))
        name = found.get("datei")
        path = (folder / name).resolve() if name else None
        return path if path and path.parent == folder and path.is_file() else None

    def staged_review(token: str) -> dict | None:
        """What the invoices page shows next to the prefilled form."""
        folder = staged_folder(token, strict=False)
        if folder is None:
            return None
        found = json.loads((folder / "gelesen.json").read_text(encoding="utf-8"))
        fields = found.get("felder") or {}
        original = staged_file(folder)
        suffix = original.suffix.lower() if original else ""
        missing = [(key, label) for key, label in EARLIER_NEEDED if not fields.get(key)]
        names = [label for _, label in missing]
        bezahlt, paid = _earlier_paid_guess(fields)
        return {
            "bezahlt": bezahlt,
            "paid": paid,
            "von_heute": found.get("job") is not None,
            "schon": fields.get("number") if already_entered(fields.get("number")) else None,
            "token": token,
            "datei": original.name if original else None,
            "zeigen": "pdf" if suffix == ".pdf" else "bild" if suffix in IMAGE_TYPES else None,
            "ablegen": suffix == ".pdf",
            "felder": fields,
            "fehlt": (", ".join(names[:-1]) + " und " + names[-1])
            if len(names) > 1
            else "".join(names),
            # Nothing else missing but the day the money came: the cursor waits there.
            "fokus": missing[0][0] if missing else "paid" if bezahlt == "ja" and not paid else None,
        }

    def already_entered(number: str | None) -> bool:
        return bool(
            number and db().execute("SELECT 1 FROM invoices WHERE number = ?", (number,)).fetchone()
        )

    def _earlier_paid_guess(fields: dict) -> tuple[str, str]:
        """("ja"/"nein"/"", day) for "Schon bezahlt?": an old invoice past its due day was
        almost surely paid long ago, so "Ja" is chosen, with the due day as a first guess.
        The day is left empty where a wrong guess could matter: when it would fall into
        another year than the invoice (EÜR counts the year the money came) or when VAT is due
        when paid (Ist-Versteuerung)."""
        try:
            issued = date.fromisoformat(fields.get("issue_date") or "")
        except ValueError:
            return "", ""
        current = settings()
        try:
            due = date.fromisoformat(fields.get("due_date") or "")
        except ValueError:
            due = issued + timedelta(days=current.payment_days)
        if due >= today():
            return "nein", ""
        ist = current.vat_basis == "ist" and fields.get("tax") not in (None, "klein")
        if due.year != issued.year or ist:
            return "ja", ""
        return "ja", due.isoformat()

    def waiting_earlier(shown: str | None) -> list[dict]:
        """Old invoices that came in through Heute and still wait to be entered."""
        if not ws.staging.is_dir():
            return []
        found = []
        for folder in sorted(ws.staging.iterdir(), key=lambda p: p.stat().st_mtime):
            if folder.name == shown or not STAGED_TOKEN.fullmatch(folder.name):
                continue
            try:
                data = json.loads((folder / "gelesen.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("job") is not None:
                found.append({"token": folder.name, "datei": data.get("datei") or "Dokument"})
        return found

    def _from_heute(folder: Path) -> bool:
        try:
            data = json.loads((folder / "gelesen.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return data.get("job") is not None

    def tidy_staging() -> None:
        """Old invoices dropped on Rechnungen and neither entered nor discarded don't stay
        longer than a day. Those that came in through Heute wait until Fritz decides: he
        handed them over once and shouldn't have to again."""
        if not ws.staging.is_dir():
            return
        cutoff = time.time() - 24 * 3600
        for folder in ws.staging.iterdir():
            try:
                if folder.is_dir() and not folder.is_symlink() and folder.stat().st_mtime < cutoff:
                    if _from_heute(folder):
                        continue
                    shutil.rmtree(folder)
                elif folder.stat().st_mtime < cutoff:
                    folder.unlink()
            except OSError:
                continue

    @app.post("/invoices/frueher/lesen", dependencies=guarded)
    async def invoice_earlier_read(request: Request):
        """An old invoice dropped, picked or pasted: read here on this computer (OCR for
        photos, no AI) and shown in the form for checking. Nothing is entered yet."""
        tidy_staging()
        form = await request.form()
        uploads = [u for u in form.getlist("files") if getattr(u, "filename", None)]
        text = str(form.get("text") or "").strip()
        if not uploads and not text:
            flash("Es kam nichts an. Zieh die alte Rechnung auf das Feld oder füg sie ein.")
            return back("/invoices#frueher")
        token = secrets.token_urlsafe(16)
        folder = ws.staging / token
        folder.mkdir(parents=True)
        original = None
        try:
            if uploads:
                original = await _save_upload(uploads[0], folder)
                if len(uploads) > 1:
                    flash("Ich habe nur die erste Datei gelesen. Die anderen zieh bitte einzeln.")
                text = extract_text(original).text
            elif len(text) > MAX_PASTED_TEXT:
                raise IngestError("Der eingefügte Text ist sehr lang. Bitte leg ihn als Datei ab.")
        except IngestError as exc:
            if original is None:
                shutil.rmtree(folder, ignore_errors=True)
                flash(f"{exc} Trag die Rechnung einfach unten selbst ein.", "error")
                return back("/invoices#frueher")
            text = ""  # kept as the original; Fritz types what's on it
            flash(f"{exc} Trag die Angaben bitte selbst ein, das Original lege ich dazu.")
        except RuntimeError as exc:  # e.g. the OCR program is missing
            shutil.rmtree(folder, ignore_errors=True)
            flash(str(exc), "error")
            return back("/invoices#frueher")
        current = settings()
        fields = (
            frueher.lesen(text, (current.name, current.company, current.address), today())
            if text
            else {}
        )
        if already_entered(fields.get("number")):
            shutil.rmtree(folder, ignore_errors=True)
            number = fields["number"]
            flash(
                f"Rechnung {number} ist schon nachgetragen. Du musst nichts mehr tun.",
                link=(f"/invoices#r-{number}", "Zur Rechnung"),
            )
            return back("/invoices")  # the note sits at the top: start there, in sight
        frueher.merken(folder, original.name if original else None, fields)
        return back(f"/invoices?frueher={token}#frueher")

    @app.get("/invoices/frueher/{token}/original")
    def invoice_earlier_original(token: str):
        folder = staged_folder(token)
        path = staged_file(folder) if folder else None
        if path is None or (
            path.suffix.lower() != ".pdf" and path.suffix.lower() not in IMAGE_TYPES
        ):
            raise HTTPException(404)
        return FileResponse(path, content_disposition_type="inline")

    @app.post("/invoices/frueher/verwerfen", dependencies=guarded)
    async def invoice_earlier_discard(request: Request):
        form = await request.form()
        folder = staged_folder(str(form.get("staged") or ""))
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        flash("Verworfen. Es wurde nichts eingetragen.")
        return back("/invoices#frueher")

    @app.post("/invoices/frueher", dependencies=guarded)
    async def invoice_earlier(request: Request):
        """An invoice Fritz wrote before FRITS: entered with its own number and date."""
        form = await request.form()
        token = str(form.get("staged") or "")
        folder = staged_folder(token) if token else None
        if token and folder is None:
            flash(
                "Das Dokument ist nicht mehr da. Zieh es bitte noch einmal auf das Feld.", "error"
            )
            return back("/invoices#frueher")
        retry = f"/invoices?frueher={token}#frueher" if folder else "/invoices#frueher"
        try:
            issued = date.fromisoformat(str(form.get("issue_date", "")))
            served = str(form.get("service_date") or "")
            paid = str(form.get("paid") or "")
            bezahlt = str(form.get("bezahlt") or "")
            if bezahlt == "nein":
                paid = ""
            elif bezahlt == "ja" and not paid:
                raise BillingError(
                    "Wann kam das Geld? Trag bei „Schon bezahlt?“ den Tag vom Kontoauszug ein, "
                    "er zählt für das Jahr in der EÜR.",
                    feld="paid",
                )
            upload = form.get("original")
            original = None
            if upload is not None and getattr(upload, "filename", ""):
                original = await upload.read(MAX_UPLOAD) or None
            elif folder and (kept := staged_file(folder)) and kept.suffix.lower() == ".pdf":
                original = kept.read_bytes()
            number = add_earlier(
                db(),
                number=str(form.get("number", "")),
                customer=str(form.get("customer", "")),
                issue_date=issued,
                service_date=date.fromisoformat(served) if served else None,
                description=str(form.get("description", "")),
                net=_earlier_net(str(form.get("net", ""))),
                tax=str(form.get("tax", "")),
                paid_date=date.fromisoformat(paid) if paid else None,
                original=original,
                invoices_dir=ws.invoices,
                settings=settings(),
                today=today(),
                gap_ok=form.get("luecke") == "ok",
            )
        except NumberGap as exc:
            # A gap is normal while entering old invoices one by one: Fritz may go on.
            flash(
                str(exc),
                "error",
                feld="number",
                knopf=("frueher-form", "luecke", "ok", "Stimmt, trotzdem nachtragen"),
            )
            return back(retry)
        except EarlierNumberError as exc:
            number = " ".join(str(form.get("number", "")).split())
            flash(
                str(exc),
                "error",
                feld=exc.feld,
                link=(f"/invoices#r-{number}", "Zur Rechnung") if already_entered(number) else None,
            )
            return back(retry)
        except BillingError as exc:
            flash(str(exc), "error", feld=exc.feld)
            return back(retry)
        except ValueError:
            flash(
                "Bitte die Daten prüfen: Rechnungsdatum und Betrag fehlen oder passen nicht.",
                "error",
                feld="issue_date" if not form.get("issue_date") else "net",
            )
            return back(retry)
        if folder:
            shutil.rmtree(folder, ignore_errors=True)  # filed with the invoices now, if a PDF
        row = db().execute("SELECT gross FROM invoices WHERE number = ?", (number,)).fetchone()
        flash(
            f"Rechnung {number} ist nachgetragen: {eur(Decimal(row['gross']))} brutto. "
            "Sie zählt jetzt in EÜR und Umsatzsteuer mit.",
            cue="done",
            stamp="Gebucht",
        )
        grenzen = earlier_limit_notes(db(), settings(), number, today())
        if grenzen:
            # "warnung", not "error": an error would put the form values back after a
            # successful entry. And no jump to the invoice, or the note sits out of sight
            # above it (Lena Runde 75).
            flash(" ".join(grenzen), "warnung", link=_einstellungen_link(grenzen))
            return back("/invoices")
        return back(f"/invoices#r-{number}")

    @app.get("/invoices/{number}/pdf")
    def invoice_pdf(number: str):
        row = db().execute("SELECT pdf_path FROM invoices WHERE number = ?", (number,)).fetchone()
        return _pdf(ws.find(row["pdf_path"]) if row else None, ws.invoices)

    @app.post("/invoices/{number}/paid", dependencies=guarded)
    async def invoice_paid(request: Request, number: str):
        form = await request.form()
        try:
            paid = _paid_day(form.get("paid"), today())
            row = (
                db()
                .execute("SELECT cancels, issue_date FROM invoices WHERE number = ?", (number,))
                .fetchone()
            )
            mark_paid(db(), number, paid)
            if row and row["cancels"]:
                flash(f"Erstattung zu {row['cancels']} ist eingetragen.")
            else:
                flash(f"Rechnung {number} ist bezahlt. Schön!", cue="done", stamp="Bezahlt")
            issued = date.fromisoformat(row["issue_date"]) if row else paid
            if paid.year < issued.year:
                flash(
                    f"Das Zahldatum {paid:%d.%m.%Y} liegt vor der Rechnung: Das Geld zählt in "
                    f"der EÜR {paid.year}. Eine Vorauszahlung? Sonst bitte prüfen.",
                    "error",
                )
        except BillingError as exc:
            flash(str(exc), "error")
        return back("/invoices")

    @app.post("/invoices/{number}/kopieren", dependencies=guarded)
    def invoice_copy(number: str):
        conn = db()
        row = conn.execute("SELECT customer FROM invoices WHERE number = ?", (number,)).fetchone()
        try:
            draft_id = copy_invoice(conn, number, customer_by(row["customer"]) if row else None)
        except BillingError as exc:
            flash(str(exc), "error")
            return back("/invoices")
        flash(f"Neuer Entwurf mit den Positionen von {number}. Trag noch die Daten ein.")
        return back(f"/drafts/{draft_id}")

    @app.post("/invoices/{number}/cancel", dependencies=guarded)
    def invoice_cancel(number: str):
        conn, current, jahr = db(), settings(), today().year
        vorher = limit_crossing(conn, jahr)
        try:
            storno, _ = cancel(conn, number, current, ws.invoices, today())
            flash(f"Rechnung {number} ist storniert. Die Stornorechnung hat die Nummer {storno}.")
        except BillingError as exc:
            flash(str(exc), "error")
            return back("/invoices")
        for note in storno_limit_note(conn, current, jahr, vorher):
            flash(note, "warnung", link=_einstellungen_link([note]))
        return back("/invoices")

    @app.post("/invoices/{number}/email", dependencies=guarded)
    def invoice_email(number: str):
        conn = db()
        row = conn.execute("SELECT * FROM invoices WHERE number = ?", (number,)).fetchone()
        if row is None or not row["pdf_path"]:  # entered from before FRITS without a PDF
            raise HTTPException(404)
        customer = customer_by(row["customer"])
        subject, body = emails.invoice_email(dict(row), customer, settings())
        result = system.compose_email(
            customer.email if customer and customer.email else "",
            subject,
            body,
            ws.find(row["pdf_path"]) or Path(row["pdf_path"]),
        )
        return _after_compose(
            conn, "invoices", number, result, "/invoices", f"/invoices/{number}/pdf"
        )

    @app.post("/invoices/{number}/remind", dependencies=guarded)
    def invoice_remind(number: str):
        conn = db()
        row = conn.execute("SELECT * FROM invoices WHERE number = ?", (number,)).fetchone()
        if row is None:
            raise HTTPException(404)
        customer = customer_by(row["customer"])
        current = settings()
        try:
            reminder_id, pdf, new_due = create_reminder(
                conn,
                number,
                current,
                ws.invoices,
                customer.address if customer else None,
                today(),
            )
        except BillingError as exc:
            flash(str(exc), "error")
            return back("/invoices")
        level, previous = conn.execute(
            "SELECT level, (SELECT MAX(created) FROM reminders r2 WHERE r2.invoice_number ="
            " r.invoice_number AND r2.id < r.id) FROM reminders r WHERE id = ?",
            (reminder_id,),
        ).fetchone()
        subject, body = emails.reminder_email(
            dict(row),
            new_due,
            customer,
            current,
            level,
            date.fromisoformat(previous[:10]) if previous else None,
        )
        result = system.compose_email(
            customer.email if customer and customer.email else "", subject, body, pdf
        )
        return _after_compose(
            conn, "reminders", reminder_id, result, "/invoices", f"/reminders/{reminder_id}/pdf"
        )

    @app.get("/reminders/{reminder_id}/pdf")
    def reminder_pdf(reminder_id: int):
        row = db().execute("SELECT pdf_path FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        return _pdf(ws.find(row["pdf_path"]) if row and row["pdf_path"] else None, ws.invoices)

    def _after_compose(conn, table: str, key, result, url: str, pdf_url: str = ""):
        column = "id" if table == "reminders" else "number"
        if result.opened:
            conn.execute(
                f"UPDATE {table} SET emailed = ? WHERE {column} = ?",
                (today().isoformat(), key),
            )
            flash(
                "Die E-Mail ist in Mail geöffnet. Prüf sie kurz und drück dort auf Senden.",
                cue="sent",
            )
        else:
            app.state.mailto = result.mailto
            # Lena (Runde 72): Am Handy gibt es keinen Ordner, also das PDF zum Herunterladen
            app.state.mailto_pdf = pdf_url
            # Lena (Runde 74): ein Angebot liegt in quotes/, nicht bei den Rechnungen
            app.state.mailto_ordner = "quotes" if table == "quotes" else "invoices"
            # Lena (Runde 75): die Seite sagt, worum es geht
            if table == "reminders":
                zu = conn.execute(
                    "SELECT invoice_number FROM reminders WHERE id = ?", (key,)
                ).fetchone()
                app.state.mailto_was = f"Erinnerung zu Rechnung {zu[0] if zu else ''}".strip()
            else:
                app.state.mailto_was = f"{'Angebot' if table == 'quotes' else 'Rechnung'} {key}"
            return back("/mailto")
        return back(url)

    # ----- Angebote -----

    @app.get("/quotes", response_class=HTMLResponse)
    def quotes_page(request: Request):
        current = settings()
        quotes = list_quotes(db())
        for quote in quotes:
            quote["gross"] = draft_totals(quote["draft"], current).gross
        return page(request, "quotes.html", quotes=quotes, customers=customers())

    @app.get("/quotes/{number}/pdf")
    def quote_pdf(number: str):
        row = db().execute("SELECT pdf_path FROM quotes WHERE number = ?", (number,)).fetchone()
        return _pdf(ws.find(row["pdf_path"]) if row else None, ws.quotes)

    @app.post("/quotes/{number}/accept", dependencies=guarded)
    def quote_accept(number: str):
        try:
            draft_id = accept_quote(db(), number)
        except BillingError as exc:
            flash(str(exc), "error")
            return back("/quotes")
        flash(
            f"Angebot {number} angenommen. Hier ist der Rechnungsentwurf dazu.",
            cue="done",
            stamp="Angenommen",
        )
        return back(f"/drafts/{draft_id}")

    @app.post("/quotes/{number}/decline", dependencies=guarded)
    def quote_decline(number: str):
        decline_quote(db(), number)
        flash(f"Angebot {number} ist als abgelehnt markiert.")
        return back("/quotes")

    @app.post("/quotes/{number}/email", dependencies=guarded)
    def quote_email(number: str):
        conn = db()
        row = conn.execute("SELECT * FROM quotes WHERE number = ?", (number,)).fetchone()
        if row is None:
            raise HTTPException(404)
        draft = Draft.from_json(row["data"])
        current = settings()
        customer = customer_by(row["customer_id"])
        subject, body = emails.quote_email(
            dict(row), draft_totals(draft, current).gross, customer, current
        )
        result = system.compose_email(
            customer.email if customer and customer.email else "",
            subject,
            body,
            ws.find(row["pdf_path"]) or Path(row["pdf_path"]),
        )
        return _after_compose(conn, "quotes", number, result, "/quotes", f"/quotes/{number}/pdf")

    # ----- Kunden -----

    @app.get("/customers", response_class=HTMLResponse)
    def customers_page(request: Request):
        return page(request, "customers.html", customers=customers())

    @app.get("/customers/new", response_class=HTMLResponse)
    def customer_new(request: Request):
        target = request.query_params.get("back") or ""
        found = re.fullmatch(r"/drafts/(\d+)", target)
        prefill = _prefill_from_draft(int(found.group(1))) if found else {}
        return page(
            request, "customer.html", customer=None, back_to=target or None, prefill=prefill
        )

    @app.post("/customers/new/einlesen", dependencies=guarded)
    async def customer_read_contact(request: Request):
        """A pasted signature or a dragged contact card fills the new customer's fields."""
        from frits import kontakt

        form = await request.form()
        target = _local(form.get("back")) if form.get("back") else ""
        text = str(form.get("text") or "").strip()[:MAX_PASTED_TEXT]
        upload = next((u for u in form.getlist("files") if getattr(u, "filename", None)), None)
        try:
            if not text and upload is not None:
                text = await _upload_text(upload)
            found = kontakt.details(text, nlp()) if text else {}
        except (IngestError, RuntimeError) as exc:
            flash(str(exc), "error")
            found = {}
        else:
            if not text:
                flash("Zieh eine Visitenkarte oder einen Kontakt auf das Feld oder füg Text ein.")
            elif not found:
                flash("Darin habe ich keine Kontaktdaten gefunden. Trag sie einfach von Hand ein.")
        return page(
            request,
            "customer.html",
            customer=None,
            back_to=target or None,
            prefill=found,
            prefill_from="contact" if found else None,
        )

    def _prefill_from_draft(draft_id: int) -> dict[str, str]:
        """Suggest the new customer's details from the draft and its original document."""
        try:
            draft, _ = load_draft(db(), draft_id)
        except BillingError:
            return {}
        prefill = {"name": draft.customer_name or ""}
        source = ws.done / draft.source_file
        if source.is_file():
            try:
                found = setup.own_details(extract_text(source).text, None)
            except IngestError:
                found = {}
            mine = settings()
            for key in ("address", "email", "phone"):
                if found.get(key) and found[key] != getattr(mine, key):
                    prefill[key] = found[key]
        return {k: v for k, v in prefill.items() if v}

    @app.get("/customers/{customer_id}", response_class=HTMLResponse)
    def customer_page(request: Request, customer_id: str):
        customer = customer_by(customer_id)
        if customer is None:
            raise HTTPException(404)
        # Paul (Runde 2): Auf der Kundenseite fehlten die Rechnungen an diesen Kunden
        conn = db()
        entwuerfe = {
            r["id"]
            for r in conn.execute("SELECT id FROM drafts WHERE customer_id = ?", (customer.id,))
        }
        rechnungen = [i for i in list_invoices(conn, today()) if i["draft_id"] in entwuerfe]
        return page(
            request,
            "customer.html",
            customer=customer,
            back_to=None,
            rechnungen=rechnungen,
            rechnungen_offen=sum(
                (
                    Decimal(str(i["gross"]))
                    for i in rechnungen
                    if i["status"] in ("offen", "überfällig")
                ),
                Decimal(0),
            ),
            credits=gutschriften.listing(db(), customer_id=customer.id),
            credit_rates=_credit_rates(customer),
            today_iso=today().isoformat(),
        )

    def _credit_rates(customer: Customer) -> list[str]:
        """Which VAT rates a Gutschrift from this customer can carry; [] means none asked."""
        if settings().tax_mode != "regelbesteuerung" or customer.umsatzsteuer in (
            "eu",
            "drittland",
        ):
            return []
        return ["19", "7", "0"]

    @app.post("/customers/{customer_id}/gutschriften", dependencies=guarded)
    async def credit_add(request: Request, customer_id: str):
        customer = customer_by(customer_id)
        if customer is None:
            raise HTTPException(404)
        form = await request.form()
        url = f"/customers/{customer.id}#gutschriften"
        try:
            gross = parse_amount(str(form.get("gross", "")))
            issued = date.fromisoformat(str(form.get("issue_date", "")))
            paid = _paid_day(form.get("paid"), today()) if form.get("paid") else None
            rates = _credit_rates(customer)
            regel = settings().tax_mode == "regelbesteuerung"
            rate = str(form.get("vat_rate", "19"))
            if rates and rate not in rates:
                raise BillingError("Bitte den Steuersatz von der Gutschrift wählen.")
            credit_id = gutschriften.add(
                db(),
                customer_id=customer.id,
                customer=customer.display_name,
                their_number=str(form.get("number", "")),
                issue_date=issued,
                gross=gross or Decimal(0),
                vat_rate=Decimal(rate) if rates else (Decimal(0) if regel else None),
                kind=customer.umsatzsteuer or "inland",
                paid_date=paid,
            )
        except ValueError as exc:  # CreditError, a bad date
            text = str(exc) if isinstance(exc, gutschriften.CreditError) else None
            flash(text or "Bitte Datum und Betrag prüfen.", "error")
            return back(url)
        except BillingError as exc:
            flash(str(exc), "error")
            return back(url)
        flash(
            f"Gutschrift erfasst: {eur(gross)} von {customer.display_name}."
            + (" Sie zählt ab dem Zahltag in der EÜR." if paid is None else ""),
            cue="done",
            stamp="Gebucht",
        )
        # Lena (Runde 78b): a Gutschrift counts towards the § 19 limits like an invoice
        credit = (
            db()
            .execute("SELECT their_number, issue_date, net FROM credits WHERE id = ?", (credit_id,))
            .fetchone()
        )
        grenzen = limit_notes_after(
            db(),
            settings(),
            f"c:{credit_id}",
            f"Gutschrift {credit[0]}",
            date.fromisoformat(credit[1][:10]),
            Decimal(credit[2]),
            today(),
        )
        if grenzen:
            flash(" ".join(grenzen), "warnung", link=_einstellungen_link(grenzen))
            return back(f"/customers/{customer.id}")
        return back(url)

    @app.post("/gutschriften/{credit_id}/bezahlt", dependencies=guarded)
    async def credit_paid(request: Request, credit_id: int):
        form = await request.form()
        try:
            gutschriften.mark_paid(db(), credit_id, _paid_day(form.get("paid"), today()))
            flash("Zahlung eingetragen. Schön!", cue="done", stamp="Bezahlt")
        except BillingError as exc:
            flash(str(exc), "error")
        return back(_local(form.get("back")))

    @app.post("/gutschriften/{credit_id}/streichen", dependencies=guarded)
    async def credit_strike(request: Request, credit_id: int):
        form = await request.form()
        if gutschriften.strike(db(), credit_id):
            flash(
                "Gutschrift gestrichen. Sie zählt nicht mehr, bleibt fürs Finanzamt aber im Archiv.",
                undo={"kind": "gutschrift", "id": credit_id, "back": _local(form.get("back"))},
            )
        return back(_local(form.get("back")))

    @app.post("/customers", dependencies=guarded)
    async def customer_save(request: Request):
        form = await request.form()
        # Paul (Runde 2): Bei Firmen gibt es oft keine Ansprechperson. Dann reicht die Firma.
        name = str(form.get("name", "")).strip() or str(form.get("company", "")).strip()
        existing = str(form.get("id", "")).strip()
        if not name:
            flash("Trag einen Namen oder eine Firma ein.", "error")
            return back(f"/customers/{existing}" if existing else "/customers/new")
        try:
            rate = parse_amount(str(form.get("hourly_rate", "")))
        except BillingError as exc:
            flash(str(exc), "error")
            return back(f"/customers/{existing}" if existing else "/customers/new")
        company = str(form.get("company", "")).strip() or None
        customer_id = existing or note_id(company or name)
        if not existing and (ws.customers / f"{customer_id}.md").exists():
            customer_id = f"{customer_id}-{secrets.token_hex(2)}"
        land = str(form.get("land", "DE"))
        land = land if land in COUNTRIES else "DE"
        privat = form.get("privat") == "on"
        customer = Customer(
            id=Path(customer_id).name,
            name=name,
            company=company,
            address=_one_line(form.get("address")),
            email=str(form.get("email", "")).strip() or None,
            phone=str(form.get("phone", "")).strip() or None,
            hourly_rate=rate,
            aliases=tuple(a.strip() for a in str(form.get("aliases", "")).split(",") if a.strip()),
            umsatzsteuer=vat_place(land, privat),
            ust_id=_vat_id(form.get("ust_id"), land),
            land=land,
            referenz=str(form.get("referenz", "")).strip() or None,
            privat=privat,
            gutschrift=form.get("gutschrift") == "on",
        )
        save_note(ws.customers, customer)
        flash(f"{customer.display_name} ist gespeichert.")
        target = str(form.get("back") or "")
        if found := re.fullmatch(r"/drafts/(\d+)", target):
            _attach_customer(int(found.group(1)), customer)
            return back(target)
        return back("/customers")

    def _attach_customer(draft_id: int, customer: Customer) -> None:
        """Coming from a draft: the new customer goes straight onto it."""
        conn = db()
        try:
            draft, row = load_draft(conn, draft_id)
        except BillingError:
            return
        if row["status"] == "draft":
            set_customer(draft, customer)
            save_draft(conn, draft_id, draft)

    @app.post("/customers/{customer_id}/open", dependencies=guarded)
    def customer_open(customer_id: str):
        customer = customer_by(customer_id)
        if customer is None:
            raise HTTPException(404)
        path = ws.customers / f"{customer.id}.md"
        if not system.open_path(path):
            flash(f"Die Notiz liegt hier: {path}")
        return back(f"/customers/{customer.id}")

    # ----- Einstellungen -----

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        keys = {name: bool(get_api_key(name)) for name in KEY_ENV}
        current = settings()
        upcoming = next_number(
            db(), today().year, current.number_pattern, current.last_number_before
        )
        return page(
            request,
            "settings.html",
            keys=keys,
            folder=ws.root,
            next_invoice_number=upcoming,
            ki_kosten=store.ki_kosten(db()),
            vorsaetze=haustier.VORSATZ,
            neustart_ziel=sicherung.neustart_ziel(ws.root, datetime.now()).name,
            zurueck=_zurueck(request.query_params.get("zurueck")),
        )

    @app.post("/neu-anfangen", dependencies=guarded)
    def neu_anfangen():
        """Start over with an empty FRITS. The old folder is only renamed, never deleted."""
        if umgebung.IM_BROWSER:
            raise HTTPException(404)
        try:
            alt = sicherung.neu_anfangen(ws, datetime.now())
        except OSError as exc:
            flash(
                f"Das hat nicht geklappt, es ist nichts verändert: {exc.strerror or exc}. "
                "Schließ Programme, die Dateien aus dem FRITS-Ordner offen haben, und versuch "
                "es noch einmal.",
                "error",
            )
            return back("/settings#neustart")
        flash(
            f"Neu angefangen. Dein bisheriger Ordner liegt sicher als {alt.name} in "
            f"{kurzer_pfad(alt.parent)}."
        )
        return back("/setup/welcome")

    def stil_gewaehlt(form) -> None:
        """Calm or playful was chosen here: Fritte's welcome then does not ask again (Lena)."""
        if form.get("effects") in EFFECTS:
            conn = db()
            spiel_stand.vorbereiten(conn)
            spiel_stand.setze(conn, "stil_gefragt", "1")

    @app.post("/settings", dependencies=guarded)
    async def settings_save(request: Request):
        form = await request.form()
        try:
            updated = settings_from_form(settings(), form)
        except (BillingError, ValueError) as exc:
            flash(
                str(exc)
                if isinstance(exc, BillingError)
                else "Das Nummern-Schema braucht genau einen Zähler (NNN) und nur Buchstaben, Ziffern, "
                "- _ oder Punkt."
                if "pattern" in str(exc)
                else "Bitte nur Zahlen bei Preisen und Zahlungsziel.",
                "error",
                feld=getattr(exc, "feld", None)
                or ("number_pattern" if "pattern" in str(exc) else None),
            )
            return back("/settings")
        if beispiel.angaben_gesperrt(ws, settings(), updated):
            beispiel_gesperrt()
            return back("/settings")
        updated.save(ws.settings_file)
        stil_gewaehlt(form)
        key = str(form.get("api_key", ""))
        if (
            key.strip()
            and not key_problem(updated.provider, key)
            and save_key(updated.provider, key)
        ):
            flash(f"Gespeichert. Dein Schlüssel liegt jetzt {umgebung.schluessel_ort()}.")
        elif key.strip():
            flash("Die übrigen Einstellungen sind gespeichert.")
            key_not_saved(updated.provider, key)
        else:
            # Lena (Runde 80): from a blocked draft into the settings and then back again
            zurueck = _zurueck(form.get("zurueck"))
            flash("Gespeichert.", link=(zurueck, "Zurück zum Entwurf") if zurueck else None)
        return back("/settings")

    def save_key(provider: str, key: str) -> bool:
        key = key.strip()
        if not key or provider not in KEY_ENV:
            return False
        try:
            store_api_key(provider, key)
        except Exception:  # noqa: BLE001  (any keychain failure gets the same plain message)
            return False
        return True

    def key_not_saved(provider: str, key: str, next_step: str | None = None) -> None:
        """Say why a key wasn't kept, and offer the way on without AI."""
        reason = key_problem(provider, key) or (
            "Der Schlüsselbund dieses Macs hat ihn nicht angenommen. Versuch es gleich noch "
            "einmal, oder starte FRITS neu."
        )
        flash(
            f"Der Schlüssel ließ sich nicht speichern. {reason} FRITS funktioniert auch ohne "
            "KI, den Schlüssel kannst du später unter Einstellungen › KI eintragen.",
            "error",
            link=(f"/setup/{next_step}", "Ohne KI weitermachen") if next_step else None,
        )

    # ----- Ausgaben und EÜR -----

    def where_known(conn, digest: str) -> tuple[str, tuple[str, str] | None]:
        """A file FRITS has seen before: what became of it, and a link there."""
        job = conn.execute("SELECT * FROM jobs WHERE sha256 = ?", (digest,)).fetchone()
        if job is None:
            return "Diese Datei kenne ich schon.", None
        if job["status"] == "receipt":
            expenses.init_db(ws.db)
            # A struck (deleted) expense doesn't count: say so and offer it back instead of
            # "nothing to do" (tester Ahmet 2026-11-28: the link led to an entry that wasn't there).
            booked = conn.execute(
                "SELECT id, date, struck FROM expenses WHERE source_file = ?"
                " ORDER BY struck IS NOT NULL, id LIMIT 1",
                (job["filename"],),
            ).fetchone()
            if booked and booked["struck"]:
                year = booked["date"][:4]
                return (
                    "Diesen Beleg hattest du gelöscht. Unter „Gelöscht“ holst du ihn zurück.",
                    (
                        f"/expenses?year={year}&gestrichen={booked['id']}#gestrichen-{booked['id']}",
                        "Zum gelöschten Beleg",
                    ),
                )
            if booked:
                year = booked["date"][:4]
                return (
                    (
                        f"Diesen Beleg hast du schon eingetragen (Ausgaben {year}). "
                        "Du musst nichts mehr tun."
                    ),
                    (f"/expenses?year={year}#ausgabe-{booked['id']}", "Zum Beleg"),
                )
            return (
                "Den kenne ich schon. Er wartet aufs Eintragen.",
                (f"/expenses?receipt={job['id']}#neu", "Jetzt eintragen"),
            )
        draft = conn.execute(
            "SELECT id, status, invoice_number FROM drafts WHERE job_id = ? ORDER BY id DESC",
            (job["id"],),
        ).fetchone()
        if draft and draft["invoice_number"]:
            return (
                f"Daraus ist schon die Rechnung {draft['invoice_number']} geworden.",
                (f"/invoices#r-{draft['invoice_number']}", "Zur Rechnung"),
            )
        if draft and draft["status"] == "draft":
            return "Daraus gibt es schon einen Entwurf.", (f"/drafts/{draft['id']}", "Zum Entwurf")
        if job["status"] == "check-me":
            return "Die liegt schon bei „Bitte einmal ansehen“.", ("/check-me", "Ansehen")
        if job["status"] == "frueher":
            for w in waiting_earlier(None):
                folder = ws.staging / w["token"]
                data = json.loads((folder / "gelesen.json").read_text(encoding="utf-8"))
                if data.get("job") == job["id"]:
                    return (
                        "Das ist deine eigene Rechnung von früher. Sie wartet aufs Nachtragen.",
                        (f"/invoices?frueher={w['token']}#frueher", "Prüfen und nachtragen"),
                    )
            kept = ws.done / Path(job["filename"]).name
            try:
                text = extract_text(kept).text if kept.is_file() else ""
            except IngestError:
                text = ""
            current = settings()
            number = frueher.lesen(text, (current.name, current.company)).get("number")
            if already_entered(number):
                return (
                    f"Rechnung {number} ist schon nachgetragen. Du musst nichts mehr tun.",
                    (f"/invoices#r-{number}", "Zur Rechnung"),
                )
            return (
                (
                    "Das ist deine eigene Rechnung von früher. Sie wartet unter Rechnungen aufs "
                    "Nachtragen oder ist schon nachgetragen."
                ),
                ("/invoices#frueher", "Zu den Rechnungen"),
            )
        if job["status"] == "steuer":
            return (
                "Die liegt schon in der Steuer-Quest. Du musst nichts mehr tun.",
                ("/steuer", "Zur Steuer-Quest"),
            )
        return "Diese Datei habe ich schon einmal gelesen. Du musst nichts mehr tun.", None

    def open_receipts(conn) -> list[dict]:
        """Receipts FRITS recognised that Fritz hasn't entered as an expense yet."""
        expenses.init_db(ws.db)
        rows = conn.execute(
            "SELECT id, filename, received FROM jobs WHERE status = 'receipt'"
            " AND filename NOT IN (SELECT source_file FROM expenses WHERE source_file IS NOT NULL)"
            " ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/expenses", response_class=HTMLResponse)
    def expenses_page(
        request: Request,
        year: int | None = None,
        receipt: int | None = None,
        korrigieren: int | None = None,
    ):
        year = _jahr(year) if year is not None else today().year
        conn = db()
        receipts = open_receipts(conn)
        chosen = next((r for r in receipts if r["id"] == receipt), None)
        guessed, own_invoice = _receipt_guess(chosen["filename"]) if chosen else ({}, "")
        # Paul (Runde 2): Ausgaben ließen sich nur löschen. Korrigieren füllt das Formular mit
        # der alten Buchung; beim Speichern wird sie gestrichen und bleibt im Archiv (GoBD).
        korrektur = None
        if korrigieren is not None and not chosen:
            korrektur = next(
                (e for e in expenses.list_expenses(ws.db) if e.id == korrigieren), None
            )
        if korrektur:
            year = korrektur.date.year
            rate = korrektur.vat_rate
            guessed = {
                "date": korrektur.date.isoformat(),
                "vendor": korrektur.vendor,
                "description": korrektur.description,
                "gross": price_in(korrektur.gross),
                "vat_rate": "" if rate is None else ("0" if rate == 0 else f"{rate.normalize()}"),
                "category": korrektur.category,
            }
        items = expenses.list_expenses(ws.db, year=year)
        return page(
            request,
            "expenses.html",
            year=year,
            expenses=items,
            struck=expenses.list_expenses(ws.db, year=year, struck=True),
            total=sum((e.gross for e in items), Decimal(0)),
            receipts=receipts,
            chosen=chosen,
            categories=expenses.CATEGORIES,
            kategorie_muster=category_patterns(),
            ust_muster=reduced_pattern(),
            today=today().isoformat(),
            guessed=guessed,
            own_invoice=own_invoice,
            korrektur=korrektur,
        )

    def _receipt_guess(filename: str) -> tuple[dict[str, str], str]:
        """Amount, date and shop read from the receipt here on this computer (OCR, no AI),
        and whether it is Fritz's own invoice from before FRITS: "sicher" (his IBAN or tax
        number is on it), "vielleicht" (his letterhead, to someone else) or ""."""
        from frits import beleg

        path = ws.done / Path(filename).name
        try:
            text = extract_text(path).text if path.is_file() else ""
        except IngestError:
            return {}, ""
        if not text:
            return {}, ""
        current = settings()
        guessed = beleg.guess(text, today())
        vendor = guessed.get("vendor", "").casefold()
        own = [x.casefold() for x in (current.name, current.company) if len(x or "") >= 5]
        if vendor and any(x in vendor for x in own):
            guessed.pop("vendor")  # Fritz doesn't buy from himself
        if frueher.eigene_rechnung(text, current):
            return guessed, "sicher"
        return guessed, "vielleicht" if frueher.vielleicht_eigene_rechnung(text, current) else ""

    @app.post("/expenses/als-rechnung/{job_id}", dependencies=guarded)
    def receipt_is_own_invoice(job_id: int):
        """Fritz's own old invoice that ended up as a receipt: off to "Rechnung von früher"."""
        conn = db()
        row = conn.execute(
            "SELECT filename FROM jobs WHERE id = ? AND status = 'receipt'", (job_id,)
        ).fetchone()
        path = ws.done / Path(row["filename"]).name if row else None
        if path is None or not path.is_file():
            raise HTTPException(404)
        try:
            text = extract_text(path).text
        except IngestError:
            text = ""
        token = frueher.vormerken(ws.staging, path, text, settings(), today(), job_id)
        conn.execute("UPDATE jobs SET status = 'frueher' WHERE id = ?", (job_id,))
        return back(f"/invoices?frueher={token}#frueher")

    @app.get("/receipts/{job_id}")
    def receipt_file(job_id: int):
        row = (
            db()
            .execute(
                "SELECT filename FROM jobs WHERE id = ? AND status IN ('receipt', 'receipt-ignored')",
                (job_id,),
            )
            .fetchone()
        )
        if row is None:
            raise HTTPException(404)
        path = (ws.done / Path(row["filename"]).name).resolve()
        if not path.is_file() or ws.done.resolve() not in path.parents:
            raise HTTPException(404)
        return FileResponse(path, content_disposition_type="inline")

    @app.post("/expenses/beleg", dependencies=guarded)
    async def receipt_upload(request: Request):
        """A receipt dropped or pasted on Ausgaben: kept in "done" and opened for entering.
        No AI involved: FRITS reads the amount and date on this computer."""
        from frits.pipeline import file_hash

        form = await request.form()
        saved, problems = await _saved_uploads(form, ws.done, prefix="beleg")
        for problem in problems:
            flash(problem, "error")
        conn = db()
        first = None
        for path in saved:
            digest = file_hash(path)
            known = conn.execute(
                "SELECT id, status FROM jobs WHERE sha256 = ?", (digest,)
            ).fetchone()
            if known and known["status"] == "check-me":
                # It waited under "Zum Prüfen": now Fritz says it's a receipt, so it is one.
                for old in ws.check_me.glob("*"):
                    waiting_there = old.is_file() and not old.name.endswith(".grund.txt")
                    if waiting_there and file_hash(old) == digest:
                        old.with_name(old.name + ".grund.txt").unlink(missing_ok=True)
                        old.unlink()
                conn.execute(
                    "UPDATE jobs SET status = 'receipt', filename = ? WHERE id = ?",
                    (path.name, known["id"]),
                )
                first = first or known["id"]
                continue
            if known:
                path.unlink()
                name = _upload_name(path)
                waiting = {r["id"] for r in open_receipts(conn)}
                if known["id"] in waiting:
                    flash(f"{name}: Den kenne ich schon. Er wartet hier aufs Eintragen.")
                    first = first or known["id"]
                else:
                    text, link = where_known(conn, digest)
                    flash(f"{name}: {text}", link=link)
                continue
            job_id = store.add_job(conn, digest, path.name, "receipt")
            first = first or job_id
        if first:
            return back(f"/expenses?receipt={first}#neu")
        if not saved and not problems:
            flash("Es kam nichts an. Zieh einen Beleg auf das Feld oder füg ihn ein.", "error")
        return back("/expenses")

    @app.post("/expenses", dependencies=guarded)
    async def expense_add(request: Request):
        form = await request.form()
        year = today().year
        try:
            try:
                gross = parse_amount(str(form.get("gross", "")))
            except BillingError as exc:
                raise BillingError(str(exc), feld="gross") from None
            if gross is None:
                raise BillingError("Bitte den Betrag eintragen.", feld="gross")
            try:
                paid = date.fromisoformat(str(form.get("date") or today().isoformat()))
            except ValueError:
                raise BillingError("Bitte das Datum prüfen.", feld="date") from None
            year = paid.year
            rate = str(form.get("vat_rate", ""))
            expense = expenses.Expense(
                date=paid,
                vendor=str(form.get("vendor", "")).strip() or "unbekannt",
                description=str(form.get("description", "")).strip(),
                gross=gross,
                vat_rate=Decimal(rate) if rate else None,
                category=str(form.get("category", "sonstiges")),
                source_file=str(form.get("source_file", "")).strip() or None,
            )
        except (BillingError, ValueError, TypeError, ArithmeticError) as exc:
            flash(
                str(exc)
                if isinstance(exc, BillingError)
                else "Bitte Datum, Betrag und Kategorie prüfen.",
                "error",
                feld=exc.feld if isinstance(exc, BillingError) else None,
            )
            return back("/expenses")
        alt = None
        if str(form.get("ersetzt") or "").isdigit():
            alt = next(
                (e for e in expenses.list_expenses(ws.db) if e.id == int(form["ersetzt"])), None
            )
            if alt and not expense.source_file:
                expense = replace(expense, source_file=alt.source_file)
        twin = next(
            (
                e
                for e in expenses.list_expenses(ws.db, year=expense.date.year)
                if (alt is None or e.id != alt.id)
                and e.date == expense.date
                and e.gross == expense.gross
                and e.vendor.casefold().strip() == expense.vendor.casefold().strip()
            ),
            None,
        )
        expenses.add_expense(ws.db, expense)
        if alt and expenses.delete_expense(ws.db, alt.id):
            flash(
                f"Korrigiert: {eur(expense.gross)} bei {expense.vendor}. Die alte Buchung ist"
                " gestrichen und bleibt fürs Finanzamt im Archiv.",
                cue="done",
                stamp="Gebucht",
            )
        else:
            flash(
                f"Ausgabe gespeichert: {eur(expense.gross)} bei {expense.vendor}.",
                cue="done",
                stamp="Gebucht",
            )
        if twin:
            flash(
                "Diese Ausgabe (Tag, Laden, Betrag) gibt es schon. War es derselbe Beleg, "
                "lösch die neue unten in der Liste.",
                "error",
            )
        return back(f"/expenses?year={year}")

    @app.post("/expenses/{expense_id}/delete", dependencies=guarded)
    def expense_delete(expense_id: int):
        gone = next((e for e in expenses.list_expenses(ws.db) if e.id == expense_id), None)
        if gone and expenses.delete_expense(ws.db, expense_id):
            flash(
                f"Ausgabe gelöscht: {eur(gone.gross)} bei {gone.vendor}."
                " Sie zählt nicht mehr, bleibt fürs Finanzamt aber im Archiv.",
                undo={"kind": "expense", "expense": gone},
            )
        return back(f"/expenses?year={gone.date.year}" if gone else "/expenses")

    @app.post("/expenses/{expense_id}/restore", dependencies=guarded)
    def expense_restore(expense_id: int):
        back_to = next(
            (e for e in expenses.list_expenses(ws.db, struck=True) if e.id == expense_id), None
        )
        if back_to and expenses.restore_expense(ws.db, expense_id):
            flash(f"Wieder da: {eur(back_to.gross)} bei {back_to.vendor}.")
        return back(f"/expenses?year={back_to.date.year}" if back_to else "/expenses")

    @app.get("/expenses/{expense_id}/beleg")
    def expense_receipt(expense_id: int):
        found = next((e for e in expenses.list_expenses(ws.db) if e.id == expense_id), None)
        if found is None or not found.source_file:
            raise HTTPException(404)
        path = ws.done / Path(found.source_file).name  # only the name: never leave "done"
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, filename=path.name, content_disposition_type="inline")

    @app.post("/rueckgaengig", dependencies=guarded)
    def undo_last():
        """Take the last step back (a deleted expense, a discarded draft)."""
        last, app.state.undo = app.state.undo, None
        if last and last["kind"] == "expense":
            expense = last["expense"]
            expenses.restore_expense(ws.db, expense.id)
            flash(f"Wieder da: {eur(expense.gross)} bei {expense.vendor}.")
            return back(f"/expenses?year={expense.date.year}")
        if last and last["kind"] == "gutschrift":
            gutschriften.restore(db(), last["id"])
            flash("Die Gutschrift ist wieder da.")
            return back(last["back"])
        if last and last["kind"] == "aufgabe":
            conn = db()
            aufgaben.vorbereiten(conn)
            conn.execute(
                "INSERT OR IGNORE INTO aufgaben (id, text, erstellt, erledigt) VALUES (?, ?, ?, ?)",
                last["row"],
            )
            flash("Der Punkt ist wieder auf der Liste.")
            return back("/#liste")
        if last and last["kind"] == "draft":
            db().execute(
                "UPDATE drafts SET status = 'draft' WHERE id = ? AND status = 'discarded'",
                (last["id"],),
            )
            flash("Der Entwurf ist wieder da.")
            return back(f"/drafts/{last['id']}")
        flash("Da gibt es nichts mehr rückgängig zu machen.")
        return back("/")

    @app.post("/receipts/{job_id}/ignore", dependencies=guarded)
    def receipt_ignore(job_id: int):
        db().execute(
            "UPDATE jobs SET status = 'receipt-ignored' WHERE id = ? AND status = 'receipt'",
            (job_id,),
        )
        flash("Verworfen. Der Beleg zählt nirgends mit, die Datei liegt weiter im Ordner „done“.")
        return back("/expenses")

    @app.get("/euer", response_class=HTMLResponse)
    def euer_page(request: Request, year: int | None = None):
        year = _jahr(year) if year is not None else today().year - (1 if today().month <= 3 else 0)
        expenses.init_db(ws.db)
        db()  # make sure the invoices table exists
        summary = euer.summarize(ws.db, year, settings().tax_mode)
        beispiel.gesehen(ws, "euer")
        # Paul (Runde 2): Ein Verlust ohne Wort dazu, dass noch Rechnungen offen sind, erschreckt
        offen = [
            i
            for i in list_invoices(db(), today())
            if i["status"] in ("offen", "überfällig") and str(i["issue_date"]).startswith(str(year))
        ]
        return page(
            request,
            "euer.html",
            year=year,
            summary=summary,
            this_year=today().year,
            offen_anzahl=len(offen),
            offen_summe=sum((Decimal(str(i["gross"])) for i in offen), Decimal(0)),
        )

    @app.get("/euer/{year}.{kind}")
    def euer_export(year: int, kind: str):
        if kind not in ("csv", "pdf"):
            raise HTTPException(404)
        _jahr(year)
        expenses.init_db(ws.db)
        db()
        summary = euer.summarize(ws.db, year, settings().tax_mode)
        target = ws.root / "euer" / f"EUER_{year}.{kind}"
        target.parent.mkdir(parents=True, exist_ok=True)
        (euer.write_csv if kind == "csv" else euer.write_pdf)(summary, target)
        return FileResponse(target, filename=target.name)

    @app.get("/euer/{year}/buchungsliste.csv")
    def euer_buchungsliste(year: int):
        from frits.export import buchungsliste

        _jahr(year)
        expenses.init_db(ws.db)
        db()
        path = buchungsliste(ws, year, ws.root / "euer")
        return FileResponse(path, filename=path.name)

    @app.get("/euer/{year}/verfahrensdoku.pdf")
    def euer_verfahrensdoku(year: int):
        from frits.export import verfahrensdoku

        _jahr(year)
        path = verfahrensdoku(ws, year, ws.root / "euer", today())
        return FileResponse(path, filename=path.name)

    # ----- Umsatzsteuer-Voranmeldung -----

    @app.get("/ustva", response_class=HTMLResponse)
    def ustva_page(request: Request, year: int | None = None, nr: int | None = None):
        current = settings()
        period = current.vat_period if current.vat_period in ustva.PERIODS else "quartal"
        basis = ustva.basis_of(current)
        if year is None or nr is None:
            year, nr = ustva.next_due(today(), period)
        try:
            ustva.bounds(year, period, nr)
        except ValueError:
            year, nr = ustva.next_due(today(), period)
        db()  # tables exist
        meldung = ustva.voranmeldung(ws.db, current, year, nr, period, basis)
        last = 4 if period == "quartal" else 12
        prev = (year, nr - 1) if nr > 1 else (year - 1, last)
        nxt = (year, nr + 1) if nr < last else (year + 1, 1)
        booked = next(
            (
                e
                for e in expenses.list_expenses(ws.db)
                if e.category == expenses.VAT_PAYMENT and e.description == _vat_label(meldung)
            ),
            None,
        )
        return page(
            request,
            "ustva.html",
            m=meldung,
            prev=prev,
            nxt=nxt,
            period=period,
            basis=basis,
            periods=ustva.PERIODS,
            bases=ustva.BASES,
            basis_chosen=current.vat_basis in ustva.BASES,
            booked=booked,
            klein=current.tax_mode != "regelbesteuerung",
            today_iso=today().isoformat(),
        )

    def _vat_label(meldung) -> str:
        return f"USt-Voranmeldung {meldung.title}"

    @app.post("/ustva/art", dependencies=guarded)
    async def ustva_kind(request: Request):
        form = await request.form()
        period, basis = str(form.get("period", "")), str(form.get("basis", ""))
        if period in ustva.PERIODS and basis in ustva.BASES:
            replace(settings(), vat_period=period, vat_basis=basis).save(ws.settings_file)
            flash("Gemerkt.")
        return back("/ustva")

    @app.post("/ustva/{year}/{nr}/bezahlt", dependencies=guarded)
    async def ustva_paid(request: Request, year: int, nr: int):
        form = await request.form()
        current = settings()
        try:
            meldung = ustva.voranmeldung(
                ws.db, current, year, nr, current.vat_period, ustva.basis_of(current)
            )
            paid = _paid_day(form.get("paid"), today())
        except (ValueError, BillingError) as exc:
            flash(str(exc), "error")
            return back("/ustva")
        if meldung.zahllast <= 0:
            flash("Für diesen Zeitraum ist nichts zu zahlen.", "error")
            return back(f"/ustva?year={year}&nr={nr}")
        expenses.add_expense(
            ws.db,
            expenses.Expense(
                date=paid,
                vendor="Finanzamt",
                description=_vat_label(meldung),
                gross=meldung.zahllast,
                vat_rate=None,
                category=expenses.VAT_PAYMENT,
            ),
        )
        flash(
            f"Eingetragen: {eur(meldung.zahllast)} ans Finanzamt. Das zählt in der EÜR als Ausgabe.",
            cue="done",
            stamp="Gebucht",
        )
        return back(f"/ustva?year={year}&nr={nr}")

    # ----- Einrichtung -----

    @app.get("/setup", response_class=HTMLResponse)
    def setup_start():
        return back("/setup/welcome")

    @app.get("/setup/{step}", response_class=HTMLResponse)
    def setup_route(request: Request, step: str, fehlt: str = ""):
        current = settings()
        if step in setup.STEPS and not current.setup_done and current.setup_schritt != step:
            replace(current, setup_schritt=step).save(ws.settings_file)
        # Coming from "Es fehlt noch …": mark the empty fields that a finished invoice needs
        markieren = (
            {f for _, s, f in setup.fehlende_angaben(current) if s == step} if fehlt else set()
        )
        return setup_page(request, step, fehlt=markieren)

    def setup_page(request: Request, step: str, **extra):
        if step not in setup.STEPS:
            raise HTTPException(404)
        current = settings()
        previous, following = setup.neighbours(step)
        number, total = setup.zaehler(step)
        info = setup.step_info(step)
        if umgebung.IM_BROWSER:  # on a phone there is no "Computer" (tester Leonie, 28.11.)
            info = {**info, "text": umgebung.geraet(info["text"])}
        context = {
            "step": step,
            "info": info,
            "number": number,
            "total": total,
            "fehlende": setup.fehlende_angaben(current) if step == "done" else [],
            "fehlt": set(),
            "previous": previous,
            "following": following,
            "ai_choices": setup.AI_CHOICES,
            "key_links": setup.KEY_LINKS,
            "has_key": bool(get_api_key(current.provider))
            if current.provider in KEY_ENV
            else False,
            "billing_links": setup.BILLING_LINKS,
            "inbox": kurzer_pfad(ws.inbox),
            "inbox_in_dokumente": ws.inbox == Path.home() / "Documents" / "FRITS" / "inbox",
            "sample": setup.sample_note(current),
            "learning": step in setup.LEARNING_STEPS,
            "lern_nr": setup.LEARNING_STEPS.index(step) + 1 if step in setup.LEARNING_STEPS else 0,
            "bibliotheken": setup.bibliotheken() if step == "redaction_test" else [],
            "vorsaetze": haustier.VORSATZ,
            "beispiel_moeglich": step == "welcome" and beispiel.ist_leer(ws, db()),
        }
        if step == "trick_document" and "demo" not in extra:
            try:  # no AI involved: show the result right away
                context["demo"] = setup.trick_demo(current, nlp())
            except RuntimeError:
                pass
        context.update(extra)
        return page(request, "setup.html", **context)

    @app.post("/setup/business_details/import", dependencies=guarded)
    async def setup_import(request: Request):
        """Read Fritz's details from an old invoice. The file is read here and then forgotten."""
        form = await request.form()
        upload = next(
            (u for u in [form.get("file"), *form.getlist("files")] if getattr(u, "filename", None)),
            None,
        )
        pasted = str(form.get("text") or "").strip()[:MAX_PASTED_TEXT]
        if not getattr(upload, "filename", None) and not pasted:
            flash("Zieh eine alte Rechnung auf das Feld oder füg ihren Text ein.", "error")
            return back("/setup/business_details")
        try:
            if pasted:
                text = pasted
            else:
                with TemporaryDirectory() as tmp:
                    saved = await _save_upload(upload, Path(tmp))
                    text = extract_text(saved).text
            details = setup.own_details(text, nlp())
        except (IngestError, RuntimeError) as exc:
            flash(str(exc), "error")
            return back("/setup/business_details")
        if not details:
            flash("In dieser Datei habe ich keine Angaben gefunden. Trag sie einfach von Hand ein.")
            return back("/setup/business_details")
        return setup_page(request, "business_details", imported=details)

    @app.post("/setup/{step}", dependencies=guarded)
    async def setup_save(request: Request, step: str):
        if step not in setup.STEPS:
            raise HTTPException(404)
        form = await request.form()
        action = str(form.get("action", "next"))
        _, following = setup.neighbours(step)
        current = settings()
        try:
            updated = settings_from_form(current, form)
        except (BillingError, ValueError) as exc:
            flash(
                str(exc)
                if isinstance(exc, BillingError)
                else "Das Nummern-Schema braucht genau einen Zähler (NNN)."
                if "pattern" in str(exc)
                else "Bitte nur Zahlen bei Preisen.",
                "error",
                feld=getattr(exc, "feld", None)
                or ("number_pattern" if "pattern" in str(exc) else None),
            )
            return back(f"/setup/{step}")
        if beispiel.angaben_gesperrt(ws, current, updated):
            beispiel_gesperrt()
            return back(f"/setup/{step}")
        if step == "done":
            updated = replace(updated, setup_done=True, setup_schritt="")
        updated.save(ws.settings_file)
        stil_gewaehlt(form)

        if step == "store_key" and str(form.get("api_key", "")).strip():
            key = str(form.get("api_key"))
            if not key_problem(updated.provider, key) and save_key(updated.provider, key):
                flash(f"Dein Schlüssel liegt jetzt {umgebung.schluessel_ort()}.")
            else:
                key_not_saved(updated.provider, key, following)
                return back(f"/setup/{step}")
        elif (
            step == "store_key"
            and action == "next"
            and updated.provider in KEY_ENV
            and not get_api_key(updated.provider)
        ):
            # Not silently: Fritz must know he is working without an AI for now.
            flash(
                "Noch kein Schlüssel: FRITS arbeitet erst mal ohne KI. Die Steuer-Quest und "
                "das Nachtragen alter Rechnungen brauchen keine. Den Schlüssel kannst du "
                "jederzeit nachtragen:",
                link=("/settings#ki", "Einstellungen › KI"),
            )
        if action == "test":
            try:
                sent, result, usage = setup.connection_test(provider_for(updated), updated, nlp())
            except (ProviderError, RuntimeError) as exc:
                return setup_page(request, step, test_error=str(exc))
            store.log_ai_call(db(), None, usage, hashlib.sha256(sent.encode()).hexdigest())
            return setup_page(request, step, test_sent=sent, test_result=result, test_usage=usage)
        if action == "redact":
            text = str(form.get("text", ""))[:5000]
            try:
                shown = setup.redaction_test(text, updated, nlp())
            except RuntimeError as exc:
                flash(str(exc), "error")
                return back(f"/setup/{step}")
            return setup_page(request, step, redaction=shown, sample=text)
        if action == "trick":
            try:
                demo = setup.trick_demo(updated, nlp())
            except RuntimeError as exc:
                flash(str(exc), "error")
                return back(f"/setup/{step}")
            return setup_page(request, step, demo=demo)
        if action == "ohne_ki":
            flash(
                "Alles klar, erst mal ohne KI. Rechnungen von Hand, Ausgaben, Steuer-Quest und "
                "Fritte gehen trotzdem. Die KI kannst du jederzeit nachtragen:",
                link=("/settings#ki", "Einstellungen › KI"),
            )
            return back(f"/setup/{setup.neighbours('store_key')[1]}")
        if action == "skip_learning":
            return back("/setup/first_invoice")
        if action == "sample":
            (ws.inbox / "beispiel-notiz.txt").write_text(setup.FIRST_NOTE, encoding="utf-8")
            flash("Die Beispielnotiz liegt im Eingang. Auf „Heute“ kannst du sie lesen lassen.")
            return back(f"/setup/{following}")
        if step == "done":
            fehlt = setup.fehlende_angaben(updated)
            if fehlt:  # not "Alles eingerichtet" when the done step just said something is missing
                flash(
                    "Eingerichtet. Für die erste fertige Rechnung fehlt noch: "
                    + ", ".join(label for label, _, _ in fehlt)
                    + ". Entwürfe gehen schon.",
                    "warn",
                    cue="done",
                    link=("/settings", "Jetzt ergänzen"),
                )
            else:
                flash("Alles eingerichtet.", cue="done")
            return back("/")
        return back(f"/setup/{following}")

    # ----- Beispiel-Werkstatt: erst ausprobieren, dann eigene Daten -----

    def beispiel_gesperrt() -> None:
        flash(
            "Das ist noch Kims Beispiel-Werkstatt: Name, Adresse und IBAN bleiben Kims. "
            "Für deine eigenen Angaben räum zuerst das Beispiel weg.",
            "error",
            link=("/beispiel/ende", "Selbst loslegen"),
        )

    @app.post("/beispiel", dependencies=guarded)
    def beispiel_anlegen():
        conn = db()
        if beispiel.aktiv(ws):
            return back("/")
        try:
            beispiel.anlegen(ws, conn, settings(), today())
        except (ValueError, BillingError):
            flash(
                "In deinem FRITS liegen schon eigene Sachen. Damit sich nichts vermischt, "
                "gibt es die Beispiel-Werkstatt nur in einem leeren FRITS.",
                "error",
            )
            return back("/")
        # No flash: the strip on top and Fritte on Heute already say it (one message, once)
        return back("/")

    @app.get("/beispiel/ende", response_class=HTMLResponse)
    def beispiel_ende_seite(request: Request):
        if not beispiel.aktiv(ws):
            return back("/")
        return page(
            request,
            "beispiel_ende.html",
            weg=beispiel.zusammenfassung(ws, db()),
            beiseite=beispiel.STEUER_BEISEITE,
        )

    @app.post("/beispiel/ende", dependencies=guarded)
    def beispiel_ende():
        if beispiel.aktiv(ws):
            beispiel.aufraeumen(ws, settings())
            flash("Das Beispiel ist weggeräumt. Jetzt richten wir dein eigenes FRITS ein.")
        return back(f"/setup/{setup.STEPS[1]}")

    @app.post("/setup-spaeter", dependencies=guarded)
    def setup_later():
        """Leave the setup for now. Heute then shows what's still missing."""
        replace(settings(), setup_done=True, setup_schritt="").save(ws.settings_file)
        flash("Du kannst die Einrichtung jederzeit in den Einstellungen fortsetzen.")
        return back("/")

    @app.post("/sound", dependencies=guarded)
    async def sound_toggle(request: Request):
        current = settings()
        replace(current, sound=not current.sound).save(ws.settings_file)
        return back(str((await request.form()).get("back") or "/"))

    # ----- Datensicherung -----

    def _sicherung_page(request: Request, **extra):
        current = settings()
        # After an error the place Fritz chose comes back, so he needn't choose again.
        ziel = request.query_params.get("ziel") or current.backup_dir
        return page(
            request,
            "sicherung.html",
            ziel=ziel,
            letzte=sicherung.letzte(ziel),
            faellig=sicherung.faellig(ziel),
            vorschlaege=sicherung.vorschlaege(),
            zettel=request.query_params.get("zettel") == "1",
            zettel_neu=not (ziel and sicherung.letzte(ziel)),
            min_neu=sicherung.MIN_NEU,
            **extra,
        )

    def _zurueck_zur_sicherung(ziel: str, zettel: bool) -> RedirectResponse:
        params = {}
        if zettel:
            params["zettel"] = "1"
        if ziel:
            params["ziel"] = ziel
        return back(f"/sicherung?{urlencode(params)}#sichern")

    @app.get("/sicherung", response_class=HTMLResponse)
    def sicherung_page(request: Request):
        return _sicherung_page(request)

    @app.post("/sicherung", dependencies=guarded)
    async def sicherung_jetzt(request: Request):
        form = await request.form()
        ziel = str(form.get("anderer") or form.get("ziel") or settings().backup_dir).strip()
        if not ziel:
            flash("Wähl zuerst aus, wohin die Sicherung soll.", "error")
            return back("/sicherung")
        vom_zettel = str(form.get("passwort") or "").strip()
        try:
            if vom_zettel:
                sicherung.kennwort_merken(vom_zettel, ziel)
                passwort = vom_zettel
            else:
                passwort = sicherung.kennwort(ziel=ziel)
            path = sicherung.sichern(ws, Path(ziel), passwort)
        except sicherung.KennwortFehlt as exc:
            flash(str(exc), "error")
            return _zurueck_zur_sicherung(ziel, zettel=True)
        except sicherung.SicherungError as exc:
            flash(str(exc), "error")
            return _zurueck_zur_sicherung(ziel, zettel=bool(vom_zettel))
        if ziel != settings().backup_dir:
            replace(settings(), backup_dir=ziel).save(ws.settings_file)
        flash(f"Gesichert: {path.name} in {path.parent}.", cue="saved", stamp="Gesichert")
        if sicherung.selbe_platte(ws, Path(ziel)):
            flash(
                "Achtung: Die Sicherung liegt auf derselben Festplatte wie FRITS und ginge mit "
                "dem Mac kaputt. Besser: USB-Stick, externe Festplatte oder iCloud Drive.",
                "error",
            )
        return back(str(form.get("back") or "/sicherung"))

    @app.post("/sicherung/waehlen", dependencies=guarded)
    def sicherung_waehlen():
        """The Mac's own folder window, so nobody has to type a path."""
        chosen = system.choose_folder("Wohin soll die FRITS-Sicherung?")
        if chosen is None:
            flash("Kein Ordner gewählt. Du kannst den Ort auch unten eintippen.")
            return back("/sicherung#sichern")
        replace(settings(), backup_dir=str(chosen)).save(ws.settings_file)
        flash(f"Die Sicherung kommt nach {chosen}. Drück jetzt „Jetzt sichern“.")
        return back("/sicherung#sichern")

    @app.post("/sicherung/kennwort", dependencies=guarded)
    def sicherung_kennwort(request: Request):
        try:
            shown = sicherung.kennwort(ziel=settings().backup_dir or None)
        except sicherung.KennwortFehlt as exc:
            flash(str(exc), "error")
            return back("/sicherung?zettel=1#sichern")
        except sicherung.SicherungError as exc:
            flash(str(exc), "error")
            return back("/sicherung")
        return _sicherung_page(request, kennwort=shown)

    @app.post("/sicherung/zurueck", dependencies=guarded)
    async def sicherung_zurueck(request: Request):
        form = await request.form()
        upload = form.get("datei")
        passwort = str(form.get("passwort") or "").strip()
        if not getattr(upload, "filename", "") or not passwort:
            flash("Bitte die Sicherung auswählen und ihr Passwort eingeben.", "error")
            return back("/sicherung")
        stamp = today().strftime("%d.%m.%Y")
        ziel = ws.root.parent / f"FRITS aus Sicherung {stamp}"
        n = 2
        while ziel.exists():
            ziel = ws.root.parent / f"FRITS aus Sicherung {stamp} ({n})"
            n += 1
        with TemporaryDirectory() as work:
            tmp = Path(work) / "sicherung.zip"
            tmp.write_bytes(await upload.read())
            try:
                sicherung.wiederherstellen(tmp, passwort, ziel)
            except sicherung.SicherungError as exc:
                flash(str(exc), "error")
                return back("/sicherung")
        return _sicherung_page(request, zurueck=ziel)

    # ----- Feierabend -----

    @app.post("/feierabend", dependencies=guarded)
    def feierabend():
        spiel_stand.feierabend(db(), today())
        flash("", cue="shutdown")
        return back("/feierabend")

    @app.get("/feierabend", response_class=HTMLResponse)
    def feierabend_page(request: Request):
        conn = db()
        day = today().isoformat()
        made = conn.execute(
            "SELECT COUNT(*) FROM invoices WHERE issue_date = ? AND cancels IS NULL"
            " AND number NOT IN (SELECT cancels FROM invoices WHERE cancels IS NOT NULL)",
            (day,),
        ).fetchone()[0]
        read = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE substr(received, 1, 10) = ?", (day,)
        ).fetchone()[0]
        invoices = list_invoices(conn, today())
        mood, text = mascot_line("feierabend")
        return page(
            request,
            "feierabend.html",
            made=made,
            read=read,
            drafts=len(_open_drafts(conn, settings())),
            overdue=sum(1 for i in invoices if i["status"] == "überfällig"),
            waiting=len(_inbox_files(ws)),
            pruefen=len(_check_me_files(ws)),
            mood=mood,
            text=text,
            karten=spiel_stand.abgleichen(conn, today(), fritte_datei(ws.root))
            if settings().haustier
            else 0,
            sicherung_ziel=settings().backup_dir,
            sicherung_faellig=sicherung.faellig(settings().backup_dir),
            abspann=abspann.bilanz(conn, today(), settings().haustier),
        )

    @app.get("/health")
    def health(request: Request):
        """ "FRITS" when FRITS runs. Two pages wait for it after a restart: the "FRITS ist aus"
        tab (?reopen=1) and the Mac app's loading page (?ladeseite=1). The first one to find
        FRITS takes the user back; the other says so instead of opening FRITS a second time."""
        answer = "FRITS"
        if request.query_params.get("reopen"):
            if app.state.loading_page:
                answer = "FRITS-neu"  # it is open in the loading page's tab
            else:
                app.state.tab_waiting = True
        elif request.query_params.get("ladeseite"):
            if app.state.tab_waiting:
                answer = "FRITS-offen"  # the old tab came back already
            else:
                app.state.loading_page = True
        # The loading page is a file on the Mac (file://), so it may read this answer.
        return HTMLResponse(answer, headers={"Access-Control-Allow-Origin": "*"})

    @app.post("/quit", dependencies=guarded)
    def quit_frits(request: Request):
        stop()
        return page(request, "quit.html", mac_app=os.environ.get("FRITS_APP") == "1")

    @app.get("/mailto")
    def mailto_page(request: Request):
        return page(
            request,
            "mailto.html",
            link=getattr(app.state, "mailto", ""),
            pdf_url=getattr(app.state, "mailto_pdf", ""),
            ordner=getattr(app.state, "mailto_ordner", "invoices"),
            was=getattr(app.state, "mailto_was", ""),
        )

    @app.get("/ueber")
    def about_page(request: Request):
        return page(
            request,
            "ueber.html",
            about=about.ABOUT,
            placeholder=about.is_placeholder,
            bug_address=about.BUG_ADDRESS,
            version=__version__,
            computer=about.system_info(),
        )

    @app.post("/ueber/fehler", dependencies=guarded)
    def about_bug_report(request: Request):
        subject, body = about.bug_email()
        result = system.compose_email(about.BUG_ADDRESS, subject, body, None)
        if not result.opened:
            return page(request, "mailto.html", link=result.mailto, attachment=False)
        flash(
            "Die Fehler-Mail ist in Mail geöffnet. Schreib kurz, was passiert ist, und drück auf Senden."
        )
        return back("/ueber")

    from frits.web.steuer import register_steuer

    register_steuer(
        app,
        ws=ws,
        page=page,
        back=back,
        flash=flash,
        settings=settings,
        guarded=guarded,
        today=today,
    )

    register_haustier(
        app,
        ws=ws,
        page=page,
        back=back,
        flash=flash,
        db=db,
        settings=settings,
        guarded=guarded,
        today=today,
        aufgeraeumt=lambda: not _inbox_files(ws) and not _open_drafts(db(), settings()),
    )

    def liste_hinweis(path: str, current) -> list[dict]:
        """Work just done that fits a point on "Deine Liste": offer to tick it off.
        Runs after Fritte's note, which has already turned the work into cards."""
        if not current.haustier or path.startswith(("/steuer", "/mailto", "/feierabend")):
            return []  # in the Steuer-Quest it waits for the next page
        return [
            {"text": f"Passt das zu „{_punkt_text(p.text)}“ auf deiner Liste?", "kind": "karte",
             "cue": None, "stamp": None, "undo": False, "abhaken": p.id}
            for p in aufgaben.vorschlaege(db())
        ]  # fmt: skip

    app.state.hinweise.append(liste_hinweis)

    from frits.web.lernen import register_lernen

    register_lernen(
        app,
        page=page,
        back=back,
        flash=flash,
        db=db,
        settings=settings,
        customers=customers,
        nlp=nlp,
        guarded=guarded,
    )

    from frits.web.notfall import register_notfall

    register_notfall(
        app,
        page=page,
        back=back,
        flash=flash,
        settings=settings,
        customers=customers,
        nlp=nlp,
        guarded=guarded,
        provider_for=provider_for,
        ai_ready=ai_ready,
        db=db,
    )
    return app


# ---------- helpers ----------

TEXT_FIELDS = ("name", "company", "email", "phone", "steuernummer", "ust_id", "bank", "iban", "bic")
NOTIZ_MAX = 1500
NUMBER_FIELDS = {
    "hourly_rate": ("Stundensatz", "90"),
    "km_rate": ("Kilometerpreis", "0,30"),
    "vat_rate": ("Steuersatz", "19"),
}
# What each provider's keys start with, so a key pasted into the wrong box is caught.
KEY_STARTS = {"claude": "sk-ant-", "openrouter": "sk-or-", "openai": "sk-"}


def key_problem(provider: str, key: str) -> str | None:
    """A plain reason why this can't be the provider's API key, or None."""
    key = key.strip()
    start = KEY_STARTS.get(provider)
    if any(ch.isspace() for ch in key):
        return "Im Schlüssel steht ein Leerzeichen. Kopier ihn bitte noch einmal ganz."
    if start and not key.startswith(start):
        if provider == "openai" and key.startswith("sk-ant-"):
            return "Das ist ein Schlüssel von Claude (Anthropic). Wähl oben Claude aus."
        return f"Ein Schlüssel für diesen Anbieter beginnt mit „{start}“. Kopier ihn bitte noch einmal."
    return None


CHECKBOXES = ("strict_local", "sound", "haustier", "auto_read")
EFFECTS = ("ruhig", "verspielt")


def _upload_name(path: Path) -> str:
    """The name Fritz gave the file, without the " (1)" FRITS added to avoid a clash."""
    return re.sub(r" \(\d+\)(?=\.[^.]*$|$)", "", Path(path).name)


class FeldFehler(BillingError):
    """A form value that can't be used, and which field it was, so the page can point at it."""

    def __init__(self, text: str, feld: str):
        super().__init__(text)
        self.feld = feld


def settings_from_form(current: Settings, form) -> Settings:
    """Apply the fields this form contains. Checkboxes count only if the form lists them,
    because an unticked box isn't sent at all."""
    changes: dict = {}
    for key in TEXT_FIELDS:
        if key in form:
            changes[key] = str(form.get(key, "")).strip()
    if "iban" in changes:
        changes["iban"] = changes["iban"].replace(" ", "").upper()
    if "address" in form:
        changes["address"] = _one_line(form.get("address")) or ""
    if "verfahren_notiz" in form:
        changes["verfahren_notiz"] = " ".join(str(form.get("verfahren_notiz", "")).split())[
            :NOTIZ_MAX
        ]
    for key, empty in (("hourly_rate", 0), ("km_rate", 0), ("vat_rate", 19)):
        if key in form:
            try:
                changes[key] = parse_amount(str(form.get(key))) or Decimal(empty)
            except (BillingError, ValueError, ArithmeticError) as exc:
                label, example = NUMBER_FIELDS[key]
                raise FeldFehler(
                    f"Beim {label} bitte nur eine Zahl eingeben, zum Beispiel {example}.", key
                ) from exc
    if "number_pattern" in form:
        pattern = str(form.get("number_pattern", "")).strip() or DEFAULT_PATTERN
        if not valid_pattern(pattern):
            raise ValueError("pattern")
        changes["number_pattern"] = pattern
    if "last_number_before" in form:
        changes["last_number_before"] = str(form.get("last_number_before", "")).strip()[:40]
    if "price_name" in form:
        changes["prices"] = _price_rows(form)
    if "payment_days" in form:
        try:
            days = int(str(form.get("payment_days") or 14).strip())
        except ValueError as exc:
            raise FeldFehler(
                "Beim Zahlungsziel bitte nur die Zahl der Tage eingeben, zum Beispiel 14.",
                "payment_days",
            ) from exc
        if not 0 <= days <= 120:
            raise FeldFehler(
                "Das Zahlungsziel muss zwischen 0 und 120 Tagen liegen.", "payment_days"
            )
        changes["payment_days"] = days
    if "tax_mode" in form:
        changes["tax_mode"] = (
            "regelbesteuerung" if form.get("tax_mode") == "regelbesteuerung" else "kleinunternehmer"
        )
    if form.get("provider") in PROVIDERS:
        changes["provider"] = form.get("provider")
    if form.get("effects") in EFFECTS:
        changes["effects"] = form.get("effects")
    if form.get("vorsatz") in haustier.VORSATZ:
        changes["vorsatz"] = form.get("vorsatz")
    if form.get("music") in _music_moods():
        changes["music"] = form.get("music")
    for key in form.getlist("checkboxes"):
        if key in CHECKBOXES:
            changes[key] = form.get(key) == "on"
    return replace(current, **changes)


MAX_UPLOAD = 30 * 1024 * 1024
# A waiting old invoice is named by secrets.token_urlsafe(16): exactly 22 of these characters.
STAGED_TOKEN = re.compile(r"[A-Za-z0-9_-]{22}")
# What the "Rechnung von früher" form needs, in its order, as named in "Nicht gefunden habe ich …".
EARLIER_NEEDED = (
    ("number", "die Rechnungsnummer"),
    ("customer", "den Kunden"),
    ("issue_date", "das Rechnungsdatum"),
    ("net", "den Betrag"),
    ("tax", "die Umsatzsteuer"),
)
MAX_PASTED_TEXT = 200_000


def _local(target) -> str:
    """Only addresses inside FRITS, so a form can't send Fritz to another website."""
    target = str(target or "/")
    return target if target.startswith("/") and not target.startswith("//") else "/"


def pasted_name(prefix: str = "notiz") -> str:
    """A readable name for pasted text, e.g. "notiz-2026-11-01-1403.txt"."""
    from datetime import datetime

    return f"{prefix}-{datetime.now():%Y-%m-%d-%H%M}.txt"


async def _saved_uploads(form, folder: Path, prefix: str = "notiz") -> tuple[list[Path], list[str]]:
    """Store every file of the form (field "files") and pasted text (field "text") in `folder`."""
    saved, problems = [], []
    for upload in form.getlist("files"):
        if not getattr(upload, "filename", None):
            continue
        try:
            saved.append(await _save_upload(upload, folder))
        except IngestError as exc:
            problems.append(f"{Path(upload.filename).name}: {exc}")
    text = str(form.get("text") or "").strip()
    if text:
        if len(text) > MAX_PASTED_TEXT:
            problems.append("Der eingefügte Text ist sehr lang. Bitte leg ihn als Datei ab.")
        else:
            saved.append(_save_text(text, folder, prefix))
    return saved, problems


async def _upload_text(upload) -> str:
    """The text inside one uploaded file, read here and then forgotten."""
    name = Path(str(upload.filename).replace("\\", "/")).name
    if name.lower().endswith(".vcf"):  # a contact dragged out of the Contacts app
        data = await upload.read(MAX_UPLOAD)
        return data.decode("utf-8", errors="replace")
    with TemporaryDirectory() as tmp:
        saved = await _save_upload(upload, Path(tmp))
        return extract_text(saved).text


def _save_text(text: str, folder: Path, prefix: str = "notiz") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    name = pasted_name(prefix)
    target, n = folder / name, 1
    while target.exists():
        target = folder / f"{Path(name).stem} ({n}).txt"
        n += 1
    target.write_text(text.replace("\r\n", "\n") + "\n", encoding="utf-8")
    return target


async def _save_upload(upload, folder: Path) -> Path:
    """Store one uploaded file under its own name (never a path), without overwriting anything."""
    name = Path(str(upload.filename).replace("\\", "/")).name.strip()
    if not name or name.startswith("."):
        raise IngestError("Dieser Dateiname geht nicht.")
    suffix = Path(name).suffix.lower()
    if suffix not in SUPPORTED:
        raise IngestError(f"FRITS kann Dateien vom Typ '{suffix or 'ohne Endung'}' nicht lesen.")
    data = await upload.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise IngestError("Die Datei ist größer als 30 MB.")
    folder.mkdir(parents=True, exist_ok=True)
    target, n = folder / name, 1
    while target.exists():
        target = folder / f"{Path(name).stem} ({n}){suffix}"
        n += 1
    target.write_bytes(data)
    return target


def _price_rows(form) -> list[dict]:
    """The price list table: one row per service, empty rows are skipped."""
    rows = []
    for name, unit, price in zip(
        form.getlist("price_name"),
        form.getlist("price_unit"),
        form.getlist("price_value"),
        strict=False,
    ):
        name = str(name).strip()
        if not name:
            continue
        amount = parse_amount(str(price))
        if amount is None or amount < 0:
            raise ValueError(f"no price for {name}")
        rows.append(
            {"name": name[:80], "unit": unit if unit in UNITS else "Stk", "price": str(amount)}
        )
    return rows


def _open_drafts(conn, current: Settings, year: int | None = None) -> list[dict]:
    rows = conn.execute("SELECT * FROM drafts WHERE status = 'draft' ORDER BY id DESC").fetchall()
    year = year or date.today().year
    result = []
    for row in rows:
        draft = Draft.from_json(row["data"])
        sums = draft_totals(draft, current)
        ready, grenze = not blockers(draft, current), False
        if ready and draft.kind != "quote":
            # Lena (Runde 75): over 100,000 € a draft is not "bereit", writing it would fail
            grenze = bool(limit_check(conn, current, year, sums.net)[0])
            ready = not grenze
        result.append(
            {
                "id": row["id"],
                "created": row["created"],
                "draft": draft,
                "sums": sums,
                "ready": ready,
                "grenze": grenze,
            }
        )
    return result


def _inbox_files(ws: Workspace) -> list[Path]:
    return sorted(p for p in ws.inbox.iterdir() if p.is_file() and not p.name.startswith("."))


def _check_me_files(ws: Workspace, conn=None) -> list[dict]:
    """The files waiting under "Bitte einmal ansehen", each with why it is there and whether
    the AI saw its blacked-out text (it did when it sorted the file as a letter)."""
    from frits.pipeline import file_hash

    result = []
    for path in sorted(ws.check_me.iterdir()):
        if not path.is_file() or path.name.endswith(".grund.txt") or path.name.startswith("."):
            continue
        reason = path.with_name(path.name + ".grund.txt")
        gesehen = None
        if conn is not None:
            row = conn.execute(
                "SELECT sent_text FROM jobs WHERE sha256 = ?", (file_hash(path),)
            ).fetchone()
            gesehen = row["sent_text"] if row and row["sent_text"] else None
        result.append(
            {
                "name": path.name,
                "reason": reason.read_text(encoding="utf-8").strip() if reason.exists() else "",
                "gesehen": gesehen,
            }
        )
    return result


def _in_der_steuer_quest(conn, path: Path) -> int | None:
    """The tax year whose Steuer-Quest already keeps this very file, if any."""
    import sqlite3

    from frits.pipeline import file_hash

    try:
        row = conn.execute(
            "SELECT jahr FROM steuer_dateien WHERE sha256 = ? ORDER BY jahr DESC",
            (file_hash(path),),
        ).fetchone()
    except sqlite3.OperationalError:  # the Steuer-Quest was never opened
        return None
    return row["jahr"] if row else None


def _einstellungen_link(notes: list[str]) -> tuple[str, str] | None:
    """The button to the settings, only where the note asks to change them: for a year long
    over it is about correcting invoices, the settings don't help (Lena Runde 82)."""
    if any("Einstellungen" in note for note in notes):
        return ("/settings#steuern", "Zu den Einstellungen")
    return None


_ZURUECK = re.compile(r"/drafts/\d{1,9}")


def _zurueck(value) -> str | None:
    """Where "Zurück" after saving the settings leads: only a draft of this FRITS, never an
    address from outside."""
    value = str(value or "")
    return value if _ZURUECK.fullmatch(value) else None


def _apply_form(draft: Draft, form, customer_by, current: Settings) -> None:
    chosen = str(form.get("customer", ""))
    if chosen:
        set_customer(draft, customer_by(chosen))
    lines = []
    fields = zip(
        form.getlist("description"),
        form.getlist("date"),
        form.getlist("quantity"),
        form.getlist("unit"),
        form.getlist("price"),
        strict=False,
    )
    # The VAT column only shows with Regelbesteuerung; without it every line keeps the normal rate.
    rates = [str(v) for v in form.getlist("vat")]
    for index, (description, when, quantity, unit, price) in enumerate(fields):
        if not str(description).strip() and not str(quantity).strip():
            continue  # the empty row at the bottom
        what = str(description).strip() or "der neuen Position"
        if not str(description).strip():
            # Tester Leonie (2026-11-28): „Jede Position braucht eine Beschreibung“ sagte nicht,
            # welche. Jetzt zeigt die Meldung auf das leere Feld.
            raise FeldFehler(
                f"Position {index + 1} hat noch keine Beschreibung. Was hast du da gemacht?",
                f"description:{index}",
            )
        try:
            amount = parse_amount(str(quantity))
        except BillingError:
            raise FeldFehler(
                f"Bei der Menge von „{what}“ bitte nur eine Zahl eingeben, zum Beispiel 2.",
                f"quantity:{index}",
            ) from None
        if amount is None:
            raise FeldFehler(f"Bei „{what}“ fehlt die Menge.", f"quantity:{index}")
        unit = str(unit) if unit in UNITS else "Stk"
        try:
            given = parse_amount(str(price))
        except BillingError:
            raise FeldFehler(
                f"Beim Preis von „{what}“ bitte nur eine Zahl eingeben, zum Beispiel 80.",
                f"price:{index}",
            ) from None
        if given is None:  # an empty price field takes the price list's price, if one fits
            customer = customer_by(draft.customer_id) if draft.customer_id else None
            given = unit_price(unit, customer, current, str(description))
        chosen_rate = rates[index] if index < len(rates) else ""
        rate = Decimal(chosen_rate) if chosen_rate in ("19", "7", "0") else None
        lines.append(reviewed_line(str(description), str(when), amount, unit, given, rate))
    draft.lines = lines
    if form.get("questions_done") == "on":
        draft.questions = []


def _earlier_net(text: str) -> Decimal | None:
    """The amount of an old invoice, the way it is printed on it ("600,00 EUR")."""
    try:
        return parse_amount(text)
    except BillingError as exc:
        raise BillingError(str(exc), feld="net") from None


def _paid_day(value, day: date) -> date:
    """The payment date from the form; empty means today. Never in the future."""
    text = str(value or "").strip()
    if not text:
        return day
    try:
        paid = date.fromisoformat(text)
    except ValueError:
        raise BillingError("Das Zahldatum verstehe ich nicht.") from None
    if paid > day:
        raise BillingError("Das Zahldatum liegt in der Zukunft.")
    return paid


def _local(url, default: str = "/invoices") -> str:
    """A page of FRITS to go back to; anything else (another site) goes to the default."""
    text = str(url or "")
    safe = text.startswith("/") and not text.startswith(("//", "/\\"))
    return text if safe else default


def elster_amount(value, whole: bool = True) -> str:
    """How ELSTER wants an amount typed: "1234" (whole euros) or "123,45", no dots."""
    amount = Decimal(value)
    if whole:
        return str(int(amount))
    return f"{amount:.2f}".replace(".", ",")


def price_in(value) -> str:
    """A price in an input field: "0,30" and "59,80", not "0,3"; more decimals stay."""
    if value in (None, ""):
        return ""
    value = Decimal(value)
    if value == value.quantize(Decimal("0.01")):
        return f"{value:.2f}".replace(".", ",")
    return de_number(value)


def _draft_hints(draft: Draft, customer: Customer | None) -> list[str]:
    """Things worth a second look before the number is fixed. They never block."""
    hints = []
    if customer and customer.gutschrift and draft.kind != "quote":
        hints.append(
            f"{customer.display_name} rechnet per Gutschrift ab. Stell dann keine eigene Rechnung, "
            "sonst gibt es zwei Rechnungen über dieselbe Leistung (§ 14c UStG). Trag die "
            "Gutschrift stattdessen beim Kunden ein, dann zählt das Geld trotzdem."
        )
    if customer and customer.privat and customer.land != "DE":
        hints.append(
            "Privatperson im Ausland: FRITS rechnet mit deutscher Umsatzsteuer. Bei manchen "
            "Leistungen, etwa Nutzungsrechten an Privatleute außerhalb der EU, ist das anders. "
            "Frag im Zweifel deine Steuerberatung."
        )
    for line in draft.lines:
        if line.unit in ("pauschal", "Stk") and line.unit_price and 0 < line.unit_price < 10:
            hints.append(
                f"Sehr kleiner Preis bei „{line.description}“: {eur(line.unit_price)}. "
                "Stimmt das? Tausend schreibst du als 1.400 oder 1400."
            )
    return hints


def _vat_id(value, land: str) -> str | None:
    """EU VAT IDs are written without spaces ("ATU12345678"); others stay as typed (Swiss UID)."""
    text = " ".join(str(value or "").split())
    if not text:
        return None
    return text.replace(" ", "").upper() if land in EU_COUNTRIES or land == "DE" else text


def _one_line(value) -> str | None:
    """Addresses are typed on several lines and stored as one: "Weg 1, 12345 Ort"."""
    parts = [p.strip() for p in str(value or "").replace("\r", "").split("\n")]
    return ", ".join(p for p in parts if p) or None


def _pdf(path: str | Path | None, folder: Path) -> FileResponse:
    if not path:
        raise HTTPException(404)
    pdf = Path(path).resolve()
    if not pdf.is_file() or folder.resolve() not in pdf.parents:
        raise HTTPException(404)
    return FileResponse(
        pdf, media_type="application/pdf", filename=pdf.name, content_disposition_type="inline"
    )
