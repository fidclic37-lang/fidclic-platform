// SumUp Solo « Payer sur le terminal » (api/features/pos_pay.py): the whole
// journey in the browser, against the real local server and a local stand-in
// for SumUp (SUMUP_API_BASE, never in production):
//   Paramètres › Caisse › SumUp API key → connected → a Solo paired to the store
//   → the till scans a card, picks a service, Suivant → the récap offers
//   « Encaisser 45,00 € sur Comptoir » with nothing preselected → the stand-in
//   Solo is paid → the page says paid and shows the visit; the server counted it
//   → a declined card (11,00 €, SumUp's own test amount) writes nothing.
// Run with: SUMUP_API_BASE=http://127.0.0.1:$E2E_SUMUP_PORT E2E_SUMUP_PORT=…
//   SUMUP_AFFILIATE_APP_ID=com.fidclic.e2e SUMUP_AFFILIATE_KEY=sup_afk_e2e
import { test, expect, request as pw } from '@playwright/test';
import http from 'node:http';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };        // local seed only
const SU_PORT = Number(process.env.E2E_SUMUP_PORT || 0);
const KEY = 'sup_sk_e2eLOCALONLY';
const MC = 'E2EMC01';

let fake;
const sent = [];                 // what reached the stand-in Solo
const txs = {};                  // client_transaction_id → transaction

test.skip(!SU_PORT || !process.env.SUMUP_AFFILIATE_KEY, 'needs the SumUp stand-in env (see the header)');

test.beforeAll(async () => {
  let n = 0;
  const readers = {};
  fake = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      const j = body ? JSON.parse(body) : {};
      const send = (code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };
      const u = new URL(req.url, 'http://x');
      const path = u.pathname;
      if ((req.headers.authorization || '') !== `Bearer ${KEY}`) return send(401, { error_code: 'NOT_AUTHORIZED' });
      if (path === '/v0.1/me') return send(200, { merchant_profile: { merchant_code: MC, doing_business_as: { business_name: 'Démo SumUp' } } });
      if (path === `/v0.1/merchants/${MC}/readers` && req.method === 'POST') {
        if (j.pairing_code !== 'E2ECODE1') return send(404, { errors: { type: 'NOT_FOUND' } });
        const id = `rdr_E2E${++n}`;
        readers[id] = { id, name: j.name, status: 'paired', device: { identifier: 'VS1', model: 'virtual-solo' } };
        return send(201, readers[id]);
      }
      const m = path.match(new RegExp(`^/v0.1/merchants/${MC}/readers/(rdr_\\w+)/(checkout|terminate)(?:/(\\w+))?$`));
      if (m && m[2] === 'checkout' && req.method === 'POST') {
        const ct = `CT-E2E-${++n}`;
        const value = j.total_amount.value;
        sent.push({ reader: m[1], value, foreign: j.affiliate && j.affiliate.foreign_transaction_id });
        // the customer taps at once; 11,00 € is declined (SumUp sandbox's own rule)
        txs[ct] = { id: `TX-E2E-${n}`, amount: value / 100, currency: 'EUR', merchant_code: MC, client_transaction_id: ct,
          status: value === 1100 ? 'FAILED' : 'SUCCESSFUL', timestamp: new Date().toISOString() };
        return send(201, { data: { checkout_id: `chk_${n}`, client_transaction_id: ct } });
      }
      if (m && m[2] === 'terminate') return send(202, {});
      if (m && m[2] === 'checkout') return send(200, { data: { status: 'failed', payment_failure_reason: 'Carte refusée' } });
      if (path === `/v2.1/merchants/${MC}/transactions`) {
        const t = txs[u.searchParams.get('client_transaction_id')];
        return t ? send(200, t) : send(404, { error_code: 'NOT_FOUND' });
      }
      if (path === `/v2.1/merchants/${MC}/transactions/history`) return send(200, { items: [], links: [] });
      return send(404, {});
    });
  });
  await new Promise((ok) => fake.listen(SU_PORT, '127.0.0.1', ok));
});

test.afterAll(async () => {
  if (fake) await new Promise((ok) => fake.close(ok));
  const back = JSON.parse(process.env.E2E_POS_RESTORE || 'null');
  if (!back || !back.plan) return;
  const admin = await pw.newContext({ baseURL: test.info().project.use.baseURL });
  const adm = await (await admin.post('/api/auth/login', { data: ADMIN })).json();
  await admin.post(`/api/admin/commerces/${back.tid}/plan`, { headers: { Authorization: `Bearer ${adm.access_token}` }, data: { plan: back.plan } });
  await admin.dispose();
});

