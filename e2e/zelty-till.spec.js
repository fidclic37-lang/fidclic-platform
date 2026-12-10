// FidClic's page inside the Zelty till (/zelty/caisse): the cashier's journey in
// a real browser, against the real local server, a local stand-in for Zelty's
// API, and a fake till (window.webkit…zeltyLoyaltyHandler) answering as
// docs.zelty.fr › Loyalty SDK says.
//   the owner connects Zelty, sets the reward, asks for a code → the iPad is
//   paired → card scanned → client on the order, reward off by itself → kept
//   for later → taken again → the order ends (signed) → visit + reward once.
// Run with the same environment as e2e/caisse-zelty.spec.js (see its header).
import { test, expect, request as pw } from '@playwright/test';
import http from 'node:http';
import crypto from 'node:crypto';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };        // local seed only
const ZP = Number(process.env.E2E_ZELTY_PORT || 0);
const KEY = 'zk-e2e-restaurant-0042';
const RID = 4242;
let fake; let restore = null; let connId = null; let H = {};
const zelty = { secret: '', customers: {}, next: 7000 };

test.skip(!ZP || !process.env.ZELTY_WEBHOOK_URL, 'needs the Zelty stand-in env (see the header)');
test.describe.configure({ mode: 'serial' });

test.beforeAll(async () => {
  fake = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      const j = body ? JSON.parse(body) : {};
      const send = (code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };
      if ((req.headers.authorization || '') !== `Bearer ${KEY}`) return send(401, {});
      const path = req.url.split('?')[0].replace(/^\/2\.12/, '');
      if (path === '/info') return send(200, { errno: 0, brand_id: 34, restaurant_id: RID });
      if (path === '/restaurants') return send(200, { restaurants: [{ id: RID, name: 'Démo Zelty' }] });
      if (path === '/webhooks') { if (j.secret_key) zelty.secret = j.secret_key; return send(200, { errno: 0 }); }
      if (path === '/customers' && req.method === 'POST') {
        const hit = Object.values(zelty.customers).find((c) => c.remote_id === j.remote_id);
        const id = hit ? hit.id : zelty.next++;
        zelty.customers[id] = { ...j, id };
        return send(200, { customer: { id, remote_id: j.remote_id } });
      }
      if (path.startsWith('/customers/')) return send(200, { customer: { id: Number(path.split('/').pop()) } });
      if (path === '/orders') return send(200, { orders: [] });
      return send(404, {});
    });
  });
  await new Promise((ok) => fake.listen(ZP, '127.0.0.1', ok));
});

test.afterAll(async () => {
  const api = await pw.newContext({ baseURL: test.info().project.use.baseURL });
  if (connId) await api.delete(`/api/owner/pos/connections/${connId}`, { headers: H });
  if (restore) {
    const adm = await (await api.post('/api/auth/login', { data: ADMIN })).json();
    await api.post(`/api/admin/commerces/${restore.tid}/plan`, { headers: { Authorization: `Bearer ${adm.access_token}` }, data: { plan: restore.plan } });
  }
  await api.dispose();
  if (fake) await new Promise((ok) => fake.close(ok));
});

// the till: what Zelty's WebView gives the page
const tillScript = ([rid, first]) => {
  window.sent = []; window.tillClosed = false; window.silent = window.silent || []; window.refuse = {};
  window.till = first || { id: 900001, restaurant_id: rid, customer: null, price: { final_amount_inc_tax: 2500, discounts: [] },
    items: [{ id: 1, name: 'Menu', price: { original_amount_inc_tax: 2500 } }], base: 2500 };
  window.webkit = { messageHandlers: { zeltyLoyaltyHandler: { postMessage: (m) => {
    window.sent.push(m);
    const t = window.till;
    const ok = !window.refuse[m.event];
    if (m.event === 'dismiss') { window.tillClosed = true; return; }
    if (ok && m.event === 'global_discount') {
      const off = Math.min(m.data.amount, t.base);
      t.price = { final_amount_inc_tax: t.base - off, discounts: off ? [{ amount: off }] : [] };
    }
    if (ok && m.event === 'add_customer') t.customer = m.data.customer_id ? { id: m.data.customer_id } : null;
    if (window.silent.includes(m.event)) return;
    setTimeout(() => {
      if (m.event === 'get_order') window.zeltySetOrder(1, JSON.parse(JSON.stringify(t)));
      window.zeltyHandleFunction({ event: m.event, status: window.refuse[m.event] || 'ok' });
    }, 10);
  } } } };
};
const phase = (page) => page.getByTestId('zelty-till');
const actions = (page) => page.evaluate(() => window.sent.filter((m) => m.event !== 'get_order'));
let card; let token;

