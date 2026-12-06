// One rule for every account screen (incident 2026-11-03): no answer, or a
// 5xx (database down → 503, Vercel timeout → 504 HTML), is an OUTAGE — the
// person is told « Service momentanément indisponible », never « mot de
// passe incorrect », « Code incorrect » or axios's English « Request failed
// with status code 504 ». A real refusal (4xx) keeps the server's sentence.
export const SERVICE_UNAVAILABLE = 'Service momentanément indisponible, réessayez dans quelques minutes.';

export function isOutage(err) {
  const status = err?.response?.status;
  return !err?.response || status >= 500;
}

// The server's own sentence, only when it is one (a 422 detail is a list).
export function serverSentence(err) {
  const d = err?.response?.data?.detail;
  return typeof d === 'string' && d.trim() ? d : '';
}

// `fallback`: what a refusal without a sentence says on this screen.
export function authErrorMessage(err, fallback, t) {
  if (isOutage(err)) return (t && t('auth.service_unavailable')) || SERVICE_UNAVAILABLE;
  return serverSentence(err) || fallback;
}
