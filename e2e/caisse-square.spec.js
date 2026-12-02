// Caisse connector, Square (api/features/pos_connectors.py): the owner's
// whole journey in the browser, against the real local server and a local
// stand-in for Square's sandbox (SQUARE_API_BASE, sandbox only):
//   Paramètres › API & Intégrations › Caisse › « Connecter Square » → Square's
//   page (stand-in) → back « connectée » → each Square location mapped to a
//   store → a scanned card on a Square sale arrives (signed webhook) → the
//   page counts it → a forged connect link is refused → Déconnecter.
// Run with: SQUARE_ENV=sandbox SQUARE_APPLICATION_ID=sandbox-e2e SQUARE_APPLICATION_SECRET=e2e-secret
//   SQUARE_WEBHOOK_SIGNATURE_KEY=e2e-key SQUARE_API_BASE=http://127.0.0.1:$E2E_SQUARE_PORT E2E_SQUARE_PORT=…
import { test, expect, request as pw } from '@playwright/test';
import http from 'node:http';
import crypto from 'node:crypto';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };        // local seed only
const SQ_PORT = Number(process.env.E2E_SQUARE_PORT || 0);
const SIG_KEY = process.env.SQUARE_WEBHOOK_SIGNATURE_KEY || '';

let fake;
const refs = {};             // Square customer id → reference id (the card's code)
const groups = {};           // group id → Set(customer ids) — « Récompense à la caisse »
const catalog = {};          // catalog object id → object (discount, product set, pricing rule)
const orders = {};           // order id → order (its discounts tell FidClic a reward was applied)

test.skip(!SQ_PORT || !SIG_KEY, 'needs the Square stand-in env (see the header)');

test.beforeAll(async () => {
  fake = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      const j = body ? JSON.parse(body) : {};
      const send = (code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };
      const path = req.url.split('?')[0];
      if (path === '/oauth2/token') return send(200, { access_token: 'EAAA-e2e', refresh_token: 'EQAA-e2e', merchant_id: 'E2E-MERCH',
        expires_at: new Date(Date.now() + 30 * 86400e3).toISOString() });
      if (path === '/oauth2/revoke') return send(200, { success: true });
      if (path === '/v2/merchants/me') return send(200, { merchant: { id: 'E2E-MERCH', business_name: 'Démo Square' } });
      if (path === '/v2/locations') return send(200, { locations: [{ id: 'LOC-A', name: 'Comptoir', currency: 'EUR', status: 'ACTIVE' },
        { id: 'LOC-B', name: 'Terrasse', currency: 'EUR', status: 'ACTIVE' }] });
      if (path === '/v2/customers/bulk-create') {
        const out = {};
        for (const [k, v] of Object.entries(j.customers || {})) { refs[`SQ-${k}`] = v.reference_id; out[k] = { customer: { id: `SQ-${k}` } }; }
        return send(200, { responses: out });
      }
      if (path === '/v2/customers/groups' && req.method === 'POST') {
        groups['E2E-GRP'] = groups['E2E-GRP'] || new Set();
        return send(200, { group: { id: 'E2E-GRP', name: (j.group || {}).name } });
      }
      const gm = path.match(/^\/v2\/customers\/([^/]+)\/groups\/([^/]+)$/);
      if (gm && req.method === 'PUT') { (groups[gm[2]] = groups[gm[2]] || new Set()).add(gm[1]); return send(200, {}); }
      if (gm && req.method === 'DELETE') { if (groups[gm[2]]) groups[gm[2]].delete(gm[1]); return send(200, {}); }
      if (path === '/v2/catalog/batch-upsert') {
        const mappings = []; const out = [];
        for (const b of j.batches || []) for (const o of b.objects || []) {
          let id = o.id;
          if (String(id).startsWith('#')) { id = { DISCOUNT: 'DISC-E2E', PRODUCT_SET: 'PSET-E2E', PRICING_RULE: 'RULE-E2E' }[o.type] || `OBJ-${Date.now()}`; mappings.push({ client_object_id: o.id, object_id: id }); }
          catalog[id] = { ...o, id, version: ((catalog[id] || {}).version || 0) + 1 };
          out.push(catalog[id]);
        }
        return send(200, { objects: out, id_mappings: mappings });
      }
      if (path === '/v2/catalog/batch-retrieve') return send(200, { objects: (j.object_ids || []).map((i) => catalog[i]).filter(Boolean) });
      if (path === '/v2/catalog/batch-delete') { for (const i of j.object_ids || []) delete catalog[i]; return send(200, { deleted_object_ids: j.object_ids || [] }); }
      const om = path.match(/^\/v2\/orders\/([^/]+)$/);
      if (om) return orders[om[1]] ? send(200, { order: orders[om[1]] }) : send(404, { errors: [{ code: 'NOT_FOUND' }] });
      if (path.startsWith('/v2/customers/')) {
        const id = path.split('/').pop();
        return refs[id] ? send(200, { customer: { id, reference_id: refs[id] } }) : send(404, { errors: [{ code: 'NOT_FOUND' }] });
      }
      if (path === '/v2/payments') return send(200, { payments: [] });
      if (path === '/v2/refunds') return send(200, { refunds: [] });
      return send(404, {});
    });
  });
  await new Promise((ok) => fake.listen(SQ_PORT, '127.0.0.1', ok));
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