test('the owner: Zelty connected, the reward set, a code for the iPad; the iPad is paired', async ({ page, request, baseURL, context }) => {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  H = { Authorization: `Bearer ${login.access_token}` };
  const locked = await request.get('/api/owner/pos', { headers: H });
  if (locked.status() === 403) {          // the local seed's plan may lack « API & Intégrations »
    const admin = await pw.newContext({ baseURL });
    const adm = await (await admin.post('/api/auth/login', { data: ADMIN })).json();
    const A = { Authorization: `Bearer ${adm.access_token}` };
    const { plans } = await (await admin.get('/api/admin/plan-limits', { headers: A })).json();
    const d = (await locked.json()).detail;
    const was = (plans || []).find((p) => p.label === d.plan);
    expect((await admin.post(`/api/admin/commerces/${login.tenant_id}/plan`, { headers: A, data: { plan: d.upgrade.key } })).status()).toBe(200);
    await admin.dispose();
    if (was) restore = { tid: login.tenant_id, plan: was.key };
  }
  expect((await request.post('/api/owner/pos/zelty/connect-key', { headers: H, data: { api_key: KEY } })).status()).toBe(200);
  const st = await (await request.get('/api/owner/pos', { headers: H })).json();
  connId = st.connections.find((c) => c.provider === 'zelty').id;

  // a demo client holding a reward: a full card
  const list = await (await request.get('/api/owner/customers?limit=200', { headers: H })).json();
  const rows = list.customers || list.items || list;
  for (const c of rows) {
    const bc = c.barcode_id;
    if (!bc) continue;
    const s = (await request.get(`/api/owner/customers/${c.id}/visits`, { headers: H }));
    if (s.status() !== 200) continue;
    card = card || bc;
    if ((c.visits || 0) >= 10) { card = bc; break; }
  }
  expect(card, 'a demo client').toBeTruthy();

  await page.setViewportSize({ width: 1536, height: 960 });
  await page.goto('/login');
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const stores = ((br && br.branches) || br || []).filter((b) => b.status !== 'closed');
  await page.evaluate(([t, s]) => { localStorage.setItem('fidelitour_access_token', t); if (s) localStorage.setItem('ft_selected_branch_v1', s); },
    [login.access_token, stores[0] && stores[0].id]);
  await page.goto('/dashboard/parametres/api?tab=caisse');
  const box = page.getByTestId('caisse-zelty');
  await expect(box).toBeVisible();
  const rw = box.getByTestId('reward-zelty');
  await expect(rw).toContainText('Garder pour plus tard');
  await rw.getByLabel('Valeur de la récompense en euros').fill('10');
  await rw.getByRole('button', { name: 'Activer' }).click();
  await expect(rw).toContainText('Activée');
  await box.getByRole('button', { name: 'Obtenir un code' }).click();
  const code = await box.getByTestId('till-code').textContent();
  expect(code).toMatch(/^[A-Z0-9]{4}-[A-Z0-9]{4}$/);

  // the iPad
  const ipad = await context.newPage();
  await ipad.setViewportSize({ width: 1180, height: 820 });
  await ipad.addInitScript(tillScript, [RID]);
  await ipad.goto('/zelty/caisse');
  await expect(phase(ipad)).toHaveAttribute('data-phase', 'pair');
  await ipad.getByLabel('Code FidClic').fill('ZZZZ-ZZZZ');
  await ipad.getByRole('button', { name: 'Relier' }).click();
  await expect(ipad.getByRole('alert')).toContainText('incorrect');
  await ipad.getByLabel('Code FidClic').fill(code.toLowerCase());
  await ipad.getByRole('button', { name: 'Relier' }).click();
  await expect(phase(ipad)).toHaveAttribute('data-phase', 'scan');
  token = await ipad.evaluate(() => localStorage.getItem('fidclic_till_zelty'));
  expect(token.length).toBeGreaterThan(30);
  await page.reload();
  await expect(page.getByTestId('tills-zelty')).toContainText('Caisse Zelty');
});

