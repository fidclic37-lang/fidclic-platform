/**
 * A Copilote idea, explained and opened (user, 2026-12-09): « Voir les
 * segments de clients » opened the whole Segmentation page, and « Pourquoi en
 * premier ? » stood under the second and third ideas too. Local server only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
test.use({ viewport: { width: 1536, height: 960 } });

test('« Voir le segment concerné » opens that idea’s clients; « Pourquoi cette idée ? » explains it', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = (((br && br.branches) || br || []).find((x) => x.status !== 'closed') || {}).id;
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);

  const recs = (await (await request.get('/api/owner/copilot/page', { headers: { ...H, 'X-FidClic-Store': store } })).json()).recommendations.top;
  const k = recs.findIndex((r) => r.segment);
  expect(k).toBeGreaterThanOrEqual(0);

  await page.goto('/dashboard/ai-assistant');
  await expect(page.getByText('Pourquoi en premier ?')).toHaveCount(0);
  const why = page.getByRole('button', { name: 'Pourquoi cette idée ?' }).nth(k);
  await expect(why).toBeVisible({ timeout: 20_000 });
  await why.click();
  const box = page.getByTestId('reco-why').first();
  await expect(box).toContainText('Classement :');
  await expect(box).toContainText('Le calcul :');
  await expect(box).toContainText(String(recs[k].audience));
  await page.screenshot({ path: 'test-results/reco-why-lines.png' });

  await page.getByRole('button', { name: "Plus d'actions" }).nth(k).click();
  await page.getByTestId('reco-segment').click();
  await expect(page).toHaveURL(/\/dashboard\/segmentation\?segment=reco/);
  const focus = page.getByTestId('segment-focus');
  await expect(focus.getByRole('heading')).toHaveText(recs[k].title, { timeout: 20_000 });
  const shown = (await focus.getByTestId('segment-focus-count').innerText()).replace(/\D/g, '');
  expect(Number(shown)).toBe(recs[k].audience);
  await page.screenshot({ path: 'test-results/reco-segment.png' });

  await focus.getByRole('button', { name: 'Voir toute la liste' }).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await page.getByRole('dialog').getByRole('button', { name: 'Fermer' }).first().click();
  await focus.getByRole('button', { name: 'Fermer ce segment' }).click();
  await expect(focus).toHaveCount(0);
  await expect(page).toHaveURL(/\/dashboard\/segmentation$/);

  // a segment that no longer exists says so; the page still shows
  await page.goto('/dashboard/segmentation?segment=reco%3Anope');
  await expect(page.getByText("n'est plus d'actualité")).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('segment-models')).toBeVisible();
  // …and the page opened from the menu has no panel
  await page.goto('/dashboard/segmentation');
  await expect(page.getByTestId('segment-models')).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('segment-focus')).toHaveCount(0);
  expect(errors).toEqual([]);
});
