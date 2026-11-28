// FRITS im Browser: when to remind about the backup. Kept apart so tests can check it.

// Due a week after the last backup if something changed since. Never backed up: due from the day
// after the first change (or after a busy first session), so setting up alone doesn't nag.
export function faelligkeit({ letzte, aenderungen: n, erste, heuteIso }) {
  if (!n) return null;
  const tage = (d) => Math.max(0, Math.round((Date.parse(heuteIso) - Date.parse(d)) / 86400000));
  if (!letzte) return n >= 15 || (erste && tage(erste) >= 1) ? "noch nie gesichert" : null;
  const t = tage(letzte);
  return t >= 7 ? `seit ${t} Tagen nicht gesichert` : null;
}
