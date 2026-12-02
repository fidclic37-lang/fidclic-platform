// Caisse connector, Zelty (api/services/pos/zelty.py): the owner's whole
// journey in the browser, against the real local server and a local stand-in
// for Zelty (ZELTY_API_BASE, never in production):
//   Paramètres › API & Intégrations › Caisse › the Zelty key (no « Connecter »
//   link) → connected, order.ended subscribed with the connection's own secret
//   → the cards pushed (card code as remote_id) → a signed order.ended with a
//   card arrives → the page counts it → a forged one is refused → Déconnecter.
// Run with: ZELTY_API_BASE=http://127.0.0.1:$E2E_ZELTY_PORT/2.12 E2E_ZELTY_PORT=…
//   ZELTY_WEBHOOK_URL=https://e2e.fidclic.test/api/pos/zelty/webhook ZELTY_PACE_S=0.05
//   (the stand-in has no rate limit: Zelty's real pace, ~1 s a call, would make the connect take ~10 s)
import { test, expect, request as pw } from '@playwright/test';
import http from 'node:http';
import crypto from 'node:crypto';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };        // local seed only
const ZP = Number(process.env.E2E_ZELTY_PORT || 0);
const KEY = 'zk-e2e-restaurant-0042';

let fake;
const zelty = { secret: '', subs: {}, customers: {}, next: 7000 };

test.skip(!ZP || !process.env.ZELTY_WEBHOOK_URL, 'needs the Zelty stand-in env (see the header)');

test.beforeAll(async () => {
  fake = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      const j = body ? JSON.parse(body) : {};
      const send = (code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };
      if ((req.headers.authorization || '') !== `Bearer ${KEY}`) return send(401, { errno: 4 });
      const path = req.url.split('?')[0].replace(/^\/2\.12/, '');
      if (path === '/info') return send(200, { errno: 0, version: '2.12', brand_id: 34, restaurant_id: 4242 });
      if (path === '/restaurants') return send(200, { restaurants: [{ id: 4242, name: 'Démo Zelty' }] });
      if (path === '/webhooks' && req.method === 'POST') {
        Object.assign(zelty.subs, j.webhooks || {});
        if (j.secret_key) zelty.secret = j.secret_key;
        return send(200, { errno: 0 });
      }
      if (path === '/customers' && req.method === 'POST') {
        const hit = Object.values(zelty.customers).find((c) => c.remote_id === j.remote_id);
        const id = hit ? hit.id : zelty.next++;
        zelty.customers[id] = { ...j, id };
        return send(200, { customer: { id, remote_id: j.remote_id } });
      }
      if (path.startsWith('/customers/') && req.method === 'POST') return send(200, { customer: { id: Number(path.split('/').pop()) } });
      if (path === '/orders') return send(200, { orders: [], errno: 0 });
      return send(404, { status: 404 });
    });
  });
  await new Promise((ok) => fake.listen(ZP, '127.0.0.1', ok));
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

test('Zelty: the key connects, a signed order with a card arrives, disconnect', async ({ page, request, baseURL }) => {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const locked = await request.get('/api/owner/pos', { headers: H });
  if (locked.status() === 403) {          // the local seed's plan may lack « API & Intégrations » (local seed only)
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

  await page.setViewportSize({ width: 1536, height: 960 });
  await page.goto('/login');
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const stores = ((br && br.branches) || br || []).filter((b) => b.status !== 'closed');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
  }, [login.access_token, stores[0] && stores[0].id]);

  // 1. Zelty is offered with its key only — where to find it said on the form
  await page.goto('/dashboard/parametres/api?tab=caisse');
  const root = page.getByTestId('caisse-connectors');
  await expect(root).toBeVisible();
  await expect(root.getByRole('button', { name: /Connecter Zelty$/ }), 'no OAuth link for Zelty').toHaveCount(0);
  const form = root.getByTestId('key-zelty');
  await expect(form).toContainText('Marketplace');

  // 2. a wrong key is refused plainly, the right one connects
  await form.locator('input').fill('zk-wrong-key-123');
  await form.getByRole('button', { name: /Connecter Zelty avec la clé/ }).click();
  await expect(page.getByRole('status')).toContainText('Zelty');
  await form.locator('input').fill(KEY);
  await form.getByRole('button', { name: /Connecter Zelty avec la clé/ }).click();
  const card = page.getByTestId('caisse-zelty');
  await expect(card).toContainText('Connectée', { timeout: 30_000 });   // the first cards go to Zelty during the connect
  await expect(card).toContainText('Démo Zelty');
  await expect(card, 'never the key on the page').not.toContainText(KEY);
  expect(zelty.subs['order.ended'], 'order.ended subscribed on FidClic\'s door').toEqual({ target: process.env.ZELTY_WEBHOOK_URL, version: 'v2' });
  expect(zelty.secret.length, 'a secret of its own').toBeGreaterThanOrEqual(40);
  const pushed = Object.values(zelty.customers);
  expect(pushed.length, 'the cards went to Zelty').toBeGreaterThan(0);
  expect(pushed[0].remote_id, 'the remote id is the bare card code').toMatch(/^FT-[A-Z0-9]+$/);
  expect(Object.keys(pushed[0]).sort(), 'names + card code only').toEqual(['check_existing', 'fname', 'id', 'name', 'remote_id']);

  // 3. Zelty rings: an order closed with that customer
  const c = pushed[0];
  const oid = Date.now() % 1e9;
  const event = JSON.stringify({ event_id: `ev-${oid}`, event_name: 'order.ended', created_at: new Date().toISOString(), version: 'v2',
    brand_id: 34, restaurant_id: 4242, data: { id: oid, id_restaurant: 4242, status: 255, price: 1490, created_at: new Date().toISOString(),
      contents: [{ name: 'Menu du jour', price: { amount_inc_tax: 1490 } }], transactions: [], customer: { id: c.id, remote_id: c.remote_id } } });
  const forged = await request.post('/api/pos/zelty/webhook', { data: event, headers: { 'content-type': 'application/json', 'x-zelty-hmac-sha256': '0'.repeat(64) } });
  expect(forged.status(), 'a forged signature is refused').toBe(401);
  const sig = crypto.createHmac('sha256', zelty.secret).update(event).digest('hex');
  const rang = await request.post('/api/pos/zelty/webhook', { data: event, headers: { 'content-type': 'application/json', 'x-zelty-hmac-sha256': sig } });
  expect(rang.status(), await rang.text()).toBe(200);
  await request.post('/api/pos/zelty/webhook', { data: event, headers: { 'content-type': 'application/json', 'x-zelty-hmac-sha256': sig } });

  await page.reload();
  await page.getByRole('button', { name: 'Caisse' }).click();
  const tiles = page.getByTestId('caisse-zelty');
  await expect(tiles.getByText('Tickets aujourd’hui').locator('..')).toContainText('1');
  await expect(tiles.getByText('Avec une carte FidClic').locator('..')).toContainText('1');

  // 4. Déconnecter
  page.once('dialog', (d) => d.accept());
  await tiles.getByRole('button', { name: /Déconnecter/ }).click();
  await expect(page.getByRole('status')).toContainText('déconnectée');
  await expect(page.getByTestId('caisse-zelty')).toHaveCount(0);
  await expect(page.getByTestId('caisse-connectors').getByTestId('key-zelty')).toBeVisible();
});
