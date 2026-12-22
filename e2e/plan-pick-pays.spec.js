/**
 * A plan is chosen, then paid — never switched for free (audit 2026-12-21:
 * the trial banner's « Choisir » turned any shop VIP without paying).
 * The banner's plan button opens the payment; without Stripe (local) it says
 * « écrivez-nous » and the plan stays. The server's half (the free switch is
 * refused on Vercel) is api/tests/test_security_critical.py.
 * Local server and the demo shop only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const TRIAL = {
  is_in_trial: true, is_expired: false, subscription_status: 'trialing',
  days_left: 25, hours_left: 600, trial_ends_at: '2026-11-10T12:00:00+00:00',
  trial_duration_days: 30, reminder_window: false, reminder_days_before: 1,
  plan: 'silver', plan_price: 33, banner_hidden: false,
  available_plans: [
    { plan: 'silver', label: 'Starter', price: 33, max_customers: 1000, ai_queries_per_day: 0 },
    { plan: 'vip', label: 'Pro IA', price: 108, max_customers: 6000, ai_queries_per_day: 50 },
  ],
};

test.use({ viewport: { width: 1536, height: 960 } });

async function openPicker(page, request) {
  await page.route('**/api/owner/trial-status', (r) => r.fulfill({ contentType: 'application/json', body: JSON.stringify(TRIAL) }));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  await page.goto('/login');
  await page.evaluate((t) => {
    localStorage.setItem('fidelitour_access_token', t);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, login.access_token);
  await page.goto('/dashboard');
  await page.getByRole('button', { name: 'Voir les offres' }).first().click({ timeout: 20000 });
  return login.access_token;
}

test('without online payment: « écrivez-nous », and the plan does not change', async ({ page, request }) => {
  const free = [];
  page.on('request', (r) => { if (r.url().includes('/api/owner/upgrade-plan')) free.push(r.url()); });
  const token = await openPicker(page, request);
  const before = await (await request.get('/api/owner/tenant', { headers: { Authorization: `Bearer ${token}` } })).json();

  await page.getByRole('button', { name: 'Choisir Pro IA' }).click();
  await expect(page.getByTestId('plan-notice')).toContainText('écrivez-nous depuis « Support »', { timeout: 15000 });

  expect(free, 'the free switch is never called').toHaveLength(0);
  const after = await (await request.get('/api/owner/tenant', { headers: { Authorization: `Bearer ${token}` } })).json();
  expect(after.plan, 'the plan stays').toBe(before.plan);
  expect(after.subscription_status).toBe(before.subscription_status);
});

test('with online payment: the button opens the payment page', async ({ page, request }) => {
  const asked = [];
  await page.route('**/api/billing/checkout', (r) => {
    asked.push(r.request().postDataJSON());
    return r.fulfill({ contentType: 'application/json', body: JSON.stringify({ url: '/dashboard/parametres/abonnement?billing=success' }) });
  });
  await openPicker(page, request);
  await page.getByRole('button', { name: 'Choisir Pro IA' }).click();
  await expect(page).toHaveURL(/billing=success/, { timeout: 15000 });
  expect(asked).toHaveLength(1);
  expect(asked[0].plan).toBe('vip');
});
