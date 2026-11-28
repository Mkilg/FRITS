// End-to-end check of the browser version in a real browser (Playwright).
//
//   uv run python browser/build.py && node browser/tests/e2e.cjs
//   FRITS_E2E_BROWSER=webkit node browser/tests/e2e.cjs          # Safari's engine (Mac)
//   FRITS_E2E_BROWSER=webkit FRITS_E2E_GERAET="iPhone 13" …      # Safari on an iPhone
//
// It serves dist/ under /FRITS/ like GitHub Pages, starts with an empty browser profile and
// walks through: start, setup with a (wrong) Claude key, reading an old invoice from a photo,
// customer, invoice with PDF and e-invoice, reload (data still there), backup and restore,
// window sizes. The 180 MB redaction model can't be downloaded in tests, so a small word list
// stands in for it (the same answer format). Screenshots go to $FRITS_E2E_SHOTS if set.
"use strict";
const playwright = require("playwright");
const ENGINE = process.env.FRITS_E2E_BROWSER || "chromium";
const browserType = playwright[ENGINE];
const GERAET = process.env.FRITS_E2E_GERAET ? playwright.devices[process.env.FRITS_E2E_GERAET] : null;
if (process.env.FRITS_E2E_GERAET && !GERAET) throw new Error("unknown device " + process.env.FRITS_E2E_GERAET);
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const assert = require("node:assert/strict");

const HERE = __dirname;
const BROWSER = path.dirname(HERE);
const PORT = Number(process.env.FRITS_E2E_PORT || 8811);
const BASE = `http://localhost:${PORT}/FRITS/`;
const SHOTS = process.env.FRITS_E2E_SHOTS;
// With FRITS_E2E_ECHTES_MODELL=1 the real redaction model comes from Hugging Face (about 180 MB,
// needs internet), instead of the small word list. That checks the model really loads.
const ECHT = Boolean(process.env.FRITS_E2E_ECHTES_MODELL);
const NAV_MS = ECHT ? 600000 : 120000;
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "frits-e2e-"));
if (SHOTS) fs.mkdirSync(SHOTS, { recursive: true });

function overlay() {
  // The real helper worker, with the model call replaced by a word list.
  const dir = path.join(tmp, "overlay");
  fs.mkdirSync(dir, { recursive: true });
  const real = fs.readFileSync(path.join(BROWSER, "dist", "helper-worker.js"), "utf8");
  const marker = "async function findeNamen(text) {";
  assert.ok(real.includes(marker), "helper-worker.js changed: update the test double");
  const fake = `const TEST_NAMEN = { Berger: "PER", Martina: "PER", Fritz: "PER", Beispiel: "PER", Hamburg: "LOC", Lüneburg: "LOC" };
async function findeNamen(text) {
  const out = [];
  for (const [w, label] of Object.entries(TEST_NAMEN)) {
    for (let i = text.indexOf(w); i >= 0; i = text.indexOf(w, i + 1)) out.push({ label, start: i, end: i + w.length });
  }
  return out;
}
async function findeNamenEcht(text) {`;
  fs.writeFileSync(path.join(dir, "helper-worker.js"), real.replace(marker, fake));
  return dir;
}

