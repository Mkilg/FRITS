// FRITS im Browser: the page around the app. It starts Python (Pyodide) in a worker, shows the
// app in a frame and passes the frame's requests (via the service worker) to FRITS.
import { faelligkeit } from "./erinnerung.js";

const BASE = new URL("./", location.href).href;
const APP_PATH = new URL("app", BASE).pathname; // e.g. "/FRITS/app"
const $ = (id) => document.getElementById(id);

// --- which browser, which device ----------------------------------------------------------
// Every browser on an iPhone or iPad is Safari inside (WebKit), with Safari's rules.
const UA = navigator.userAgent;
const IOS = /iPad|iPhone|iPod/.test(UA) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const SAFARI = IOS || (/Safari\//.test(UA) && !/Chrome|Chromium|CriOS|FxiOS|EdgiOS|Edg\/|OPR|Firefox/.test(UA));
const ALS_APP = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const HANDY = IOS || /Android|Mobile/.test(UA);
document.documentElement.classList.toggle("ios", IOS);
document.documentElement.classList.toggle("safari", SAFARI);

// Small notes about this browser (last backup, hints shown). Private windows may refuse them.
function merke(key, wert) {
  try { wert == null ? localStorage.removeItem(key) : localStorage.setItem(key, String(wert)); } catch { /* private */ }
}
function weiss(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function fortschritt(text, anteil) {
  $("laden-text").textContent = text;
  if (anteil != null) $("laden-balken").style.width = Math.max(3, Math.round(anteil * 100)) + "%";
}

function stopp(titel, text) {
  $("laden").classList.add("fehler");
  $("laden").querySelector("h1").textContent = titel;
  fortschritt(text);
  $("laden").querySelector(".balken").hidden = true;
}

function meldung(titel, text) {
  $("fehler-titel").textContent = titel;
  $("fehler-text").textContent = text;
  $("fehler").showModal();
}

async function serviceWorkerBereit() {
  if (!("serviceWorker" in navigator)) {
    stopp("Dieser Browser kann FRITS nicht starten",
      "Bitte nimm einen aktuellen Safari, Chrome, Edge oder Firefox. In einem privaten Fenster geht es oft auch nicht.");
    return false;
  }
  await navigator.serviceWorker.register("sw.js");
  await navigator.serviceWorker.ready;
  if (!navigator.serviceWorker.controller || !self.crossOriginIsolated) {
    // First visit: the service worker is there now, but this page was loaded before it.
    const versuche = Number(sessionStorage.getItem("frits-neu") || "0");
    if (versuche < 2) {
      sessionStorage.setItem("frits-neu", String(versuche + 1));
      location.reload();
      return false;
    }
    stopp("FRITS kann hier nicht starten",
      "Der Browser erlaubt die nötige Abschirmung nicht (cross-origin isolation). Bitte nimm einen aktuellen Browser und kein privates Fenster.");
    return false;
  }
  sessionStorage.removeItem("frits-neu");
  return true;
}

function einTabSperre() {
  // Two tabs would each have their own copy of the data and overwrite each other.
  return new Promise((resolve) => {
    if (!navigator.locks) return resolve(true);
    navigator.locks.request("frits-tab", { ifAvailable: true }, (lock) => {
      if (!lock) { resolve(false); return; }
      resolve(true);
      return new Promise(() => {}); // hold the lock while this tab is open
    });
  });
}

let pyWorker, helperWorker;
let naechsteId = 1;
const offen = new Map();

function anPython(message, transfer = []) {
  const id = naechsteId++;
  return new Promise((resolve, reject) => {
    offen.set(id, { resolve, reject });
    pyWorker.postMessage({ ...message, id }, transfer);
  });
}

function startWorker(manifest, modellAus) {
  const ctl = new Int32Array(new SharedArrayBuffer(8));
  const data = new Uint8Array(new SharedArrayBuffer(8 * 1024 * 1024));
  const kanal = new MessageChannel();

  helperWorker = new Worker("helper-worker.js", { type: "module" });
  helperWorker.postMessage({ type: "start", base: BASE, ctl, data, port: kanal.port2, modellAus, handy: HANDY, safari: SAFARI }, [kanal.port2]);
  helperWorker.onmessage = (e) => {
    const m = e.data;
    if (m.type === "modell") modellStatus(m);
  };
  helperWorker.onerror = (e) => console.warn("FRITS-Helfer:", e.message || e);

  pyWorker = new Worker("py-worker.js", { type: "module" });
  pyWorker.onmessage = (e) => {
    const m = e.data;
    if (m.type === "fortschritt") return fortschritt(m.text, m.anteil);
    if (m.type === "gespeichert") return speicherStatus(m.ok);
    const warten = offen.get(m.id);
    if (!warten) return;
    offen.delete(m.id);
    m.error ? warten.reject(new Error(m.error)) : warten.resolve(m);
  };
  pyWorker.onerror = (e) => stopp("FRITS ist abgestürzt", String(e.message || e));
  return anPython(
    { type: "start", base: BASE, prefix: APP_PATH, manifest, ctl, data, port: kanal.port1 },
    [kanal.port1],
  );
}

// --- protect the data: persistent storage, backup reminder ---------------------------------
let dauerhaft = false; // the browser promised not to clear FRITS's storage on its own

async function speicherSchuetzen() {
  try {
    if (!navigator.storage) return;
    dauerhaft = (await navigator.storage.persisted?.()) || (await navigator.storage.persist?.()) || false;
  } catch { dauerhaft = false; }
}

function tageSeit(datum) {
  if (!datum) return null;
  const ms = Date.parse(heute()) - Date.parse(datum);
  return Number.isFinite(ms) ? Math.max(0, Math.round(ms / 86400000)) : null;
}

function aenderungen() {
  return Number(weiss("frits-aenderungen") || "0");
}

function geaendert() {
  // Counts saves since the last backup (every form FRITS answers), to remind at the right time.
  if (!aenderungen()) merke("frits-erste-aenderung", heute());
  merke("frits-aenderungen", aenderungen() + 1);
  sicherungStand();
}

// Once, when there is something worth keeping and FRITS is back on its start page: explain
// Safari's 7-day rule and what helps.
function vielleichtSafariHinweis(pfad) {
  // Not skipped when Safari promised persistent storage: whether that also lifts the 7-day rule
  // isn't documented, and a backup is worth it either way.
  if (!SAFARI || ALS_APP || weiss("frits-safari-hinweis")) return;
  if (pfad !== "/" || aenderungen() < 3) return;
  merke("frits-safari-hinweis", heute());
  setTimeout(safariHinweis, 800);
}

function gesichert() {
  merke("frits-letzte-sicherung", heute());
  merke("frits-aenderungen", 0);
  merke("frits-erste-aenderung", null);
  sicherungStand();
}

function sicherungStand() {
  const letzte = weiss("frits-letzte-sicherung");
  const faellig = faelligkeit({ letzte, aenderungen: aenderungen(), erste: weiss("frits-erste-aenderung"), heuteIso: heute() });
  const t = tageSeit(letzte);
  const stand = $("sicherung-stand");
  if (faellig) {
    stand.textContent = "Sicherung fällig";
    stand.append(Object.assign(document.createElement("span"), { className: "lang", textContent: `: ${faellig}` }));
  } else {
    stand.textContent = letzte == null ? "" : t === 0 ? "Gesichert: heute" : t === 1 ? "Gesichert: gestern" : `Gesichert: vor ${t} Tagen`;
  }
  stand.classList.toggle("warnung", Boolean(faellig));
  $("sichern").classList.toggle("faellig", Boolean(faellig));
}

function safariHinweis() {
  if ($("safari").open || document.querySelector("dialog[open]")) return;
  $("safari").showModal();
}

async function speicherInfo() {
  const el = $("info-speicher");
  let text = SAFARI && !ALS_APP
    ? "Safari kann die Daten löschen (mehr dazu im nächsten Punkt)."
    : dauerhaft
      ? "Dieser Browser hat zugesagt, die FRITS-Daten nicht von selbst zu löschen."
      : "Der Browser darf die Daten löschen, wenn das Gerät sehr voll ist.";
  try {
    const { usage } = await navigator.storage.estimate();
    if (usage) text += ` Belegt: etwa ${Math.max(1, Math.round(usage / 1e6))} MB.`;
  } catch { /* not offered */ }
  const letzte = weiss("frits-letzte-sicherung");
  text += letzte ? ` Letzte Sicherung: ${letzte.split("-").reverse().join(".")}.` : " Noch keine Sicherung.";
  el.textContent = text;
}

function speicherStatus(ok) {
  const el = $("speicher-status");
  el.textContent = ok ? "gespeichert" : "Speichern fehlgeschlagen!";
  el.classList.toggle("warnung", !ok);
}

// On a phone the 180 MB model can be too much for the memory, and iOS then silently reloads the
// tab. If loading broke off twice in a row, FRITS leaves the model out on this device: nothing goes
// to an AI then (that needs the model), everything else works.
function modellWacht() {
  if (!HANDY) return false;
  if (weiss("frits-modell-laedt")) {
    merke("frits-modell-abbrueche", Number(weiss("frits-modell-abbrueche") || "0") + 1);
    merke("frits-modell-laedt", null);
  }
  if (Number(weiss("frits-modell-abbrueche") || "0") >= 2) merke("frits-modell-aus", heute());
  return Boolean(weiss("frits-modell-aus"));
}

function modellStatus(m) {
  const el = $("modell-status");
  document.documentElement.dataset.modell = m.status; // for the tests: laedt, bereit, fehler, aus
  if (HANDY && m.status === "laedt" && !weiss("frits-modell-laedt")) merke("frits-modell-laedt", heute());
  if (m.status === "bereit") { merke("frits-modell-laedt", null); merke("frits-modell-abbrueche", null); }
  if (m.status === "fehler") merke("frits-modell-laedt", null);
  if (m.status === "aus") {
    el.innerHTML = '<span class="warnung">Schwärz-Modell aus</span> (zu groß für dieses Gerät, KI aus, alles andere geht) <button type="button" id="modell-nochmal">Nochmal versuchen</button>';
    $("modell-nochmal").addEventListener("click", () => {
      ["frits-modell-aus", "frits-modell-laedt", "frits-modell-abbrueche"].forEach((k) => merke(k, null));
      location.reload();
    });
    return;
  }
  if (m.status === "laedt") {
    el.innerHTML = `<span class="lang">Schwärz-Modell kommt einmalig von Hugging Face: </span><span class="kurz">Schwärz-Modell lädt: </span>${Math.round(m.anteil * 100)} %`;
    el.title = "Das Schwärz-Modell kommt einmalig von Hugging Face und bleibt dann in diesem Browser.";
  }
  else if (m.status === "bereit") el.textContent = "";
  else if (m.status === "fehler") el.innerHTML = '<span class="warnung">Schwärz-Modell fehlt</span> (KI aus, alles andere geht)';
}

// The service worker hands us the app frame's requests.
navigator.serviceWorker?.addEventListener("message", async (event) => {
  const m = event.data || {};
  const port = event.ports[0];
  if (m.type === "bist-du-frits") { port.postMessage({ ja: Boolean(pyWorker) }); return; }
  if (m.type !== "anfrage") return;
  try {
    const answer = await anPython(
      { type: "anfrage", method: m.method, url: m.url, headers: m.headers, body: m.body },
      m.body ? [m.body] : [],
    );
    port.postMessage({ status: answer.status, headers: answer.headers, body: answer.body }, [answer.body]);
    if (m.method !== "GET" && m.method !== "HEAD" && answer.status < 400) geaendert();
  } catch (err) {
    port.postMessage({ error: String(err.message || err) });
  }
});

function rahmenPfad() {
  // The app's address shows after "#", so reloading the page returns to the same screen.
  const pfad = location.hash.startsWith("#/") ? location.hash.slice(1) : "/";
  return APP_PATH + pfad;
}

function zeigeApp() {
  const frame = $("app");
  frame.src = rahmenPfad();
  frame.addEventListener("load", () => {
    try {
      const doc = frame.contentDocument;
      const loc = frame.contentWindow.location;
      if (loc.pathname.startsWith(APP_PATH)) {
        const pfad = loc.pathname.slice(APP_PATH.length) || "/";
        history.replaceState(null, "", "#" + pfad + loc.search);
        vielleichtSafariHinweis(pfad);
      }
      document.title = doc.title ? `${doc.title} · im Browser` : "FRITS im Browser";
    } catch { /* not our page */ }
  });
  $("laden").hidden = true;
  frame.hidden = false;
  $("leiste").hidden = false;
}

function herunterladen(bytes, name) {
  const url = URL.createObjectURL(new Blob([bytes], { type: "application/zip" }));
  const a = Object.assign(document.createElement("a"), { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

function heute() {
  // The local date (toISOString would give yesterday's date late in the evening in Germany).
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function teilenGeht(datei) {
  try { return IOS && Boolean(navigator.canShare?.({ files: [datei] })); } catch { return false; }
}

// On an iPhone a download from a home-screen app can get lost, and the share sheet needs a fresh
// tap. So the finished backup waits on a card: "In Dateien sichern" (share sheet) or download.
function sicherungAnbieten(datei, { titel, ueberspringen = false } = {}) {
  return new Promise((resolve) => {
    const dlg = $("fertig");
    $("fertig-titel").textContent = titel || "Deine Sicherung ist fertig";
    $("fertig-name").textContent = datei.name;
    $("fertig-weiter").hidden = !ueberspringen;
    let ok = false;
    const fertig = () => { ok = true; dlg.close(); };
    $("fertig-teilen").onclick = () => {
      navigator.share({ files: [datei], title: datei.name }).then(fertig, (err) => {
        if (err && err.name === "AbortError") return; // closed the share sheet: the card stays
        $("fertig-teilen").hidden = true; // sharing doesn't work here: the download is left
      });
    };
    $("fertig-laden").onclick = () => { herunterladen(datei, datei.name); fertig(); };
    dlg.addEventListener("close", () => resolve(ok), { once: true });
    $("fertig-teilen").hidden = false;
    dlg.showModal();
  });
}

async function sichern(name, optionen) {
  const answer = await anPython({ type: "sicherung" });
  const datei = new File([answer.body], name || `FRITS-Sicherung-${heute()}.zip`, { type: "application/zip" });
  if (teilenGeht(datei)) {
    if (await sicherungAnbieten(datei, optionen)) { gesichert(); bestaetigen("Sicherung gesichert ✓"); }
    return;
  }
  herunterladen(datei, datei.name);
  gesichert();
  bestaetigen(IOS ? "Sicherung geladen ✓ (Dateien-App › Downloads)" : "Sicherung geladen ✓ (im Download-Ordner)");
}

// A short "done" in the bar, so a click on a button never goes unanswered.
let bestaetigtTimer = null;
function bestaetigen(text) {
  const stand = $("sicherung-stand");
  clearTimeout(bestaetigtTimer);
  stand.textContent = text;
  stand.classList.remove("warnung");
  stand.classList.add("frisch");
  bestaetigtTimer = setTimeout(() => { stand.classList.remove("frisch"); sicherungStand(); }, 8000);
}

async function einspielen(file) {
  const ok = confirm(
    `„${file.name}“ einspielen?\n\nDas ersetzt alles, was jetzt in FRITS in diesem Browser ist. ` +
    "Zur Sicherheit lädt FRITS deinen jetzigen Stand vorher als Sicherung herunter.");
  if (!ok) return;
  await sichern(`FRITS-vor-dem-Einspielen-${heute()}.zip`,
    { titel: "Erst deinen jetzigen Stand sichern", ueberspringen: true });
  const bytes = await file.arrayBuffer();
  const answer = await anPython({ type: "einspielen", body: bytes }, [bytes]);
  gesichert(); // what is in FRITS now is exactly that backup
  meldung("Sicherung eingespielt",
    `Alles aus „${file.name}“ ist wieder da: Rechnungen, Kunden, Belege und Einstellungen (${answer.count} Dateien). ` +
    "Dein KI-Schlüssel ist nie in einer Sicherung. Auf einem neuen Gerät trägst du ihn unter Einstellungen neu ein.");
  $("app").src = APP_PATH + "/";
}

function knoepfe() {
  $("sichern").addEventListener("click", () => sichern().catch((e) => meldung("Sicherung fehlgeschlagen", e.message)));
  $("einspielen").addEventListener("change", (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (file) einspielen(file).catch((err) => meldung("Einspielen fehlgeschlagen", err.message));
  });
  $("info-knopf").addEventListener("click", () => { speicherInfo(); $("info").showModal(); });
  $("safari-sichern").addEventListener("click", () => {
    $("safari").close();
    sichern().catch((e) => meldung("Sicherung fehlgeschlagen", e.message));
  });
  $("fertig-weiter").addEventListener("click", () => $("fertig").close());
  $("info-einspielen").addEventListener("click", () => { $("info").close(); $("einspielen").click(); });
  $("testversion-link").addEventListener("click", (e) => { e.preventDefault(); speicherInfo(); $("info").showModal(); });
  // Write everything to the browser's storage before the tab goes away.
  addEventListener("pagehide", () => pyWorker?.postMessage({ type: "speichern" }));
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") pyWorker?.postMessage({ type: "speichern" });
  });
}

async function main() {
  if (!(await serviceWorkerBereit())) return;
  if (!(await einTabSperre())) {
    stopp("FRITS ist schon offen",
      "FRITS läuft schon in einem anderen Tab oder Fenster. Bitte arbeite dort weiter (zwei Tabs würden sich gegenseitig überschreiben).");
    return;
  }
  await speicherSchuetzen();
  const modellAus = modellWacht();
  fortschritt("Lade die Liste der Programmteile …", 0.02);
  const manifest = await (await fetch("manifest.json", { cache: "no-cache" })).json();
  let info;
  try {
    info = await startWorker(manifest, modellAus);
  } catch (err) {
    stopp("FRITS konnte nicht starten", String(err.message || err));
    return;
  }
  navigator.serviceWorker.controller.postMessage({ type: "ich-bin-frits" });
  knoepfe();
  sicherungStand();
  zeigeApp();
  if (modellAus) modellStatus({ status: "aus" });
  // With an AI key set up, load the redaction model in the background (about 180 MB, once),
  // so the first AI step doesn't wait for it. Without a key nobody needs it yet. Not on a phone:
  // there it may be mobile data, and the memory is better spent when it is really needed.
  else if (info.hatSchluessel && !HANDY) setTimeout(() => helperWorker.postMessage({ type: "modell-vorladen" }), 4000);
}

main().catch((err) => stopp("FRITS konnte nicht starten", String(err.message || err)));
