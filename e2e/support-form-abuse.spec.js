// The public contact form (user, 2026-12-26): 5 messages an hour per address,
// and a message written without signing in never passes for a shop's.
// One browser, the real local server: the form's call, then the team's screen
// and the shop's « Mes demandes ».
import { test, expect } from '@playwright/test';

const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };        // local seed only
const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
test.use({ viewport: { width: 1536, height: 960 } });

const signedIn = async (page, request, who) => {
  const login = await (await request.post('/api/auth/login', { data: who })).json();
  await page.goto('/login');
  await page.evaluate((t) => localStorage.setItem('fidelitour_access_token', t), login.access_token);
};

test('a borrowed e-mail is marked « Non vérifié » for the team, and the sixth message is refused', async ({ page, request, playwright, baseURL }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const stranger = await playwright.request.newContext({ baseURL });
  const subject = `Changez mon e-mail ${Date.now()}`;
  const codes = [];
  for (let i = 0; i < 6; i += 1) {
    const r = await stranger.post('/api/support/contact', { data: { subject: `${subject} ${i}`, message: 'Bonjour <img src=x onerror=alert(1)>', from_email: OWNER.email, from_name: 'Café Lumière', tenant_slug: 'cafe-lumiere' } });
    codes.push(r.status());
  }
  await stranger.dispose();
  expect(codes).toEqual([200, 200, 200, 200, 200, 429]);

  await signedIn(page, request, ADMIN);
  await page.goto('/admin/support');
  const row = page.getByRole('button').filter({ hasText: 'Non vérifié' }).first();
  await expect(row).toBeVisible({ timeout: 20_000 });
  await row.click();
  await expect(page.getByTestId('unverified-note')).toContainText('ne sont pas vérifiés');
  await page.screenshot({ path: 'test-results/support-unverified.png' });
  expect(errors).toEqual([]);
});

test('the shop whose e-mail was borrowed sees nothing of it in « Mes demandes »', async ({ page, request }) => {
  await signedIn(page, request, OWNER);
  const mine = await (await request.get('/api/owner/support/tickets')).json();
  expect(JSON.stringify(mine)).not.toContain('Changez mon e-mail');
});
