// « Une fois / À chaque visite » (user, 2026-12-23): the owner chooses, while
// creating the offer, whether one client uses it once or at each visit. The
// choice is asked in step 1, « Une fois » to start with, kept by a draft, and
// said to the client.
// Runs against the local server only (scripts/dev_local.py — demo data in memory).
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only

for (const [name, viewport] of [['phone', { width: 390, height: 844 }], ['desktop', { width: 1440, height: 900 }]]) {
  test(`the choice is asked, starts on « Une fois », and a draft keeps it (${name})`, async ({ page, request }) => {
    await page.setViewportSize(viewport);
    const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
    const H = { Authorization: `Bearer ${login.access_token}` };
    const br = await (await request.get('/api/owner/branches', { headers: H })).json();
    const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
    const SH = { ...H, ...(store ? { 'X-FidClic-Store': store } : {}) };
    await page.goto('/login');
    await page.evaluate(([t, s]) => {
      localStorage.setItem('fidelitour_access_token', t);
      if (s) localStorage.setItem('ft_selected_branch_v1', s);
    }, [login.access_token, store]);

    await page.goto('/dashboard/campaigns?nouveau=offre');
    const dialog = page.getByRole('dialog');
    const once = dialog.getByRole('radio', { name: /Une fois/ });
    const every = dialog.getByRole('radio', { name: /À chaque visite/ });
    await expect(once).toHaveAttribute('aria-checked', 'true');
    await expect(every).toHaveAttribute('aria-checked', 'false');
    await every.click();
    await expect(every).toHaveAttribute('aria-checked', 'true');
    await expect(once).toHaveAttribute('aria-checked', 'false');
    const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(over, 'nothing wider than the screen').toBeLessThanOrEqual(1);
    if (process.env.SHOT_DIR) { await every.scrollIntoViewIfNeeded(); await page.screenshot({ path: `${process.env.SHOT_DIR}/usage-${name}.png` }); }

    const title = `Offre fidèle ${name} ${Date.now() % 100000}`;
    await dialog.getByPlaceholder('-20% sur votre prochain achat').fill(title);
    await dialog.getByRole('button', { name: /^Suivant/ }).click();
    await dialog.getByRole('textbox').first().fill('Bonjour, profitez-en !');
    await dialog.getByRole('button', { name: /brouillon/i }).first().click();
    await expect(page.getByText('Brouillon enregistré.')).toBeVisible({ timeout: 15_000 });

    const list = await (await request.get('/api/owner/campaigns/list?per_page=50', { headers: SH })).json();
    const row = (list.rows || []).find((c) => c.name === title);
    expect(row, 'the draft is listed').toBeTruthy();
    expect(row.terms).toMatch(/valable à chaque visite$/);
    const draft = await (await request.get(`/api/owner/campaigns/drafts/${row.id}`, { headers: SH })).json();
    expect(draft.offer.usage).toBe('every_visit');
  });
}
