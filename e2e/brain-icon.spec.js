/**
 * L'icône cerveau (user, 2026-12-10): a line written there says what it
 * changes, and the ideas of the Copilote, the Tableau de bord and Insights
 * follow. Local server only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
test.use({ viewport: { width: 1536, height: 960 } });

test('what is written in the brain changes the ideas, everywhere', async ({ page, request }) => {
  test.setTimeout(120_000);
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((x) => x.status !== 'closed')?.id || '';
  const wipe = async () => {
    for (const it of (await (await request.get('/api/me/ai-memory', { headers: H })).json()).items) {
      await request.delete(`/api/me/ai-memory/${it.id}`, { headers: H });
    }
  };
  await wipe();
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);

  // the brain icon
  await page.goto('/dashboard/ai-assistant');
  await expect(page.getByText('Remplissez votre mardi')).toHaveCount(0);
  await page.getByRole('button', { name: 'Ce que FidClic IA retient' }).click();
  const list = page.getByTestId('ai-memory');
  for (const t of ['Je ne fais jamais de promo', 'Le samedi est complet, je veux plus de monde le mardi']) {
    await list.getByLabel('Ajouter ce que FidClic IA doit retenir').fill(t);
    await list.getByRole('button', { name: 'Ajouter' }).click();
    await expect(list.getByText(t, { exact: true })).toBeVisible({ timeout: 10_000 });
  }
  await expect(list.getByText('Samedi : plus aucune offre ce jour-là')).toBeVisible();
  await expect(list.getByText('Idée ajoutée : remplir le mardi')).toBeVisible();
  await expect(list.getByText('Moins proposé : offres et promotions')).toBeVisible();
  await page.screenshot({ path: 'test-results/brain-icon-list.png' });
  await page.getByRole('button', { name: 'Fermer' }).first().click();

  // the Copilote: no reload needed
  const card = page.getByText('Remplissez votre mardi').first();
  await expect(card).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('reco-said').filter({ hasText: 'Le samedi est complet' }).first()).toBeVisible();
  await page.screenshot({ path: 'test-results/brain-icon-copilote.png' });
  await page.getByRole('button', { name: 'Préparer le message' }).first().click();
  await expect(page.getByText(/Ce mardi, un moment plus calme/).first()).toBeVisible({ timeout: 20_000 });

  // Tableau de bord and Insights
  await page.goto('/dashboard');
  await expect(page.getByText('Remplissez votre mardi').first()).toBeVisible({ timeout: 20_000 });
  await page.goto('/dashboard/insights');
  await expect(page.getByText('Remplissez votre mardi').first()).toBeVisible({ timeout: 20_000 });
  await page.screenshot({ path: 'test-results/brain-icon-insights.png' });

  // deleted: the idea goes
  await wipe();
  await page.goto('/dashboard/ai-assistant');
  await expect(page.getByRole('button', { name: 'Ce que FidClic IA retient' })).toBeVisible({ timeout: 20_000 });
  await expect(page.getByText('Remplissez votre mardi')).toHaveCount(0);
  expect(errors).toEqual([]);
});
