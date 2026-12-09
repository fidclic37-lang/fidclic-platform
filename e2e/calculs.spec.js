/**
 * Every figure explained (user, 2026-12-09: the Copilote gave « 28 visites »
 * and could not say how it had counted them): Aide › « Comment c'est
 * calculé », with the shop's own numbers; the Copilote answers the question
 * itself and opens that page. Local server, demo shop only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
test.setTimeout(180_000);

async function signIn(page, request) {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((x) => x.status !== 'closed')?.id || '';
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    localStorage.setItem('fidclic:lang-chosen', '1');
    localStorage.setItem('fidelitour:lang', 'fr');
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  return H;
}

for (const [name, viewport] of [['desktop', { width: 1536, height: 960 }], ['phone', { width: 390, height: 844 }]]) {
  test.describe(name, () => {
    test.use({ viewport });
    test('the page: search a figure, read its rule and the calculation of this shop', async ({ page, request }) => {
      const errors = [];
      page.on('pageerror', (e) => errors.push(e.message));
      await signIn(page, request);
      await page.goto('/dashboard/aide');
      await page.getByTestId('lien-calculs').click();
      await expect(page.getByRole('heading', { name: "Comment c'est calculé" })).toBeVisible({ timeout: 60_000 });
      await expect(page.getByTestId('calcul-basket')).toBeVisible({ timeout: 60_000 });
      await page.getByLabel('Rechercher un chiffre').fill('visites par jour en moyenne');
      const row = page.getByTestId('calcul-frequentation');
      await expect(row).toBeVisible();
      await expect(page.getByTestId('calcul-basket')).toHaveCount(0);
      await page.getByLabel('Rechercher un chiffre').fill('panier moyen');
      const basket = page.getByTestId('calcul-basket');
      await basket.getByRole('button').first().click();
      await expect(basket.getByTestId('calcul-live')).toContainText('÷', { timeout: 60_000 });
      // nothing wider than the screen
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThan(3);
      await page.screenshot({ path: `test-results/calculs-${name}.png`, fullPage: false });
      expect(errors).toEqual([]);
    });
  });
}

test.describe('Copilote', () => {
  test.use({ viewport: { width: 1536, height: 960 } });
  test('« how did u count … visits » → the calculation, and the page that explains it', async ({ page, request }) => {
    const H = await signIn(page, request);
    const live = await (await request.get('/api/owner/calculs/frequentation', { headers: H })).json();
    const mean = (live.chez_vous.at(-1) || '').match(/= ([\d,]+) visites/);
    expect(mean, 'the demo shop has a usual day').toBeTruthy();
    const shown = Math.round(Number(mean[1].replace(',', '.')));
    // The demo plan allows 5 questions a day, shared by every file here: the
    // answer is played back with the shop's real calculation (the server's own
    // answer is tested in api/tests/test_copilot_calculs.py).
    await page.route('**/api/owner/copilot/chat', (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      return route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({
          reply: `« ${live.nom} » : ${live.regle}\n\nChez vous :\n${live.chez_vous.map((x) => `• ${x}`).join('\n')}`,
          source: 'model', sources: [],
          actions: [{ label: "Comment c'est calculé", kind: 'navigate', to: '/dashboard/aide/calculs?c=frequentation' }],
        }),
      });
    });
    await page.goto('/dashboard/ai-assistant');
    const box = page.getByPlaceholder(/question|Posez|Écrivez/i).first();
    await box.fill(`how did u count ${shown} visits as average of weekends`);
    await box.press('Enter');
    const said = page.locator('.whitespace-pre-line').last();
    await expect(said).toContainText('Fréquentation moyenne par jour', { timeout: 90_000 });
    await expect(said).toContainText('Chez vous');
    await expect(said).toContainText(/samedi|vendredi/);
    await expect(said).not.toContainText(/ne sais pas|pas le détail|\{"/);
    await page.screenshot({ path: 'test-results/calculs-copilote.png' });
    await page.getByRole('button', { name: "Comment c'est calculé" }).last().click();
    await expect(page).toHaveURL(/aide\/calculs\?c=frequentation/);
    await expect(page.getByTestId('calcul-frequentation').getByTestId('calcul-live')).toContainText('visites par jour', { timeout: 60_000 });
  });

  test('the « ? » of a figure says the same thing', async ({ page, request }) => {
    await signIn(page, request);
    await page.goto('/dashboard/analytics');
    const tip = page.getByRole('button', { name: /panier moyen/i }).first();
    await expect(page.getByText('Panier moyen').first()).toBeVisible({ timeout: 90_000 });
    if (await tip.count()) await tip.click();
    await expect(page.getByText('visites à 0 € comprises').first()).toBeVisible({ timeout: 10_000 });
  });
});
