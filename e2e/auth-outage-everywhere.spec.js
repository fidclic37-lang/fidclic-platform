// Panne du 2026-11-03, suite : la page de connexion dit déjà « Service
// momentanément indisponible ». Toutes les autres portes du compte doivent
// dire pareil quand le serveur ne répond pas (503 de la base, 504 Vercel,
// réseau coupé) — jamais « Code incorrect », jamais « Request failed with
// status code 504 », jamais « l'email est parti » alors que rien n'est parti.
import { test, expect } from '@playwright/test';

const SERVICE = /Service momentanément indisponible/;
const OUTAGES = {
  '503 base': (r) => r.fulfill({ status: 503, contentType: 'application/json',
    body: JSON.stringify({ detail: 'Service momentanément indisponible, réessayez dans quelques minutes.', code: 'db_unavailable' }) }),
  '504 Vercel': (r) => r.fulfill({ status: 504, contentType: 'text/html', body: '<h1>FUNCTION_INVOCATION_TIMEOUT</h1>' }),
  'réseau coupé': (r) => r.abort('failed'),
};

async function noEnglishLeak(page) {
  await expect(page.getByText(/Request failed|status code|Network Error/i)).toHaveCount(0);
}

for (const [name, outage] of Object.entries(OUTAGES)) {
  test(`2FA, ${name} → « service indisponible », jamais « Code incorrect »`, async ({ page }) => {
    await page.route('**/api/auth/login', (r) => r.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify({ requires_2fa: true, challenge: 'chal-e2e' }) }));
    await page.route('**/api/auth/login/2fa', outage);
    await page.goto('/login');
    await page.locator('input[type="email"]').first().fill('owner@example.fr');
    await page.locator('input[type="password"]').first().fill('Whatever-1A!');
    await page.locator('button[type="submit"]').first().click();
    await page.locator('input[autocomplete="one-time-code"]').fill('123456');
    await page.locator('input[autocomplete="one-time-code"]').press('Enter');
    await expect(page.getByText(SERVICE)).toBeVisible();
    await expect(page.getByText('Code incorrect.')).toHaveCount(0);
    await noEnglishLeak(page);
  });

  test(`mot de passe oublié, ${name} → « service indisponible », jamais « l'email est parti »`, async ({ page }) => {
    await page.route('**/api/auth/forgot-password', outage);
    await page.goto('/login');
    await page.getByRole('button', { name: 'Mot de passe oublié ?' }).click();
    await page.locator('input[placeholder="votre@email.com"]').last().fill('owner@example.fr');
    await page.getByRole('button', { name: 'Envoyer' }).click();
    await expect(page.getByText(SERVICE)).toBeVisible();
    await expect(page.getByText(/l'email est parti/)).toHaveCount(0);
    await noEnglishLeak(page);
  });

  test(`nouveau mot de passe, ${name} → « service indisponible »`, async ({ page }) => {
    await page.route('**/api/auth/reset-password', outage);
    await page.goto('/reinitialiser?token=e2e-token-1234567890');
    await page.locator('input[placeholder="Nouveau mot de passe"]').fill('Nouveau-Mot2passe!');
    await page.locator('input[placeholder="Confirmez le mot de passe"]').fill('Nouveau-Mot2passe!');
    await page.locator('button[type="submit"]').click();
    await expect(page.getByText(SERVICE)).toBeVisible();
    await noEnglishLeak(page);
  });

  test(`inscription, ${name} → « service indisponible »`, async ({ page }) => {
    await page.route('**/api/auth/check-email**', (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true }) }));
    await page.route('**/api/auth/register', outage);
    await page.goto('/register');
    await page.locator('input[autocomplete="family-name"]').fill('Martin');
    await page.locator('input[autocomplete="given-name"]').fill('Claire');
    await page.locator('input[type="tel"]').first().fill('0612345678');
    await page.locator('input[type="email"]').first().fill('claire.martin@example.fr');
    await page.locator('input[autocomplete="new-password"]').fill('Nouveau-Mot2passe!');
    await page.locator('input[type="checkbox"]').first().check();
    await page.locator('button[type="submit"]').first().click();
    await expect(page.getByText(SERVICE)).toBeVisible();
    await noEnglishLeak(page);
  });
}

test('vrais refus inchangés : mauvais code 2FA → « Code incorrect »', async ({ page }) => {
  await page.route('**/api/auth/login', (r) => r.fulfill({ status: 200, contentType: 'application/json',
    body: JSON.stringify({ requires_2fa: true, challenge: 'chal-e2e' }) }));
  await page.route('**/api/auth/login/2fa', (r) => r.fulfill({ status: 401, contentType: 'application/json',
    body: JSON.stringify({ detail: 'Code incorrect.' }) }));
  await page.goto('/login');
  await page.locator('input[type="email"]').first().fill('owner@example.fr');
  await page.locator('input[type="password"]').first().fill('Whatever-1A!');
  await page.locator('button[type="submit"]').first().click();
  await page.locator('input[autocomplete="one-time-code"]').fill('123456');
  await page.locator('input[autocomplete="one-time-code"]').press('Enter');
  await expect(page.getByText('Code incorrect.')).toBeVisible();
  await expect(page.getByText(SERVICE)).toHaveCount(0);
});

test('vrais refus inchangés : un lien expiré dit pourquoi, et un mot de passe oublié reste neutre', async ({ page }) => {
  await page.route('**/api/auth/reset-password', (r) => r.fulfill({ status: 400, contentType: 'application/json',
    body: JSON.stringify({ detail: 'Lien expiré ou déjà utilisé.' }) }));
  await page.goto('/reinitialiser?token=e2e-token-1234567890');
  await page.locator('input[placeholder="Nouveau mot de passe"]').fill('Nouveau-Mot2passe!');
  await page.locator('input[placeholder="Confirmez le mot de passe"]').fill('Nouveau-Mot2passe!');
  await page.locator('button[type="submit"]').click();
  await expect(page.getByText('Lien expiré ou déjà utilisé.')).toBeVisible();

  await page.route('**/api/auth/forgot-password', (r) => r.fulfill({ status: 200, contentType: 'application/json', body: '{"ok":true}' }));
  await page.goto('/login');
  await page.getByRole('button', { name: 'Mot de passe oublié ?' }).click();
  await page.locator('input[placeholder="votre@email.com"]').last().fill('inconnu@example.fr');
  await page.getByRole('button', { name: 'Envoyer' }).click();
  await expect(page.getByText(/l'email est parti/)).toBeVisible();
});
