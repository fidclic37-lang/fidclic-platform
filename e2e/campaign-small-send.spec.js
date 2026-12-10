// PR B (user, 2026-12-09): a send with no groupe témoin still gets its result —
// expected vs actual, from the clients' habits snapshotted at the send. The
// campaign detail says why nobody was held back and when the result comes.
// Runs against the local server only (scripts/dev_local.py — demo data in
// memory; the clients and the campaign are made here).
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only

test.use({ viewport: { width: 1536, height: 960 } });

test('a small send: « Résultat de la campagne », from habits, no témoin', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  const SH = { ...H, ...(store ? { 'X-FidClic-Store': store } : {}) };
  const pub = await (await request.get('/api/join/cafe-lumiere/page')).json();
  const slug = (pub.stores || []).find((x) => x.id === store)?.slug;
  const tag = Date.now() % 100000;
  const ids = [];
  for (const k of [1, 2]) {
    const name = `Petit ${tag} ${k}`;
    await request.post('/api/join/cafe-lumiere', { data: {
      name, phone: `06${String(Date.now() + k).slice(-8)}`, postal_code: '37000', birthday: '03/04/1990',
      consent: true, ...(slug ? { store: slug } : {}) } });
    const rows = (await (await request.get(`/api/owner/clients/list?per_page=20&search=${encodeURIComponent(name)}`,
      { headers: SH })).json()).rows || [];
    ids.push(rows.find((c) => c.name === name)?.id);
  }
  expect(ids.every(Boolean), JSON.stringify(ids)).toBeTruthy();
  const title = `Petit envoi ${tag}`;
  const sent = await request.post('/api/owner/campaigns/compose', { headers: SH,
    data: { title, message: 'Bonjour {prénom} !', customer_ids: ids } });
  expect(sent.ok(), await sent.text()).toBeTruthy();
  expect((await sent.json()).temoin).toBe(0);

  const d = await (await request.get(`/api/owner/campaigns/${(await sent.json()).id}/detail`, { headers: SH })).json();
  const t = d.stats.temoin;
  expect(t && t.method).toBe('attendus');
  expect(t.why).toBe('small');
  expect(t.counts).toEqual({ sent: 2, temoin: 0 });
  expect(t.pending).toBe(2);
  expect(JSON.stringify(t)).not.toContain(ids[0]);                  // counts, never who

  await page.goto('/login');
  await page.evaluate(([tok, s]) => {
    localStorage.setItem('fidelitour_access_token', tok);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  await page.goto('/dashboard/campaigns');
  await page.getByText(title).first().click();
  const box = page.getByRole('dialog', { name: `Campagne ${title}` });
  await expect(box).toBeVisible({ timeout: 15_000 });
  const res = box.getByTestId('temoin-result');
  await expect(res).toContainText('Résultat de la campagne');
  await expect(res.getByTestId('temoin-counts')).toContainText('2 clients ont reçu le message · pas de groupe témoin (envoi à moins de 200 clients)');
  await expect(res).toContainText('les clients revenus à ceux que leurs habitudes annonçaient');
  await expect(res).not.toContainText('pas encore assez');
  await page.screenshot({ path: 'test-results/campaign-small-send.png' });

  await page.goto('/dashboard/analytics');
  const panel = page.getByTestId('uplift-panel');
  await expect(panel).toBeVisible({ timeout: 20_000 });
  await expect(panel).not.toContainText('Pas mesuré');
  expect(errors).toEqual([]);
});

// PR C (user, 2026-12-10): on a small send two or three clients change
// everything, so its number is pulled toward the average of the shop's other
// sends — said under it, the real one in « Comment c'est calculé ? ». The
// result of a real small send of the demo is replaced by a finished one.
test('a small send: its odd number pulled toward the average, the real one kept', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  const SH = { ...H, ...(store ? { 'X-FidClic-Store': store } : {}) };
  const rows = (await (await request.get('/api/owner/clients/list?per_page=3', { headers: SH })).json()).rows || [];
  const title = `Petit rapproché ${Date.now() % 100000}`;
  const sent = await request.post('/api/owner/campaigns/compose', { headers: SH,
    data: { title, message: 'Bonjour !', customer_ids: rows.slice(0, 2).map((r) => r.id) } });
  expect(sent.ok(), await sent.text()).toBeTruthy();

  const done = { method: 'attendus', why: 'small', share: 15, no_duration_days: 21, pending: 0, enough: false,
    counts: { sent: 10, temoin: 0 }, sent: { n: 10, came: 5, rate: 50, revenue: 100, per_client: 10 },
    temoin: { n: 0, came: 0, rate: null, revenue: 0, per_client: null }, expected_clients: 1 };
  const pulled = { ...done, extra_clients: 1, extra_revenue: 23.3, points: 11.7, headline: 'clients',
    raw: { extra_clients: 4, extra_revenue: 80, points: 40 }, steady: { source: 'shop', points: 6 } };
  const sector = { ...pulled, steady: { source: 'sector', points: null } };
  const usual = { ...done, basis: 'boutique', expected_clients: 3.2, extra_clients: 2, extra_revenue: 36, points: 18, headline: 'clients' };
  const alone = { ...done, extra_clients: 4, extra_revenue: 80, points: 40, headline: 'clients' };
  const same = { ...pulled, extra_clients: 4, extra_revenue: 78 };
  let shown = pulled;
  await page.route('**/api/owner/campaigns/*/detail*', async (route) => {
    const r = await route.fetch();
    const body = await r.json();
    if (body.stats) body.stats.temoin = shown;
    await route.fulfill({ response: r, json: body });
  });
  await page.goto('/login');
  await page.evaluate(([tok, s]) => {
    localStorage.setItem('fidelitour_access_token', tok);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  const open = async (t) => {
    shown = t;
    await page.goto('/dashboard/campaigns');
    await page.getByText(title).first().click();
    const res = page.getByRole('dialog', { name: `Campagne ${title}` }).getByTestId('temoin-result');
    await expect(res.getByTestId('uplift')).toBeVisible({ timeout: 15_000 });
    await res.getByRole('button', { name: /Comment c'est calculé/ }).click();
    return res;
  };

  let res = await open(pulled);
  await expect(res.getByTestId('uplift')).toHaveText('≈ +1 client revenu grâce à FidClic');
  await expect(res.getByTestId('temoin-steady')).toHaveText('Chiffre rapproché de la moyenne de vos autres envois.');
  await expect(res.getByTestId('temoin-how')).toContainText('5 clients revenus sur 10, leurs habitudes en annonçaient 1 : 4 clients de plus');
  await expect(res.getByTestId('temoin-steady-how')).toContainText('de vos autres envois (6 clients de plus sur 100)');
  await expect(res.getByTestId('temoin-steady-how')).toContainText('≈ 1 client');
  await page.screenshot({ path: 'test-results/campaign-steady.png' });

  res = await open(sector);
  await expect(res.getByTestId('temoin-steady')).toHaveText('Chiffre rapproché de la moyenne des commerces de votre secteur.');
  await expect(res.getByTestId('temoin-steady-how')).not.toContainText('sur 100');

  // PR D: what they would have done anyway, from the shop's own past
  res = await open(usual);
  await expect(res.getByTestId('uplift')).toHaveText('≈ +2 clients revenus grâce à FidClic');
  await expect(res.getByTestId('temoin-usual')).toContainText('5 clients revenus sur 10. Sans message, sur la même durée, des clients comme eux auraient été environ 3 à venir');
  await expect(res.getByTestId('temoin-usual')).toContainText('2 clients de plus, soit 36');
  await expect(res.getByTestId('temoin-how')).not.toContainText('leurs habitudes en annonçaient');
  await page.screenshot({ path: 'test-results/campaign-usual.png' });

  res = await open(alone);                                          // no average: nothing said
  await expect(res.getByTestId('uplift')).toHaveText('≈ +4 clients revenus grâce à FidClic');
  await expect(res.getByTestId('temoin-steady')).toHaveCount(0);
  await expect(res.getByTestId('temoin-usual')).toHaveCount(0);     // an older send: from habits
  await expect(res.getByTestId('temoin-how')).toContainText('leurs habitudes en annonçaient 1');

  res = await open(same);                                           // pulled, but the number shown is the same
  await expect(res.getByTestId('temoin-steady')).toHaveCount(0);
  await expect(res.getByTestId('temoin-steady-how')).toHaveCount(0);
  expect(errors).toEqual([]);
});
