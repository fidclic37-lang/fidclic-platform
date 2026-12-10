// A filter saved on the Clients page is the clients it lists, everywhere (user,
// 2026-12-09): as a campaign's segment it reached every client, and
// Segmentation called it « Tous vos clients ». Local server only
// (scripts/dev_local.py — demo data in memory).
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only

test.use({ viewport: { width: 1536, height: 1000 } });

test('a saved filter of one client: one in Segmentation, one in the campaign', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  const SH = { ...H, ...(store ? { 'X-FidClic-Store': store } : {}) };
  const pub = await (await request.get('/api/join/cafe-lumiere/page')).json();
  const slug = (pub.stores || []).find((x) => x.id === store)?.slug;
  const name = `Filtre ${Date.now() % 1000000}`;
  await request.post('/api/join/cafe-lumiere', { data: { name, phone: `06${String(Date.now()).slice(-8)}`, postal_code: '37000',
    birthday: '03/04/1990', consent: true, ...(slug ? { store: slug } : {}) } });
  const all = (await (await request.get('/api/owner/clients/list', { headers: SH })).json()).total;
  expect(all).toBeGreaterThan(1);

  const seg = await (await request.post('/api/owner/segments', { headers: SH,
    data: { name: `Segment ${name}`, filters: { segment: 'all', status: '', search: name, sort: 'recent' } } })).json();
  const pre = await (await request.post('/api/owner/campaigns/audience-preview', { headers: SH,
    data: { audience: { mode: 'segment', segment: `seg:${seg.id}` } } })).json();
  expect(pre.count).toBe(1);

  await page.goto('/login');
  await page.evaluate(([tok, s]) => {
    localStorage.setItem('fidelitour_access_token', tok);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  await page.goto('/dashboard/segmentation');
  const row = page.getByRole('row').filter({ hasText: `Segment ${name}` });
  await expect(row).toContainText('Filtre de la page Clients');
  await expect(row).not.toContainText('Tous vos clients');
  await expect(row.getByRole('cell').nth(1)).toHaveText('1');
  await request.delete(`/api/owner/segments/${seg.id}`, { headers: SH });
  expect(errors).toEqual([]);
});
