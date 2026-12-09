/**
 * Groupe témoin — how many of a send of `n` clients are kept out, the same
 * rule as the server (api/features/temoin.py hold_count, user 2026-12-09):
 * 15 %, only when that makes at least 30 clients (about 200 recipients) and
 * the campaign lasts at least a week. Otherwise nobody: everyone gets it.
 * `days` null = no date of its own (21 days).
 */
export const MIN_HOLD = 30;
export const MIN_WINDOW_DAYS = 7;

export function holdCount(n, share = 15, minHold = MIN_HOLD, days = null) {
  const count = Math.floor(Number(n) || 0);
  if (count <= 0 || (days != null && days < MIN_WINDOW_DAYS)) return 0;
  const k = Math.floor((count * share) / 100);
  return k >= minHold ? k : 0;
}

/** The real share a send keeps out, for « (15 %, tirés au hasard) ». */
export function heldPct(held, count) {
  return count > 0 ? Math.round((held * 100) / count) : 0;
}

/** What the result leads with: the € from 100 € up, else the clients
 * (user, 2026-12-09) — the € then sits in « Comment c'est calculé ? ». */
export function leadsWithEuros(t) {
  return (t?.extra_revenue ?? null) !== null && t.extra_revenue >= 100;
}