// the order's end, signed as Zelty signs it: 255 paid, 192 cancelled
const endOrder = (request, id, status, customer = null) => {
  const at = new Date().toISOString();
  const ev = JSON.stringify({ event_id: `ev-${id}-${status}`, event_name: 'order.ended', created_at: at, version: 'v2', brand_id: 34,
    restaurant_id: RID, data: { id, id_restaurant: RID, status, price: 2500, created_at: at, contents: [], customer } });
  const sig = crypto.createHmac('sha256', zelty.secret).update(ev).digest('hex');
  return request.post('/api/pos/zelty/webhook', { data: ev, headers: { 'content-type': 'application/json', 'x-zelty-hmac-sha256': sig } });
};
// one card, 2 orders open at most: each test's order is cancelled behind it
const opened = [];
test.afterEach(async ({ request }) => { for (const id of opened.splice(0)) await endOrder(request, id, 192); });

const openTill = async (page, order, setup) => {
  opened.push(order.id);
  await page.setViewportSize({ width: 1180, height: 820 });
  await page.addInitScript(tillScript, [RID, order]);
  if (setup) await page.addInitScript(setup);
  await page.addInitScript((t) => localStorage.setItem('fidclic_till_zelty', t), token);
  await page.goto('/zelty/caisse');
};
const anOrder = (id, o = {}) => ({ id, restaurant_id: RID, customer: null, price: { final_amount_inc_tax: 2500, discounts: [] }, items: [{ id: 1 }], base: 2500, ...o });
const fakeReward = (page, reward) => page.route('**/api/pos/zelty/till/scan', async (route) => {
  const r = await route.fetch(); const d = await r.json();
  await route.fulfill({ response: r, json: { ...d, reward } });
});

test('the hand scanner → the client on the order, the visit at its end', async ({ page, request }) => {
  await openTill(page, anOrder(910001));
  await expect(phase(page)).toHaveAttribute('data-phase', 'scan');
  await expect(page.getByText('Commande de 25 €')).toBeVisible();
  await page.keyboard.type(`https://app.fidclic.com/card/${card}`);      // a scanner types, then Enter
  await page.keyboard.press('Enter');
  await expect(phase(page)).toHaveAttribute('data-phase', 'client');
  const sent = await actions(page);
  expect(sent[0].event).toBe('add_customer');
  const zid = sent[0].data.customer_id;
  // known here only when made here: after caisse-zelty.spec.js on the same server,
  // the link it left names a customer of that spec's own stand-in
  expect(Number.isInteger(zid)).toBe(true);
  if (zelty.customers[zid]) expect(zelty.customers[zid].remote_id).toBe(card);
  await page.screenshot({ path: 'test-results/zelty-till-client.png' });
  await page.getByRole('button', { name: 'Terminer' }).click();
  expect(await page.evaluate(() => window.tillClosed)).toBe(true);

  expect((await endOrder(request, 910001, 255, { id: zid, remote_id: card })).status()).toBe(200);
  const st = await (await request.get('/api/owner/pos', { headers: H })).json();
  expect(st.connections.find((c) => c.id === connId).today.matched).toBeGreaterThanOrEqual(1);
});

