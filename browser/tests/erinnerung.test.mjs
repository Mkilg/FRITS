import test from "node:test";
import assert from "node:assert/strict";
import { faelligkeit } from "../erinnerung.js";

const heuteIso = "2026-11-28";

test("nothing changed: no reminder, however old the backup", () => {
  assert.equal(faelligkeit({ letzte: "2026-01-01", aenderungen: 0, heuteIso }), null);
  assert.equal(faelligkeit({ letzte: null, aenderungen: 0, heuteIso }), null);
});

test("a week after the last backup with changes: due", () => {
  assert.equal(faelligkeit({ letzte: "2026-11-22", aenderungen: 5, heuteIso }), null);
  assert.equal(faelligkeit({ letzte: "2026-11-21", aenderungen: 1, heuteIso }), "seit 7 Tagen nicht gesichert");
});

test("never backed up: setting up alone doesn't nag, the next day does", () => {
  assert.equal(faelligkeit({ letzte: null, aenderungen: 10, erste: heuteIso, heuteIso }), null);
  assert.equal(faelligkeit({ letzte: null, aenderungen: 15, erste: heuteIso, heuteIso }), "noch nie gesichert");
  assert.equal(faelligkeit({ letzte: null, aenderungen: 1, erste: "2026-11-27", heuteIso }), "noch nie gesichert");
});
