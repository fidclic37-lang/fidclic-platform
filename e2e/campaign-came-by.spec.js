// « CA généré », the whole picture (user, 2026-12-09): the campaign's detail
// says how much the campaign brought and how much its clients spend at their
// usual rhythm anyway. Runs against the local server only (scripts/dev_local.py
// — demo data in memory; the client, the campaign and the scan are made here).
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only

test.use({ viewport: { width: 1536, height: 960 } });

test('the campaign detail splits « CA généré »: the campaign vs the usual rhythm', async ({ page, request }) => {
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
  const made = await (await request.post('/api/join/cafe-lumiere', { data: {
    name: `Revenu ${tag}`, phone: `07${String(Date.now()).slice(-8)}`, postal_code: '37000', birthday: '03/04/1992',
    consent: true, ...(slug ? { store: slug } : {}) } })).json();
  let id = made.customer_id || made.id;
  if (!id) {
    const rows = (await (await request.get(`/api/owner/clients/list?per_page=20&search=${encodeURIComponent(`Revenu ${tag}`)}`,
      { headers: SH })).json()).rows || [];
    id = rows.find((c) => c.name === `Revenu ${tag}`)?.id;
  }
  expect(id && made.barcode_id, JSON.stringify(made)).toBeTruthy();
  const title = `Retour ${tag}`;
  const sent = await request.post('/api/owner/campaigns/compose', { headers: SH,
    data: { title, message: 'Bonjour {prénom} !', customer_ids: [id] } });
  expect(sent.ok(), await sent.text()).toBeTruthy();
  const scan = await request.post('/api/owner/scan', { headers: SH,
    data: { barcode_id: made.barcode_id, amount_paid: 12, ...(store ? { branch_id: store } : {}) } });
  expect(scan.ok(), await scan.text()).toBeTruthy();

  const d = await (await request.get(`/api/owner/campaigns/${(await sent.json()).id}/detail`, { headers: SH })).json();
  expect(d.stats.came_by.campaign.visits + d.stats.came_by.habit.visits).toBe(1);
  expect(d.stats.came_by.campaign.revenue + d.stats.came_by.habit.revenue).toBe(d.stats.revenue);

  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  await page.goto('/dashboard/campaigns');
  await page.getByText(title).first().click();
  const box = page.getByRole('dialog', { name: `Campagne ${title}` });
  await expect(box).toBeVisible({ timeout: 15_000 });
  const more = box.getByTestId('came-by');
  await more.getByText("Plus de détails : d'où vient ce CA généré ?").click();
  await expect(more).toContainText('grâce à la campagne');
  await expect(more).toContainText('à leur rythme habituel');
  await expect(more).toContainText('12');
  await page.screenshot({ path: 'test-results/campaign-came-by.png' });
  expect(errors).toEqual([]);
});