// The seed has no waiting reward: the scan answer says « ready », the reward door is played
// (the real one is proved in api/tests/test_pos_zelty_till.py); the till's side is real.
test('a reward comes off by itself, is kept for later, then used', async ({ page }) => {
  const told = [];
  await fakeReward(page, { state: 'ready', name: 'Un burger offert', cents: 1000 });
  await page.route('**/api/pos/zelty/till/reward', (route) => { const b = route.request().postDataJSON(); told.push(b.applied); route.fulfill({ json: { ok: true, cents: b.applied ? 1000 : 0 } }); });
  await openTill(page, anOrder(910002));
  await page.getByRole('button', { name: 'Saisir le code' }).click();
  await page.getByLabel('Code de la carte').fill(card.toLowerCase());
  await page.getByRole('button', { name: 'OK' }).click();
  await expect(page.getByText('−10 € appliqués')).toBeVisible();
  await expect(page.getByText('reste à payer 15 €')).toBeVisible();
  expect((await actions(page)).map((m) => m.event)).toEqual(['add_customer', 'global_discount']);
  await page.screenshot({ path: 'test-results/zelty-till-reward.png' });
  await page.getByRole('button', { name: 'Garder pour plus tard' }).click();
  await expect(page.getByText('gardée pour plus tard')).toBeVisible();
  expect(await page.evaluate(() => window.till.price.final_amount_inc_tax)).toBe(2500);
  await page.getByRole('button', { name: /Utiliser la récompense/ }).click();
  await expect(page.getByText('−10 € appliqués')).toBeVisible();
  expect(told).toEqual([true, false, true]);
});

test('a discount already on the order is never replaced in silence', async ({ page }) => {
  await fakeReward(page, { state: 'ready', name: 'Un burger offert', cents: 1000 });
  await page.route('**/api/pos/zelty/till/reward', (route) => route.fulfill({ json: { ok: true, cents: 1000 } }));
  await openTill(page, anOrder(910003, { price: { final_amount_inc_tax: 2300, discounts: [{ amount: 200 }] } }));
  await page.getByLabel('Code de la carte').fill(card);
  await page.keyboard.press('Enter');
  await expect(page.getByText('Une remise est déjà sur la commande')).toBeVisible();
  expect((await actions(page)).some((m) => m.event === 'global_discount')).toBe(false);
  await page.getByRole('button', { name: 'Remplacer par la récompense' }).click();
  await expect(page.getByText('−10 € appliqués')).toBeVisible();
});

test('the till refuses the discount → said, and FidClic is told back', async ({ page }) => {
  const told = [];
  await fakeReward(page, { state: 'ready', name: 'Un burger offert', cents: 1000 });
  await page.route('**/api/pos/zelty/till/reward', (route) => { const b = route.request().postDataJSON(); told.push(b.applied); route.fulfill({ json: { ok: true, cents: 1000 } }); });
  await openTill(page, anOrder(910004), () => { setTimeout(() => { window.refuse = { global_discount: 'not_available_with_sub_bill' }; }, 0); });
  await expect(phase(page)).toHaveAttribute('data-phase', 'scan');
  await page.evaluate(() => { window.refuse = { global_discount: 'not_available_with_sub_bill' }; });
  await page.getByLabel('Code de la carte').fill(card);
  await page.keyboard.press('Enter');
  await expect(page.getByRole('alert')).toContainText('pas pris la remise');
  expect(told).toEqual([true, false]);
});

test('a till that takes the discount but never answers → the order is read, shown applied', async ({ page }) => {
  await fakeReward(page, { state: 'ready', name: 'Un burger offert', cents: 1000 });
  await page.route('**/api/pos/zelty/till/reward', (route) => route.fulfill({ json: { ok: true, cents: 1000 } }));
  await openTill(page, anOrder(910005));
  await expect(phase(page)).toHaveAttribute('data-phase', 'scan');
  await page.evaluate(() => { window.silent = ['global_discount']; });
  await page.getByLabel('Code de la carte').fill(card);
  await page.keyboard.press('Enter');
  await expect(page.getByText('−10 € appliqués')).toBeVisible({ timeout: 15_000 });
  expect((await actions(page)).filter((m) => m.event === 'global_discount').length).toBe(1);
});

