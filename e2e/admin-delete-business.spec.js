/**
 * Super admin › « Supprimer définitivement » a business (user, 2026-11-11):
 * the name typed to confirm, the business leaves « Tous » for « Supprimés »,
 * its page says so, and its owner can no longer sign in. Local server only —
 * on a business this test creates for itself.
 */
import { test, expect } from '@playwright/test';
import { signIn } from './helpers/menuOnScreen.js';
import { addBusiness } from './helpers/addBusiness.js';
import { passwordLink } from './helpers/mailbox.js';

const ADMIN = { email: 'admin@fidelitour.com', password: 'Fidelit0ur!Adm' };   // local seed only
const SETTLE = { timeout: 60_000 };

test.use({ viewport: { width: 1536, height: 1000 } });

test('a business deleted by the super admin moves to « Supprimés », its owner is shut out', async ({ page, request, playwright, baseURL }) => {
  // the admin list reads every business (≈5 s per load on the local mock database): room for three loads
  test.setTimeout(180_000);
  const H = await signIn(page, request, ADMIN);
  const name = `Boutique Test Suppr ${Date.now() % 100000}`;
  const { id: tid, owner } = await addBusiness(request, H, { name, email: `suppr${Date.now()}@example.test` });
  // the owner's own password, from the « Créer mon mot de passe » e-mail — in
  // the owner's own session: a login here would replace the admin's cookie
  const ownerApi = await playwright.request.newContext({ baseURL });
  const link = await passwordLink(request, owner.email);
  owner.password = 'Suppr-e2e-2026!x';
  const set = await ownerApi.post('/api/auth/reset-password', { data: { token: new URL(link).searchParams.get('token'), new_password: owner.password } });
  expect(set.ok(), await set.text()).toBeTruthy();
  expect((await ownerApi.post('/api/auth/login', { data: { email: owner.email, password: owner.password } })).ok()).toBeTruthy();

  await page.goto(`/admin/commerces/${tid}`);
  await page.getByRole('button', { name: "Plus d'actions" }).click();
  await page.getByRole('button', { name: /Supprimer définitivement/ }).click();
  const go = page.getByRole('button', { name: 'Supprimer définitivement' });
  await page.getByPlaceholder(/commerce fermé/).fill('Compte de test e2e');
  await page.getByLabel('Nom du commerce').fill('pas le bon nom');
  await expect(go).toBeDisabled();
  await page.getByLabel('Nom du commerce').fill(name);
  await go.click();
  await expect(page.getByTestId('commerce-deleted')).toBeVisible(SETTLE);

  // out of « Tous », in « Supprimés » (the list itself, then the tab on screen)
  const all = await (await request.get(`/api/admin/commerces?q=${encodeURIComponent(name)}`, { headers: H })).json();
  expect(all.rows.map((r) => r.id)).not.toContain(tid);
  expect(all.counts.supprime).toBeGreaterThan(0);
  await page.goto('/admin/commerces?tab=supprime');
  await expect(page.getByText(name).first()).toBeVisible(SETTLE);

  // its owner is shut out
  const login = await ownerApi.post('/api/auth/login', { data: { email: owner.email, password: owner.password } });
  const tok = login.ok() ? (await login.json()).access_token : null;
  if (tok) {
    const me = await ownerApi.get('/api/auth/me', { headers: { Authorization: `Bearer ${tok}` } });
    expect([401, 403]).toContain(me.status());
  } else {
    expect([401, 403]).toContain(login.status());
  }
});
