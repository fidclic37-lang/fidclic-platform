/**
 * Super admin « Ajouter un commerce » = the sign-up link (user, 2026-11-30):
 * the team fills the form (sector of the list, address from the search, the
 * owner), no password is shown, the owner gets « Créer mon mot de passe » by
 * e-mail, chooses one, signs in, accepts the CGU / DPA on the first screen,
 * then reaches the dashboard. Local server only (offline addresses + a kept
 * mailbox: scripts/dev_local.py E2E_OFFLINE).
 */
import { test, expect } from '@playwright/test';
import { signIn } from './helpers/menuOnScreen.js';
import { passwordLink } from './helpers/mailbox.js';

const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };   // local seed only
const SETTLE = { timeout: 60_000 };

test.use({ viewport: { width: 1536, height: 1000 } });

test('a business added by the super admin is made like a sign-up, the owner sets a password and accepts the CGU', async ({ page, request, browser }) => {
  test.setTimeout(180_000);
  const H = await signIn(page, request, ADMIN);
  const stamp = Date.now() % 1000000;
  const name = `Café E2E ${stamp}`;
  const email = `e2e.ajout${stamp}@example.test`;

  await page.goto('/admin/commerces');
  await page.getByRole('button', { name: 'Ajouter un commerce' }).click();
  const create = page.getByRole('button', { name: 'Créer le commerce' });
  await expect(create).toBeDisabled();
  await page.getByPlaceholder('Ex. Café Milano').fill(name);
  await page.getByTestId('add-sector').selectOption('cafe');
  await page.getByTestId('add-address').getByPlaceholder('Commencez à taper votre adresse…').fill('Nationale');
  await page.getByRole('option', { name: /12 Rue Nationale 37000 Tours/ }).click();
  await page.locator('label', { hasText: 'Prénom *' }).locator('input').fill('Lina');
  await page.locator('label', { hasText: /^Nom \*/ }).locator('input').fill('Rossi');
  await page.getByPlaceholder('contact@commerce.fr').fill(email);
  await page.locator('label', { hasText: 'Téléphone *' }).locator('input').fill(`06 ${String(stamp).padStart(8, '0').replace(/(\d\d)(?=\d)/g, '$1 ')}`);
  await expect(create).toBeEnabled();
  await create.click();

  await expect(page.getByTestId('invite-sent')).toBeVisible(SETTLE);
  await expect(page.getByTestId('invite-sent')).toContainText(email);
  await expect(page.getByText(/Mot de passe :/)).toHaveCount(0);          // no password on screen any more

  // made like a sign-up
  const list = await (await request.get(`/api/admin/commerces?q=${encodeURIComponent(name)}`, { headers: H })).json();
  const row = list.rows.find((r) => r.name === name);
  expect(row, JSON.stringify(list.rows.map((r) => r.name))).toBeTruthy();

  // the owner, in their own browser
  const link = await passwordLink(request, email);
  expect(link).toBeTruthy();
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const owner = await ctx.newPage();
  await owner.goto(new URL(link).pathname + new URL(link).search);
  await expect(owner.getByRole('heading', { name: 'Créez votre mot de passe' })).toBeVisible(SETTLE);
  await expect(owner.getByText('valable 7 jours')).toBeVisible();
  await owner.getByPlaceholder('Nouveau mot de passe').fill('Lina-e2e-2026!x');
  await owner.getByPlaceholder('Confirmez le mot de passe').fill('Lina-e2e-2026!x');
  await owner.getByRole('button', { name: 'Enregistrer' }).click();
  await expect(owner.getByRole('heading', { name: 'Mot de passe créé' })).toBeVisible(SETTLE);
  await owner.getByRole('link', { name: 'Se connecter' }).click();

  await owner.locator('input[type="email"]').fill(email);
  await owner.locator('input[type="password"]').fill('Lina-e2e-2026!x');
  await owner.locator('input[type="password"]').press('Enter');
  await expect(owner).toHaveURL(/\/onboarding\/conditions/, SETTLE);
  await expect(owner.getByTestId('terms-page')).toContainText(name);
  // the server too keeps the owner out before the CGU (not only this screen)
  const blocked = await owner.request.get('/api/owner/card-template');
  expect(blocked.status()).toBe(403);
  // nothing else opens before the CGU
  await owner.goto('/dashboard');
  await expect(owner).toHaveURL(/\/onboarding\/conditions/, SETTLE);
  await owner.getByRole('button', { name: 'Accepter et continuer' }).click();
  await expect(owner.getByText('Cochez la case pour continuer.')).toBeVisible();
  await owner.getByTestId('terms-check').check();
  await owner.getByRole('button', { name: 'Accepter et continuer' }).click();
  await expect(owner).toHaveURL(/\/dashboard/, SETTLE);
  expect((await owner.request.get('/api/owner/card-template')).status()).toBe(200);
  await owner.reload();
  await expect(owner).not.toHaveURL(/\/onboarding\/conditions/, SETTLE);

  // the link worked once
  const again = await request.post('/api/auth/reset-password', { data: { token: new URL(link).searchParams.get('token'), new_password: 'Other-e2e-2026!y' } });
  expect(again.status()).toBe(410);
  await ctx.close();
});