test('another card on an order that has a reward: it comes off the order first', async ({ page }) => {
  const told = []; let asked = 0;
  await page.route('**/api/pos/zelty/till/scan', (route) => {
    asked += 1;
    if (asked === 1) return route.fulfill({ status: 409, json: { detail: { code: 'reward_on_order', message: 'x' } } });
    return route.fulfill({ json: { customer: { first_name: 'Léa', stamps: 2, threshold: 10, points: 0, programme: 'stamps' }, zelty_customer_id: 1, reward: { state: 'none' } } });
  });
  await page.route('**/api/pos/zelty/till/reward', (route) => { told.push(route.request().postDataJSON().applied); route.fulfill({ json: { ok: true, cents: 0 } }); });
  await openTill(page, anOrder(910020, { price: { final_amount_inc_tax: 1500, discounts: [{ amount: 1000 }] } }));
  await page.getByLabel('Code de la carte').fill(card);
  await page.keyboard.press('Enter');
  await expect(page.getByText('Léa')).toBeVisible();
  await expect(page.getByRole('alert')).toContainText('client précédent');
  expect(await page.evaluate(() => window.till.price.final_amount_inc_tax)).toBe(2500);
  expect(told).toEqual([false]);
  expect((await actions(page)).map((m) => [m.event, m.data && m.data.amount])).toEqual([['global_discount', 0], ['add_customer', undefined]]);
});

test('…and when the till will not take it off, nobody takes its place', async ({ page }) => {
  let told = 0;
  await page.route('**/api/pos/zelty/till/scan', (route) => route.fulfill({ status: 409, json: { detail: { code: 'reward_on_order', message: 'x' } } }));
  await page.route('**/api/pos/zelty/till/reward', (route) => { told += 1; route.fulfill({ json: { ok: true, cents: 0 } }); });
  await openTill(page, anOrder(910021, { price: { final_amount_inc_tax: 1500, discounts: [{ amount: 1000 }] } }));
  await expect(phase(page)).toHaveAttribute('data-phase', 'scan');
  await page.evaluate(() => { window.refuse = { global_discount: 'error' }; });
  await page.getByLabel('Code de la carte').fill(card);
  await page.keyboard.press('Enter');
  await expect(page.getByRole('alert')).toContainText('pas pu être retirée');
  await expect(phase(page)).toHaveAttribute('data-phase', 'scan');
  expect(told).toBe(0);
});

test('a client already on the order is recognised without a scan', async ({ page }) => {
  await openTill(page, anOrder(910006, { customer: { id: 7000, remote_id: card } }));
  await expect(phase(page)).toHaveAttribute('data-phase', 'client');
});

test('unknown card, no order, split bill, outside Zelty, an iPad removed', async ({ page, request, context }) => {
  await openTill(page, anOrder(910007));
  await page.getByLabel('Code de la carte').fill('FT-00000000');
  await page.keyboard.press('Enter');
  await expect(page.getByRole('alert')).toContainText('Carte inconnue');
  for (const [o, want] of [[anOrder(910008, { items: [] }), 'none'], [anOrder(910009, { sub_bill: { items: [] } }), 'split']]) {
    const p = await context.newPage();
    await openTill(p, o);
    await expect(phase(p)).toHaveAttribute('data-phase', want);
    await p.close();
  }
  const out = await context.newPage();
  await out.goto('/zelty/caisse');
  await expect(phase(out)).toHaveAttribute('data-phase', 'outside');
  await out.close();

  const { tills } = await (await request.get(`/api/owner/pos/connections/${connId}/tills`, { headers: H })).json();
  for (const t of tills) await request.delete(`/api/owner/pos/connections/${connId}/tills/${t.id}`, { headers: H });
  await page.getByLabel('Code de la carte').fill(card);
  await page.keyboard.press('Enter');
  await expect(phase(page)).toHaveAttribute('data-phase', 'pair');
});