test('Square: connect, map the stores, a scanned sale arrives, disconnect', async ({ page, request, baseURL }) => {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  // the caisse rides on « API & Intégrations »: the local seed's plan may not have it (local seed only)
  const locked = await request.get('/api/owner/pos', { headers: H });
  if (locked.status() === 403) {
    const admin = await pw.newContext({ baseURL });
    const adm = await (await admin.post('/api/auth/login', { data: ADMIN })).json();
    const A = { Authorization: `Bearer ${adm.access_token}` };
    const { plans } = await (await admin.get('/api/admin/plan-limits', { headers: A })).json();
    const detail = (await locked.json()).detail;
    const was = (plans || []).find((p) => p.label === detail.plan);
    const moved = await admin.post(`/api/admin/commerces/${login.tenant_id}/plan`, { headers: A, data: { plan: detail.upgrade.key } });
    expect(moved.status()).toBe(200);
    await admin.dispose();
    process.env.E2E_POS_RESTORE = JSON.stringify({ tid: login.tenant_id, plan: was ? was.key : null });
  }

  await page.setViewportSize({ width: 1536, height: 960 });
  await page.goto('/login');
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const stores = ((br && br.branches) || br || []).filter((b) => b.status !== 'closed');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
  }, [login.access_token, stores[0] && stores[0].id]);

  // 1. the Caisse tab offers Square
  await page.goto('/dashboard/parametres/api?tab=caisse');
  const root = page.getByTestId('caisse-connectors');
  await expect(root).toBeVisible();
  const btn = root.getByRole('button', { name: /Connecter Square/ });
  await expect(btn).toBeEnabled();

  // 2. « Connecter Square » → Square's page (the stand-in) — we answer as Square would: back with a code
  let authorize = '';
  await page.route(`http://127.0.0.1:${SQ_PORT}/oauth2/authorize**`, async (route) => {
    authorize = route.request().url();
    const state = new URL(authorize).searchParams.get('state');
    await route.fulfill({ status: 302, headers: { location: `${baseURL}/api/pos/square/callback?code=e2e-code&state=${encodeURIComponent(state)}` } });
  });
  await btn.click();
  // the page was already on Paramètres: wait for the round trip through « Square », not for the URL
  await expect(page.getByRole('status')).toContainText('Caisse connectée');
  expect(new URL(authorize).searchParams.get('client_id')).toBe(process.env.SQUARE_APPLICATION_ID);
  await expect(page, 'the ?caisse= note leaves the URL once read').not.toHaveURL(/caisse=/);
  const card = page.getByTestId('caisse-square');
  await expect(card).toContainText('Connectée');
  await expect(card).toContainText('Démo Square');
  await expect(card, 'never a token on the page').not.toContainText('EAAA');

  // 3. each Square location → a FidClic store
  const target = stores[1] || stores[0];
  if (target) {
    await card.getByLabel('Établissement pour Terrasse').selectOption(target.id);
    await expect(page.getByRole('status')).toContainText('Établissement enregistré');
  }

  // 4. the cards go to Square (the tick's job; « Vérifier maintenant » does it at once)
  await card.getByRole('button', { name: /Vérifier maintenant/ }).click();
  await expect(page.getByRole('status')).toContainText('Vérification faite');
  const sqCustomer = Object.keys(refs)[0];
  expect(sqCustomer, 'at least one card pushed to Square').toBeTruthy();
  expect(refs[sqCustomer], 'the reference id is the card code').toMatch(/FT-/i);

  // 5. Square rings: a finished sale with that customer, at the Terrasse
  const payId = `E2E-PAY-${Date.now()}`;
  const event = JSON.stringify({ merchant_id: 'E2E-MERCH', type: 'payment.updated', event_id: `ev-${payId}`, created_at: new Date().toISOString(),
    data: { type: 'payment', id: payId, object: { payment: { id: payId, status: 'COMPLETED', amount_money: { amount: 1490, currency: 'EUR' },
      location_id: 'LOC-B', customer_id: sqCustomer, created_at: new Date().toISOString() } } } });
  const url = process.env.SQUARE_WEBHOOK_URL || `${baseURL}/api/pos/square/webhook`;
  const sig = crypto.createHmac('sha256', SIG_KEY).update(url + event).digest('base64');
  const forged = await request.post('/api/pos/square/webhook', { data: event, headers: { 'content-type': 'application/json', 'x-square-hmacsha256-signature': 'AAAA' } });
  expect(forged.status(), 'a forged signature is refused').toBe(401);
  const rang = await request.post('/api/pos/square/webhook', { data: event, headers: { 'content-type': 'application/json', 'x-square-hmacsha256-signature': sig } });
  expect(rang.status(), await rang.text()).toBe(200);
  await request.post('/api/pos/square/webhook', { data: event, headers: { 'content-type': 'application/json', 'x-square-hmacsha256-signature': sig } });

  await page.reload();
  await page.getByRole('button', { name: 'Caisse' }).click();
  const tiles = page.getByTestId('caisse-square');
  await expect(tiles.getByText('Tickets aujourd’hui').locator('..')).toContainText('1');
  await expect(tiles.getByText('Avec une carte FidClic').locator('..')).toContainText('1');

  // 6. « Récompense à la caisse » : on at 5 €, Square applies it on a sale, the page counts it
  const reward = page.getByTestId('reward-square');
  await expect(reward).toBeVisible();
  await reward.getByLabel('Valeur de la récompense en euros').fill('5');
  await reward.getByRole('button', { name: /Activer/ }).click();
  await expect(page.getByRole('status')).toContainText('Récompense à la caisse activée');
  await expect(reward).toContainText('Activée');
  expect(catalog['RULE-E2E'], 'Square got the automatic pricing rule').toBeTruthy();
  expect((catalog['DISC-E2E'] || {}).discount_data?.amount_money?.amount, '…and the 5 € discount').toBe(500);

  orders['E2E-ORD-1'] = { id: 'E2E-ORD-1', state: 'COMPLETED',
    discounts: [{ uid: 'd1', catalog_object_id: 'DISC-E2E', applied_money: { amount: 500, currency: 'EUR' } }] };
  const payR = `E2E-PAY-R-${Date.now()}`;
  const eventR = JSON.stringify({ merchant_id: 'E2E-MERCH', type: 'payment.updated', event_id: `ev-${payR}`, created_at: new Date().toISOString(),
    data: { type: 'payment', id: payR, object: { payment: { id: payR, status: 'COMPLETED', amount_money: { amount: 900, currency: 'EUR' },
      location_id: 'LOC-B', customer_id: sqCustomer, order_id: 'E2E-ORD-1', created_at: new Date().toISOString() } } } });
  const sigR = crypto.createHmac('sha256', SIG_KEY).update(url + eventR).digest('base64');
  const rangR = await request.post('/api/pos/square/webhook', { data: eventR, headers: { 'content-type': 'application/json', 'x-square-hmacsha256-signature': sigR } });
  expect(rangR.status(), await rangR.text()).toBe(200);
  await page.reload();
  await page.getByRole('button', { name: 'Caisse' }).click();
  // handed over or (no reward on this client) refused — either way it is counted, never silent
  await expect(page.getByTestId('reward-square')).toContainText(/1 (utilisée|refus)/);
  await page.getByTestId('reward-square').getByRole('button', { name: /Désactiver/ }).click();
  await expect(page.getByRole('status')).toContainText('désactivée');
  expect(catalog['RULE-E2E'], 'off: the pricing rule left Square').toBeFalsy();

  // 7. a forged connect link is refused, with a plain sentence
  await page.goto('/api/pos/square/callback?code=x&state=forged');
  await expect(page).toHaveURL(/\/dashboard\/parametres\/api/);
  await expect(page.getByRole('status')).toContainText('expiré');

  // 8. Déconnecter
  page.once('dialog', (d) => d.accept());
  await page.getByTestId('caisse-square').getByRole('button', { name: /Déconnecter/ }).click();
  await expect(page.getByRole('status')).toContainText('déconnectée');
  await expect(page.getByTestId('caisse-square')).toHaveCount(0);
  await expect(page.getByTestId('caisse-connectors').getByRole('button', { name: /Connecter Square/ })).toBeVisible();
});
