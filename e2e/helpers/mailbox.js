/** The e-mails the local server kept (scripts/dev_local.py, E2E_OFFLINE). */
export async function mailsTo(request, to) {
  const r = await request.get(`/api/__e2e/mails?to=${encodeURIComponent(to)}`);
  return (await r.json()).mails || [];
}

/** The « Créer mon mot de passe » link of the newest e-mail to `to`. */
export async function passwordLink(request, to) {
  const mails = await mailsTo(request, to);
  const html = mails.length ? mails[mails.length - 1].html : '';
  const m = html.match(/href="([^"]*\/creer-mot-de-passe\?token=[^"]+)"/);
  return m ? m[1].replace(/&amp;/g, '&') : null;
}
