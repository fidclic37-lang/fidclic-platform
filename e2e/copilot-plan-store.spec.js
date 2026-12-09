/**
 * Le plan d'action sur 7 jours, par établissement (user, 2026-12-09): a shop
 * with several stores never saw its plan — the page asked for « Toutes les
 * branches », an option that no longer exists. With a store chosen in the
 * menu, the page shows that store's plan and « Préparer les étapes » drafts
 * its steps (nothing is sent). The demo café has two stores. Local server only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
test.use({ viewport: { width: 1536, height: 960 } });

test('a store chosen: its 7-day plan is shown and its steps can be prepared', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const stores = ((br && br.branches) || br || []).filter((x) => x.status !== 'closed');
  expect(stores.length).toBeGreaterThan(1);                      // a multi-store shop
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, stores[0].id]);

  await page.goto('/dashboard/ai-assistant#plan');
  const plan = page.locator('#plan');
  await expect(plan.getByText("Plan d'action automatique sur 7 jours")).toBeVisible({ timeout: 20_000 });
  await expect(plan.getByText('Toutes les branches')).toHaveCount(0);
  const prepare = plan.getByRole('button', { name: 'Préparer les étapes' });
  await expect(prepare).toBeVisible();
  await expect(plan.getByText(/Aujourd'hui|Demain/).first()).toBeVisible();
  await prepare.click();
  await expect(plan.getByText('Préparée').first()).toBeVisible({ timeout: 20_000 });
  await plan.screenshot({ path: 'test-results/copilot-plan-store.png' });

  // the server: that store's plan, its drafts for its clients only
  const pageData = await (await request.get('/api/owner/copilot/page', { headers: { ...H, 'X-FidClic-Store': stores[0].id } })).json();
  expect(pageData.plan.available).toBe(true);
  const other = await (await request.get('/api/owner/copilot/page', { headers: { ...H, 'X-FidClic-Store': stores[1].id } })).json();
  expect(other.plan.available).toBe(true);
  expect(other.plan.steps.map((s) => s.id)).not.toEqual(pageData.plan.steps.map((s) => s.id));
  expect(errors).toEqual([]);
});

test("the bell's link (?store=) opens that establishment's plan, then leaves the URL", async ({ page, request }) => {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const stores = ((br && br.branches) || br || []).filter((x) => x.status !== 'closed');
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    localStorage.setItem('ft_selected_branch_v1', s);
  }, [login.access_token, stores[0].id]);
  const seen = [];
  page.on('request', (r) => { if (r.url().includes('/api/owner/copilot/page')) seen.push(r.headers()['x-fidclic-store']); });
  await page.goto(`/dashboard/ai-assistant?store=${stores[1].id}#plan`);
  await expect(page.locator('#plan').getByText("Plan d'action automatique sur 7 jours")).toBeVisible({ timeout: 20_000 });
  await expect.poll(() => page.evaluate(() => localStorage.getItem('ft_selected_branch_v1'))).toBe(stores[1].id);
  await expect.poll(() => new URL(page.url()).search).toBe('');
  expect(new URL(page.url()).hash).toBe('#plan');
  await expect.poll(() => seen[seen.length - 1]).toBe(stores[1].id);
});