async function startServer() {
  const args = [path.join(BROWSER, "serve.py"), "--port", String(PORT), "--prefix", "/FRITS"];
  if (!ECHT) args.push("--overlay", overlay());
  const server = spawn("python3", args, { stdio: "ignore" });
  // Wait until it answers (Python starts slowly on some machines).
  for (let i = 0; i < 150; i++) {
    const da = await new Promise((resolve) => {
      http.get(BASE + "manifest.json", (res) => { res.resume(); resolve(res.statusCode === 200); }).on("error", () => resolve(false));
    });
    if (da) return server;
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error("the test web server did not start");
}

async function shot(page, name) {
  if (SHOTS) await page.screenshot({ path: path.join(SHOTS, name + ".png") });
}

function optionen(viewport) {
  // On a phone the device decides the window (and touch); elsewhere the given size.
  return GERAET ? { ...GERAET, acceptDownloads: true } : { viewport, acceptDownloads: true };
}

async function openFrits(profile, viewport = { width: 1440, height: 900 }, hash = "") {
  const ctx = await browserType.launchPersistentContext(profile, optionen(viewport));
  const page = ctx.pages()[0] || (await ctx.newPage());
  letzteSeite = page;
  page.on("dialog", (d) => d.accept());
  if (process.env.FRITS_E2E_DEBUG) {
    page.on("console", (m) => console.log("   [page]", m.text().slice(0, 200)));
    page.on("worker", (w) => w.on("console", (m) => console.log("   [worker]", m.text().slice(0, 200))));
  }
  const t0 = Date.now();
  await page.goto(BASE + hash);
  try {
    await page.waitForSelector("#app:not([hidden])", { timeout: 120000 });
  } catch (err) {
    // Say where the start got stuck, then try once more like a person would (reload).
    const stand = await page.evaluate(() => ({
      laden: document.getElementById("laden")?.innerText.replace(/\s+/g, " ").slice(0, 300),
      controller: Boolean(navigator.serviceWorker?.controller),
      isoliert: self.crossOriginIsolated,
      neu: sessionStorage.getItem("frits-neu"),
    })).catch((e) => String(e));
    console.log("    Start hängt:", JSON.stringify(stand));
    await page.reload();
    await page.waitForSelector("#app:not([hidden])", { timeout: 120000 });
    console.log("    nach Neuladen gestartet");
  }
  const startMs = Date.now() - t0;
  const frame = () => page.frames().find((f) => f.url().includes("/FRITS/app"));
  for (let i = 0; i < 100 && !frame(); i++) await page.waitForTimeout(100);
  await frame().waitForLoadState();
  const f = () => frame();
  const nav = async (action) => {
    if (process.env.FRITS_E2E_SPUR) console.log("    nav von", f().url());
    await Promise.all([f().waitForNavigation({ timeout: NAV_MS }), action()]);
  };
  const go = (p) => nav(() => page.evaluate((u) => { document.getElementById("app").src = u; }, "/FRITS/app" + p));
  return { ctx, page, f, nav, go, startMs };
}

const steps = [];
let letzteSeite = null; // for a picture when something fails
// A backup either downloads right away or, where the browser can share files (Safari on an
// iPhone or a Mac), first shows the card "Deine Sicherung ist fertig". There we take "Herunterladen".
async function sicherungAbholen(page, ausloesen) {
  const dl = page.waitForEvent("download", { timeout: 60000 });
  const karte = page.waitForSelector("#fertig[open]", { timeout: 60000 }).then(() => "karte", () => null);
  await ausloesen();
  const erstes = await Promise.race([dl.then(() => "download"), karte]);
  if (erstes === "karte") {
    console.log("    Sicherung: Teilen-Karte erscheint (Safari kann Dateien teilen)");
    assert.match(await page.locator("#fertig").innerText(), /In Dateien sichern/);
    await page.click("#fertig-laden");
  }
  return dl;
}

async function step(name, fn) {
  const t = Date.now();
  await fn();
  steps.push(`ok  ${name} (${((Date.now() - t) / 1000).toFixed(1)} s)`);
  console.log(steps[steps.length - 1]);
}

(async () => {
  let server = await startServer();
  console.log(`Browser: ${ENGINE} ${browserType.name()}${GERAET ? " als " + process.env.FRITS_E2E_GERAET : ""}`);
  const profile = path.join(tmp, "profil");
  let failed = false;
  try {
    let s = await openFrits(profile, undefined, "#/setup/welcome");
    console.log(`FRITS started in ${(s.startMs / 1000).toFixed(1)} s (first visit)`);
    const { page, f, nav, go } = s;
    // Buttons with data-confirm ask on a card inside the page (frits.js rueckfrage), no longer
    // with the browser's own dialog; answer it with "yes", like page.on("dialog") does for the rest.
    const click = (sel) => nav(async () => {
      const fragt = await f().locator(sel).first().getAttribute("data-confirm");
      await f().click(sel);
      if (fragt) await f().click("dialog.rueckfrage-karte[open] .row button:first-child");
    });

    // Own details first, the AI after (tester Leonie, 28.11.): welcome, details, tax, AI, key.
    await step("Foto einer alten Rechnung lesen (Tesseract im Browser)", async () => {
      await click("button[value=next]");
      // On the Mac runner the same invoice also comes as an iPhone photo (HEIC, made with sips):
      // Safari can show it, so frits.js turns it into a JPG before FRITS reads it.
      const foto = process.env.FRITS_E2E_HEIC || path.join(HERE, "alte-rechnung.png");
      console.log("    Foto:", path.basename(foto));
      await f().setInputFiles("input[name=files]", foto);
      await page.waitForFunction(() => {
        const doc = document.getElementById("app").contentDocument;
        return doc && doc.querySelector("[name=email]") && doc.querySelector("[name=email]").value;
      }, null, { timeout: 120000 }).catch(async (e) => {
        console.log((await f().locator("body").innerText()).slice(-1200));
        throw e;
      });
      const v = await f().evaluate(() => Object.fromEntries(["email", "iban", "phone"].map((n) => [n, document.querySelector(`[name=${n}]`).value])));
      assert.equal(v.email, "fritz@example.de");
      assert.equal(v.iban.replace(/\s/g, ""), "DE89370400440532013000");
      await shot(page, "02-foto-gelesen");
    });

    await step("Einrichtung: Angaben, Steuer, KI wählen, Schlüssel testen", async () => {
      await f().fill("input[name=name]", "Fritz Beispiel");
      await f().fill("textarea[name=address]", "Musterweg 1\n20095 Hamburg");
      await f().fill("input[name=hourly_rate]", "60");
      await click("button[value=next]");
      await f().check("input[value=kleinunternehmer]");
      await click("button[value=next]");
      await f().check("input[value=claude]");
      await click("button[value=next]");
      await f().fill("input[name=api_key]", "sk-ant-api03-absichtlich-falsch");
      await click("button[value=test]");
      const text = await f().locator("main").innerText();
      assert.match(text, /nur in diesem Browser auf diesem Gerät/);
      assert.doesNotMatch(text, /Schlüsselbund/);
      // Either Claude answered "unknown key" (internet) or there was no connection (offline CI).
      assert.match(text, /Claude kennt diesen Schlüssel nicht|Keine Verbindung zu Claude/);
      console.log("    Claude:", /kennt diesen Schlüssel nicht/.test(text) ? "hat geantwortet (401)" : "nicht erreichbar");
      await shot(page, "01-schluessel");
    });

    await step("Einrichtung abschließen, Schwärzen-Test", async () => {
      await click("button[value=next]");
      if (ECHT) {
        // Names the word list doesn't know: only the real model finds them.
        await f().fill("textarea[name=text]", "Gestern rief Jonas Albrecht von der Bäckerei Sonnenschein aus Bielefeld an.\n" +
          await f().inputValue("textarea[name=text]"));
      }
      await click("button[value=redact]");
      const ki = await f().locator("main").innerText();
      if (ECHT) {
        const gesehen = await f().locator("pre.redacted").last().innerText();
        console.log("    Das sieht die KI:", gesehen.split("\n")[0]);
        assert.doesNotMatch(gesehen, /Albrecht|Bielefeld/, "the real model finds the names");
      }
      assert.match(ki, /\[IBAN_1\]/);
      assert.match(ki, /\[EMAIL_1\]/);
      await shot(page, "03-schwaerzen");
      await click("button[value=skip_learning]");
      await click("button[value=next]");
      await click("button[value=next]");
      assert.ok(f().url().endsWith("/FRITS/app/"), f().url());
      if (ENGINE === "webkit" || /iPhone|iPad/.test(GERAET?.userAgent || "")) {
        // Safari: once, on the start page, the card about the 7-day rule.
        await page.waitForSelector("#safari[open]", { timeout: 10000 });
        const karte = await page.locator("#safari").innerText();
        assert.match(karte, /7 Tage/);
        assert.match(karte, GERAET ? /Home-Bildschirm/ : /Zum Dock hinzufügen/);
        await shot(page, "03b-safari-hinweis");
        await page.click('#safari button:has-text("Verstanden")');
      } else {
        await page.waitForTimeout(1200);
        assert.ok(!(await page.locator("#safari[open]").count()), "the Safari card only shows in Safari");
      }
    });

    await step("Kunde und Rechnung mit PDF", async () => {
      await go("/customers/new");
      await f().fill("input[name=name]", "Martina Berger");
      await f().fill("textarea[name=address]", "Lindenallee 7\n21335 Lüneburg");
      await nav(() => f().click('button:has-text("Speichern")'));
      await go("/drafts");
      await nav(() => f().click('button:has-text("Neue Rechnung von Hand")'));
      await f().selectOption("select[name=customer]", { label: "Martina Berger" });
      await f().fill("input[name=description]", "Hecke geschnitten");
      await f().fill("input[name=quantity]", "3");
      await f().fill("input[name=price]", "60");
      await click("button[value=approve]");
      await go("/invoices");
      await shot(page, "04-rechnungen");
      const href = await f().locator('a[href$="/pdf"]').first().getAttribute("href");
      assert.ok(href.startsWith("/FRITS/app/"), href);
      const pdf = await f().evaluate(async (u) => {
        const r = await fetch(u);
        const b = new Uint8Array(await r.arrayBuffer());
        let s = ""; for (const x of b) s += String.fromCharCode(x);
        return { status: r.status, type: r.headers.get("content-type"), head: s.slice(0, 5), xml: s.includes("/EmbeddedFiles") && s.includes("/AFRelationship"), b64: btoa(s) };
      }, href);
      assert.equal(pdf.status, 200);
      assert.equal(pdf.head, "%PDF-");
      assert.ok(pdf.xml, "e-invoice XML is embedded in the PDF");
      if (SHOTS) fs.writeFileSync(path.join(SHOTS, "rechnung.pdf"), Buffer.from(pdf.b64, "base64"));
    });

    let backup;
    await step("Sicherung herunterladen", async () => {
      const dl = await sicherungAbholen(page, () => page.click("#sichern"));
      backup = path.join(tmp, "sicherung.zip");
      await dl.saveAs(backup);
      assert.ok(fs.statSync(backup).size > 1000);
      assert.match(await page.locator("#sicherung-stand").innerText(), /Sicherung (geladen|gesichert) ✓|Gesichert: heute/);
      assert.ok(!(await page.locator("#sichern.faellig").count()), "no reminder right after a backup");
    });
    await s.ctx.close();

    s = await openFrits(profile, undefined, "#/invoices");
    console.log(`FRITS started in ${(s.startMs / 1000).toFixed(1)} s (second visit)`);
    await step("Nach dem Neustart ist alles noch da", async () => {
      const text = await s.f().locator("main").innerText();
      assert.match(text, /Martina Berger/);
      assert.match(text, /180,00/);
    });
    await s.ctx.close();

    await step("Ohne Internet starten", async () => {
      const ctx = await browserType.launchPersistentContext(profile, optionen({ width: 1280, height: 800 }));
      const page = ctx.pages()[0] || (await ctx.newPage());
      await page.goto(BASE + "#/invoices"); // online once, so the service worker is in charge
      await page.waitForSelector("#app:not([hidden])", { timeout: 180000 });
      // No internet = the web page can't be reached. (Switching the browser offline doesn't
      // work for WebKit in Playwright, and a site that is down is the more honest test anyway.)
      server.kill();
      await new Promise((r) => server.once("exit", r));
      try {
        await page.reload();
        await page.waitForSelector("#app:not([hidden])", { timeout: 180000 });
        let frame;
        for (let i = 0; i < 100 && !frame; i++) {
          frame = page.frames().find((f) => f.url().includes("/FRITS/app"));
          if (!frame) await page.waitForTimeout(100);
        }
        await frame.waitForLoadState();
        assert.match(await frame.locator("main").innerText(), /Martina Berger/);
      } finally {
        await ctx.close();
        server = await startServer();
      }
    });

    // Restore into a brand-new browser profile: like moving to another computer.
    s = await openFrits(path.join(tmp, "neu"), undefined, "#/invoices");
    await step("Sicherung in einem leeren Browser einspielen", async () => {
      assert.doesNotMatch(await s.f().locator("main").innerText(), /Martina Berger/);
      // the safety copy of the current state comes first
      await sicherungAbholen(s.page, () => s.page.setInputFiles("#einspielen", backup));
      await s.page.waitForSelector("#fehler[open]");
      await s.page.click("#fehler button");
      await s.go("/invoices");
      assert.match(await s.f().locator("main").innerText(), /Martina Berger/);
    });
    await s.ctx.close();

    await step("Testversion-Hinweis, Datenschutz und Lizenzen sind da", async () => {
      let v = await openFrits(profile);
      const link = v.page.locator("#testversion-link");
      assert.ok(await link.isVisible(), "the footer shows the Testversion hint");
      await link.click();
      const info = await v.page.locator("#info[open]").innerText();
      assert.match(info, /privates Projekt von Marie Kilg/);
      assert.match(info, /kein Projekt des BR, der ARD/);
      assert.match(info, /keine Steuer-, Rechts- oder\s+Finanzberatung/);
      await v.page.click("#info button");
      const ds = await v.page.request.get(BASE + "datenschutz.html");
      assert.equal(ds.status(), 200);
      const dsText = await ds.text();
      for (const w of ["GitHub Pages", "Hugging Face", "keine Cookies", "kein Projekt des BR"]) assert.ok(dsText.includes(w), w);
      for (const datei of ["manifest.webmanifest", "icon-180.png", "icon-512.png"]) {
        assert.equal((await v.page.request.get(BASE + datei)).status(), 200, datei);
      }
      // The backup reminder: a week after the last backup, with changes since.
      await v.page.evaluate(() => {
        localStorage.setItem("frits-letzte-sicherung", "2020-01-01");
        localStorage.setItem("frits-aenderungen", "4");
      });
      await v.ctx.close();
      const w = await openFrits(profile);
      assert.match(await w.page.locator("#sicherung-stand").textContent(), /Sicherung fällig: seit \d+ Tagen/);
      assert.ok(await w.page.locator("#sichern.faellig").count(), "the backup button stands out");
      await w.page.click("#testversion-link"); // the same card as "Was ist anders?" (hidden on phones)
      await w.page.waitForFunction(() => /Sicherung/.test(document.getElementById("info-speicher").textContent));
      assert.match(await w.page.locator("#info-speicher").innerText(), /Letzte Sicherung: 01\.01\.2020/);
      await w.page.click("#info button");
      await w.page.evaluate(() => localStorage.setItem("frits-aenderungen", "0"));
      await w.ctx.close();
      v = await openFrits(profile);
      const liz = await v.page.request.get(BASE + "LIZENZEN.txt");
      assert.equal(liz.status(), 200);
      const lizText = await liz.text();
      for (const w of ["Pyodide", "fpdf2", "tesseract.js", "@huggingface/transformers", "DejaVu"]) assert.ok(lizText.includes(w), w);
      await v.ctx.close();
    });

    for (const width of GERAET ? [GERAET.viewport.width] : [1680, 1280, 1024, 820, 390]) {
      await step(`Fenster ${width} px: keine Querlage, Leiste passt`, async () => {
        const v = await openFrits(profile, { width, height: width < 500 ? 844 : 900 });
        // The model line ("Schwärz-Modell lädt: 40 %") is there only while the model loads.
        if (ECHT) await v.page.waitForFunction(() => document.documentElement.dataset.modell === "bereit", null, { timeout: 180000 });
        await v.page.waitForFunction(() => !document.getElementById("modell-status").textContent, null, { timeout: 120000 });
        const m = await v.page.evaluate(() => ({
          scroll: document.documentElement.scrollWidth - innerWidth,
          bar: document.getElementById("leiste").getBoundingClientRect().height,
          teile: [...document.querySelectorAll("#leiste > *")].filter((e) => e.offsetParent)
            .map((e) => `${e.id || e.className}@${Math.round(e.getBoundingClientRect().top)}+${Math.round(e.getBoundingClientRect().width)}:${e.textContent.trim().slice(0, 40)}`).join(" | "),
          frame: document.getElementById("app").getBoundingClientRect().height,
          inner: innerHeight,
        }));
        const frameScroll = await v.f().evaluate(() => document.documentElement.scrollWidth - innerWidth);
        assert.ok(m.scroll <= 0, `page scrolls sideways by ${m.scroll}px`);
        assert.ok(frameScroll <= 0, `app scrolls sideways by ${frameScroll}px`);
        if (width <= 640) console.log("    Leiste:", Math.round(m.bar), "px:", m.teile);
        assert.ok(m.bar < (width <= 640 ? 46 : 60), `bar is ${m.bar}px high: ${m.teile}`);
        assert.ok(m.frame > m.inner * 0.75, "the app keeps most of the window");
        assert.ok(await v.page.locator("#testversion-link").isVisible(), "Testversion hint visible");
        const handy = width <= 640;
        if (handy) {
          // Phone: one thin line; restoring sits in the card behind "Testversion".
          for (const weg of [".leiste label.knopf", "#info-knopf"]) assert.ok(!(await v.page.locator(weg).isVisible()), `${weg} hidden on a phone`);
          await v.page.click("#testversion-link");
          assert.ok(await v.page.locator("#info-einspielen").isVisible(), "restore reachable on a phone");
          await v.page.click("#info button");
        }
        for (const knopf of handy ? ["#sichern"] : ["#sichern", ".leiste label.knopf", "#info-knopf"]) {
          assert.ok((await v.page.locator(knopf).innerText()).trim().length > 4, `${knopf} has a readable label at ${width}px`);
        }
        await shot(v.page, `05-fenster-${width}`);
        await v.ctx.close();
      });
    }
  } catch (err) {
    failed = true;
    console.error("FEHLER:", err);
    if (SHOTS && letzteSeite) await letzteSeite.screenshot({ path: path.join(SHOTS, "fehler.png") }).catch(() => {});
  } finally {
    server.kill();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
  console.log(failed ? "\nE2E FAILED" : `\nE2E passed: ${steps.length} steps`);
  process.exit(failed ? 1 : 0);
})();
