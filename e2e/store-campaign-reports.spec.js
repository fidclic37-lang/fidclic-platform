// The monthly campaign report, one per store (user, 2026-12-25): it follows
// the establishment menu, the owner can also open « Toute l'entreprise », a
// one-store manager only reads its own. The server's answers are given here
// (the figures are tested in api/tests/test_store_campaign_reports.py).
import { test, expect } from '@playwright/test';

const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };        // local seed only
const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only

test.use({ viewport: { width: 1536, height: 960 } });

const totals = (came, revenue) => ({ campaigns: 1, measured: 1, touched: 10, came, expected: 1, extra: came - 1, revenue });
const report = (shop, came, revenue) => ({ month: '2026-11', email: null, data: {
  month: '2026-11', label: 'novembre 2026', shop, generated_at: '2026-12-16T07:00:00+00:00', window_days: 21,
  totals: totals(came, revenue), previous: { ...totals(0, 0), label: 'octobre 2026' }, fidclic_ca: revenue,
  best: [], weakest: [], campaigns: [], pending: [], learnings: [], advice: [],
  autopilot: { prepared: 0, sent: 0, skipped: 0, expired: 0 }, method: 'Méthode.' } });

async function open(page, request, { owner = true, refuse = false } = {}) {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed');
  const calls = [];
  await page.route(/\/api\/owner\/campaign-reports/, async (route) => {
    const url = new URL(route.request().url());
    const company = url.searchParams.get('view') === 'company';
    calls.push(`${route.request().headers()['x-fidclic-store']}|${url.pathname.split('campaign-reports')[1]}|${company}`);
    if (refuse) return route.fulfill({ status: 400, json: { detail: "Choisissez d'abord l'établissement dans le menu." } });
    if (url.pathname.endsWith('/pdf')) {
      return route.fulfill({ status: 200, contentType: 'application/pdf', body: '%PDF-1.4',
        headers: { 'Content-Disposition': 'attachment; filename="rapport-campagnes-2026-11-centre.pdf"' } });
    }
    if (url.pathname.endsWith('/2026-11')) {
      return route.fulfill({ json: company ? report('Café Lumière', 77, 770) : report(`Café Lumière — ${store.name}`, 33, 330) });
    }
    return route.fulfill({ json: { plan_ok: true, settings: { day: 16, email: true }, next_on: '2027-01-16', can_edit: owner,
      last_month: '2026-11', last_month_label: 'novembre 2026', multi: true, company_view: owner,
      store: company ? null : { id: store.id, name: store.name },
      reports: [{ month: '2026-11', label: 'novembre 2026', generated_at: null, totals: null, seen: true }] } });
  });
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store.id]);
  await page.goto('/dashboard/campaigns/reports');
  return { errors, store, calls };
}

test("the owner reads the store's report, then the whole company's, and back", async ({ page, request }) => {
  const { errors, store, calls } = await open(page, request);
  const view = page.getByTestId('report-view');
  await expect(view).toBeVisible({ timeout: 15_000 });
  await expect(view.getByRole('button', { name: store.name })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByText('330,00 €').first()).toBeVisible();
  await page.screenshot({ path: 'test-results/store-report.png' });
  await view.getByRole('button', { name: "Toute l'entreprise" }).click();
  await expect(page.getByText('770,00 €').first()).toBeVisible();
  await expect(page.getByText('330,00 €')).toHaveCount(0);
  await expect(view.getByRole('button', { name: store.name })).toBeVisible();
  await view.getByRole('button', { name: store.name }).click();
  await expect(page.getByText('330,00 €').first()).toBeVisible();
  expect(calls).toContain(`${store.id}|/2026-11|false`);
  expect(calls).toContain(`${store.id}|/2026-11|true`);
  const [file] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: 'Télécharger le PDF' }).click()]);
  expect(file.suggestedFilename()).toBe('rapport-campagnes-2026-11-centre.pdf');
  expect(errors).toEqual([]);
});

test('a one-store manager reads its store, with no company choice and nothing to edit', async ({ page, request }) => {
  const { errors, store } = await open(page, request, { owner: false });
  await expect(page.getByText('330,00 €').first()).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId('report-view')).toHaveCount(0);
  await expect(page.locator('main').getByText(store.name).first()).toBeVisible();
  await expect(page.getByRole('button', { name: /Rédiger/ })).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('a refusal is said in words, not an endless spinner', async ({ page, request }) => {
  const { errors } = await open(page, request, { refuse: true });
  await expect(page.getByText("Choisissez d'abord l'établissement dans le menu.")).toBeVisible({ timeout: 15_000 });
  expect(errors).toEqual([]);
});

test('the real server: a report written on the page, then the company\'s', async ({ page, request, playwright, baseURL }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const stores = ((br && br.branches) || br || []).filter((b) => b.status !== 'closed');
  // Pro AI for the time of the test, then the demo shop's own (gold). The super
  // admin in a session of its own: a login's cookie wins over the token sent.
  const boss = await playwright.request.newContext({ baseURL });
  const admin = await (await boss.post('/api/auth/login', { data: ADMIN })).json();
  const AH = { Authorization: `Bearer ${admin.access_token}` };
  const plan = (p) => boss.post('/api/admin/commerces/tenant-1/plan', { headers: AH, data: { plan: p } });   // the seed's id
  const up = await plan('vip');
  expect(up.ok(), await up.text()).toBeTruthy();
  try {
    await page.goto('/login');
    await page.evaluate(([t, s]) => {
      localStorage.setItem('fidelitour_access_token', t);
      localStorage.setItem('ft_selected_branch_v1', s);
      try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
    }, [login.access_token, stores[0].id]);
    await page.goto('/dashboard/campaigns/reports');
    await expect(page.getByRole('heading', { name: /Rapports de vos campagnes/ })).toBeVisible({ timeout: 15_000 });
    const listed = await (await request.get('/api/owner/campaign-reports', { headers: { ...H, 'X-FidClic-Store': stores[0].id } })).json();
    expect(listed.plan_ok, JSON.stringify(listed)).toBe(true);
    await page.getByRole('button', { name: /^Rédiger/ }).click();
    await expect(page.getByText(/Rapport de .* rédigé\./)).toBeVisible({ timeout: 30_000 });
    const month = listed.last_month;
    const one = await (await request.get(`/api/owner/campaign-reports/${month}`, { headers: { ...H, 'X-FidClic-Store': stores[0].id } })).json();
    if (stores.length > 1) {
      expect(one.data.shop).toContain(stores[0].name);
      await expect(page.locator('main').getByText(one.data.shop)).toBeVisible();
      await page.getByTestId('report-view').getByRole('button', { name: "Toute l'entreprise" }).click();
      await expect(page.locator('main').getByText(one.data.shop)).toHaveCount(0);
    }
    await page.screenshot({ path: 'test-results/store-report-real.png', fullPage: true });
    expect(errors).toEqual([]);
  } finally { await plan('gold'); await boss.dispose(); }
});
