/**
 * The « serious » holes of the 2026-12-21 audit, in a real browser on the
 * local server:
 *   • 5 wrong passwords on the login page → the page says the account is
 *     blocked for an hour, and the right password is refused too;
 *   • « Se déconnecter » in the menu ends the session on the server: a copy
 *     of the token taken before no longer opens anything.
 * Each test makes its own owner account, so no seed account is ever blocked.
 */
import { test, expect } from '@playwright/test';

const uniq = () => `${Date.now()}${Math.floor(Math.random() * 1000)}`;
const PW = 'Guard-Test-2026!x';

async function newOwner(request) {
  const email = `guard.${uniq()}@example.test`;
  const r = await request.post('/api/auth/register', {
    data: { email, password: PW, first_name: 'Garde', last_name: 'Test', accepted_terms: true, phone: '0612345678' },
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return email;
}

async function typeLogin(page, email, password) {
  await page.locator('input[type="email"]').first().fill(email);
  await page.locator('input[type="password"]').first().fill(password);
  await page.locator('form button[type="submit"]').first().click();
}

test('5 wrong passwords: the login page says « bloqué », the right one is refused too', async ({ page, request }) => {
  const email = await newOwner(request);
  await page.goto('/login');
  for (let i = 0; i < 4; i += 1) {
    await typeLogin(page, email, `wrong-${i}`);
    await expect(page.getByText(/incorrect/i).first()).toBeVisible();
  }
  await typeLogin(page, email, 'wrong-5');
  await expect(page.getByText(/compte bloqué encore 60 min/)).toBeVisible();
  await typeLogin(page, email, PW);
  await expect(page.getByText(/compte bloqué encore/)).toBeVisible();
  await expect(page).toHaveURL(/\/login/);
});

test('« Se déconnecter » in the menu ends the session: an old copy of the token stops working', async ({ page, request }) => {
  // its own session of the seed owner: ending it signs no other test out
  const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const token = login.access_token;
  const H = { Authorization: `Bearer ${token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
  }, [token, store]);
  await page.setViewportSize({ width: 1440, height: 900 });       // the menu with « Se déconnecter »
  await page.goto('/dashboard');
  expect((await request.get('/api/auth/me', { headers: H })).status()).toBe(200);
  await page.getByRole('button', { name: 'Se déconnecter' }).first().click();
  await expect(page).toHaveURL(/\/login|\/$/, { timeout: 15000 });
  await expect.poll(async () => (await request.get('/api/auth/me', { headers: H })).status()).toBe(401);
});