test('SumUp Solo: key, pair, pay from the till, a declined card writes nothing', async ({ page, request, baseURL }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const locked = await request.get('/api/owner/pos', { headers: H });
  if (locked.status() === 403) {               // the caisse rides on « API & Intégrations » (local seed only)
    const admin = await pw.newContext({ baseURL });
    const adm = await (await admin.post('/api/auth/login', { data: ADMIN })).json();
    const A = { Authorization: `Bearer ${adm.access_token}` };
    const { plans } = await (await admin.get('/api/admin/plan-limits', { headers: A })).json();
    const detail = (await locked.json()).detail;
    const was = (plans || []).find((p) => p.label === detail.plan);
    expect((await admin.post(`/api/admin/commerces/${login.tenant_id}/plan`, { headers: A, data: { plan: detail.upgrade.key } })).status()).toBe(200);
    await admin.dispose();
    process.env.E2E_POS_RESTORE = JSON.stringify({ tid: login.tenant_id, plan: was ? was.key : null });
  }
  expect((await request.put('/api/owner/catalog', { headers: H, data: { items: [
    { name: 'Coupe femme', price: 45, category: 'Coupe' }, { name: 'Brushing', price: 25, category: 'Brushing' }] } })).status()).toBe(200);
  const clients = await (await request.get('/api/owner/clients/list?per_page=5', { headers: H })).json();
  const card = ((clients.rows || [])[0] || {}).barcode_id;
  expect(card, 'the seed has a client with a card').toBeTruthy();
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const stores = ((br && br.branches) || br || []).filter((b) => b.status !== 'closed');

  await page.setViewportSize({ width: 1536, height: 960 });
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, stores[0] && stores[0].id]);

  // 1. Paramètres › Caisse: SumUp with an API key
  await page.goto('/dashboard/parametres/api?tab=caisse');
  const root = page.getByTestId('caisse-connectors');
  await root.getByTestId('key-sumup').getByLabel(/Clé API SumUp/).fill('wrong-key-123');
  await root.getByRole('button', { name: /Connecter SumUp avec la clé/ }).click();
  await expect(page.getByRole('status')).toContainText('ne reconnaît pas');
  await root.getByTestId('key-sumup').getByLabel(/Clé API SumUp/).fill(KEY);
  await root.getByRole('button', { name: /Connecter SumUp avec la clé/ }).click();
  await expect(page.getByRole('status')).toContainText('SumUp connecté');
  const su = page.getByTestId('caisse-sumup');
  await expect(su).toContainText('Démo SumUp');
  await expect(su, 'never the key on the page').not.toContainText(KEY);

  // 2. pair the Solo to the first store
  const terms = su.getByTestId('solo-terminals');
  await terms.getByLabel('Code affiché sur le Solo').fill('E2ECODE1');
  await terms.getByLabel('Nom').fill('Comptoir');
  if (stores.length > 1) await terms.getByLabel('Établissement').selectOption(stores[0].id);
  await terms.getByRole('button', { name: 'Relier ce terminal' }).click();
  await expect(page.getByRole('status')).toContainText('Terminal relié');
  await expect(terms).toContainText('Comptoir');

  const mine = async () => {
    const b = await (await request.get('/api/owner/clients/list?per_page=200', { headers: H })).json();
    return (b.rows || []).find((c) => c.barcode_id === card) || {};
  };

  // 3. the till: a card, a service, the récap — the Solo is offered, nothing preselected
  const before = await mine();
  await page.goto('/dashboard/scan');
  await page.getByRole('button', { name: 'Saisir le code' }).click();
  await page.getByLabel('Code de la carte').fill(card);
  await expect(page.getByText('Client scanné')).toBeVisible({ timeout: 10_000 });
  await page.getByRole('button', { name: /Choisir un (service|produit)/ }).click();
  const drawer = page.getByRole('dialog');
  await drawer.getByRole('button', { name: 'Plus Coupe femme' }).click();
  await drawer.getByRole('button', { name: /Ajouter 45,00/ }).click();
  await page.getByRole('button', { name: /Suivant/ }).click();
  const review = page.getByTestId('visit-review');
  await expect(review.locator('[aria-pressed="true"]'), 'no offer or reward chosen for the cashier').toHaveCount(0);
  const solo = review.getByTestId('solo-pay');
  await expect(solo.getByTestId('solo-quote')).toContainText('45,00');
  await solo.getByRole('button', { name: /Encaisser 45,00\s€ sur Comptoir/ }).click();
  // paid: the récap gives way to the visit's summary, which says how it was paid
  await expect(page.getByTestId('visit-summary')).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId('solo-paid')).toContainText('Payé 45,00');
  expect(sent.at(-1).value, 'the Solo was asked 4500 cents').toBe(4500);
  const after = await mine();
  expect(after.visits).toBe((before.visits || 0) + 1);
  expect(Math.round((after.spent - (before.spent || 0)) * 100) / 100).toBe(45);

  // 4. a declined card: nothing written
  await page.getByTestId('visit-summary').getByRole('button', { name: /Scanner une autre carte/ }).click();
  await page.getByLabel('Code de la carte').fill(card);
  await expect(page.getByTestId('visit-items')).toBeVisible({ timeout: 10_000 });
  await page.getByPlaceholder('0,00').fill('11');
  await page.getByRole('button', { name: /Suivant/ }).click();
  const solo2 = page.getByTestId('visit-review').getByTestId('solo-pay');
  await solo2.getByRole('button', { name: /Encaisser 11,00/ }).click();
  await expect(solo2.getByTestId('solo-status')).toContainText('refusé', { timeout: 15_000 });
  await expect(page.getByTestId('visit-summary')).toHaveCount(0);
  expect((await mine()).visits, 'a declined card adds no visit').toBe(after.visits);

  // 5. tidy: the till goes back to normal, SumUp disconnected
  const page2 = (await (await request.get('/api/owner/pos', { headers: H })).json());
  const c = page2.connections.find((x) => x.provider === 'sumup');
  expect((await request.delete(`/api/owner/pos/connections/${c.id}`, { headers: H })).status()).toBe(200);
  expect(errors, `page errors: ${errors.join(' | ')}`).toEqual([]);
});
