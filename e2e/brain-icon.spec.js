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
  await expect(list.getByText('Plus proposé : offres et promotions')).toBeVisible();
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

test('the establishment is asked, and an AI message says it must be read', async ({ page, request }) => {
  test.setTimeout(120_000);
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((x) => x.status !== 'closed')?.id || '';
  // two establishments, as the server says it (the rules: api/tests/test_ai_follows_owner.py)
  const line = { id: 'l1', text: 'Le samedi est complet', source: 'vous', at: new Date().toISOString(), effects: [], reading: false };
  let items = []; let chosen = null; let sent = null;
  const listing = () => ({ items, count: items.length, max_chars: 300, stores: [{ id: 's1', name: 'Café Nord' }, { id: 's2', name: 'Café Sud' }] });
  await page.route('**/api/me/ai-memory', async (r) => {
    if (r.request().method() === 'POST') {
      sent = r.request().postDataJSON();
      if (sent.text === 'Trop') return r.fulfill({ status: 429, json: { detail: 'Maximum : réessayez demain.' } });
      items = [{ ...line, ask_store: true }];
      return r.fulfill({ json: { item: items[0] } });
    }
    return r.fulfill({ json: listing() });
  });
  await page.route('**/api/me/ai-memory/read', (r) => r.fulfill({ json: listing() }));
  await page.route('**/api/me/ai-memory/l1/store', (r) => {
    chosen = r.request().postDataJSON();
    items = [{ ...line, store: 's2', store_name: 'Café Sud', ask_store: false }];
    return r.fulfill({ json: { item: items[0] } });
  });
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  await page.goto('/dashboard/ai-assistant');
  await page.getByRole('button', { name: 'Ce que FidClic IA retient' }).click();
  const list = page.getByTestId('ai-memory');
  await list.getByLabel('Ajouter ce que FidClic IA doit retenir').fill('Le samedi est complet');
  await list.getByRole('button', { name: 'Ajouter' }).click();
  const ask = list.getByTestId('ai-memory-ask-store');
  await expect(ask).toContainText('De quel établissement parle cette phrase ?');
  expect(sent).toEqual({ text: 'Le samedi est complet' });          // not chosen: not sent as « tous »
  await page.screenshot({ path: 'test-results/brain-icon-ask-store.png' });
  await ask.getByRole('button', { name: 'Café Sud' }).click();
  await expect(list.getByText('Ajouté par vous · Café Sud')).toBeVisible();
  await expect(ask).toHaveCount(0);
  expect(chosen).toEqual({ store: 's2' });
  // the day's maximum is said
  await list.getByLabel('Établissement concerné').selectOption('all');
  await list.getByLabel('Ajouter ce que FidClic IA doit retenir').fill('Trop');
  await list.getByRole('button', { name: 'Ajouter' }).click();
  await expect(list.getByRole('alert')).toContainText('réessayez demain');
  expect(sent).toEqual({ text: 'Trop', store: '' });

  // the composer: what the IA wrote is said to be read before it goes
  await page.route('**/api/owner/campaigns/ai-draft', (r) => r.fulfill({ json: { title: 'On vous attend', message: 'Passez nous voir mardi.' } }));
  await page.goto('/dashboard/campaigns?template=ia:en_retard');
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible({ timeout: 20_000 });
  await expect(dialog.getByTestId('ai-written')).toHaveCount(0);
  await dialog.getByRole('button', { name: 'FidClic IA', exact: true }).click();
  await dialog.getByRole('button', { name: 'Rédiger' }).click();
  await expect(dialog.getByTestId('ai-written')).toContainText("relisez-le avant de l'envoyer", { timeout: 10_000 });
  await page.screenshot({ path: 'test-results/brain-icon-ai-written.png' });
  const box = dialog.locator('#cg-message');
  await box.click();
  await page.keyboard.press('End');
  await page.keyboard.type(' À bientôt !');
  await expect(dialog.getByTestId('ai-written')).toHaveCount(0);      // the owner rewrote it: his own words
  expect(errors).toEqual([]);
});
