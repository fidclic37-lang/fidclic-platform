/**
 * Clients › a client's « Carte Wallet » (user, 2026-10-30, ROYAL TRIM
 * LIBÉRTÉ: « 80 % des clients doivent rafraîchir leur carte »): where the card
 * is, its iPhones, its last pushes and every registration event with its
 * reason. Local server only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
test.use({ viewport: { width: 1536, height: 960 } });

test('Carte Wallet: a card on no iPhone, and a refused registration in its history', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((x) => x.status !== 'closed')?.id || '';
  const stamp = String(Date.now()).slice(-6);
  const pub = await (await request.get('/api/join/cafe-lumiere/page')).json();
  const signup = await (await request.post('/api/join/cafe-lumiere', { data: {
    name: `Wallet ${stamp}`, phone: `07${String(Date.now()).slice(-8)}`, postal_code: '37000', birthday: '01/02/1990', consent: true,
    ...((pub.stores || []).length ? { store: pub.stores[0].slug } : {}) } })).json();
  // an iPhone that tries to register with a wrong key — Apple's real callback path
  const reg = await request.post(`/api/passes/v1/devices/E2EDEVICE${stamp}000/registrations/pass.com.fidclic.test/${signup.barcode_id}`, {
    headers: { Authorization: 'ApplePass wrong-key-wrong-key-wrong-key' }, data: { pushToken: `tok${stamp}` } });
  expect(reg.status()).toBe(401);

  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  await page.goto('/dashboard/customers');
  await page.getByPlaceholder('Rechercher un client (nom, email, téléphone…)').fill(`Wallet ${stamp}`);
  await page.getByRole('button', { name: `Wallet ${stamp}`, exact: true }).click();
  await expect(page.getByRole('dialog', { name: 'Profil client' })).toBeVisible();
  await page.getByRole('tab', { name: 'Carte Wallet' }).click();
  const panel = page.getByRole('dialog', { name: 'Carte Wallet' });
  await expect(panel.getByTestId('client-wallet')).toBeVisible({ timeout: 10_000 });
  await expect(panel.getByTestId('wallet-state')).toHaveAttribute('data-state', 'none');
  await expect(panel).toContainText('Aucun iPhone inscrit');
  await expect(panel.getByTestId('wallet-event').first()).toContainText("Inscription de l'iPhone refusée");
  await expect(panel.getByTestId('wallet-event').first()).toContainText('clé de la carte invalide');
  await expect(panel).not.toContainText(`E2EDEVICE${stamp}000`);       // device ids shortened
  // kept from the card's birth (2026-12-16): the oldest line is the creation, from the record, with its year
  const last = panel.getByTestId('wallet-event').last();
  await expect(last).toHaveAttribute('data-kind', 'card_created');
  await expect(last).toHaveAttribute('data-source', 'fiche');
  await expect(last).toContainText('Carte créée');
  await expect(last).toContainText("d'après la fiche client");
  await expect(last).toContainText(String(new Date().getFullYear()));
  await expect(panel.getByTestId('wallet-events-more')).toHaveCount(0);
  await page.screenshot({ path: 'test-results/client-wallet.png' });
  expect(errors).toEqual([]);
});

test('Carte Wallet: a long history comes page by page with « Voir plus »', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const list = await (await request.get('/api/owner/clients/list?per_page=5', { headers: H })).json();
  const c = (list.rows || []).find((x) => x.barcode_id);
  const asked = [];
  // the first page says « more »: 50 lines; the next page is the server's real end of the history
  await page.route('**/api/owner/clients/*/wallet*', async (route) => {
    const url = new URL(route.request().url());
    asked.push(url.searchParams.get('events_skip'));
    if (url.searchParams.get('events_skip')) {
      url.searchParams.delete('events_skip');
      const real = await route.fetch({ url: url.toString() });
      const body = await real.json();
      return route.fulfill({ response: real, json: body });
    }
    const real = await route.fetch();
    const body = await real.json();
    body.apple.events = Array.from({ length: 50 }, (_, i) => ({ at: new Date(Date.UTC(2026, 11, 1, 12, 0) - i * 3600e3).toISOString(),
      kind: 'renewed', label: 'iPhone réinscrit (nouveau jeton de notification)', detail: null, device: 'ab…cd', source: 'log' }));
    body.apple.events_more = true;
    return route.fulfill({ response: real, json: body });
  });
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((x) => x.status !== 'closed')?.id || '';
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  await page.goto('/dashboard/customers');
  await page.getByPlaceholder('Rechercher un client (nom, email, téléphone…)').fill(c.name);
  await page.getByRole('button', { name: c.name, exact: true }).first().click();
  await page.getByRole('tab', { name: 'Carte Wallet' }).click();
  const panel = page.getByRole('dialog', { name: 'Carte Wallet' });
  await expect(panel.getByTestId('wallet-event')).toHaveCount(50, { timeout: 10_000 });
  await expect(panel.locator('[data-testid="wallet-event"][data-source="fiche"]')).toHaveCount(0);
  await panel.getByTestId('wallet-events-more').click();
  await expect(panel.locator('[data-testid="wallet-event"][data-kind="card_created"]')).toHaveCount(1);
  expect(await panel.getByTestId('wallet-event').count()).toBeGreaterThan(50);
  await expect(panel.getByTestId('wallet-events-more')).toHaveCount(0);
  expect(asked).toContain('50');
  await page.screenshot({ path: 'test-results/client-wallet-more.png' });
  expect(errors).toEqual([]);
});
