/**
 * Anniversaires « du … au … » (user, 2026-12-10): the dates of the main filters
 * choose the birthdays; without a date, the month's; FidClic IA's link opens
 * the days its answer was about. Local server and demo data only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const SETTLE = { timeout: 30_000 };
const day = (n) => { const d = new Date(); d.setDate(d.getDate() + n); return d.toLocaleDateString('sv-SE'); };

async function asOwner(page, request) {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  return { ...H, ...(store ? { 'X-FidClic-Store': store } : {}) };
}

// three clients: a birthday today, one in six days, one in seven
async function withBirthdays(request, SH) {
  const list = await (await request.get('/api/owner/clients/list?per_page=3', { headers: SH })).json();
  const at = [0, 6, 7];
  for (const [i, r] of list.rows.entries()) {
    const f = await (await request.get(`/api/owner/clients/${r.id}/fiche`, { headers: SH })).json();
    const put = await request.put(`/api/owner/clients/${r.id}/fiche`, { headers: SH, data: { name: f.name || r.name, birthday: day(at[i]).slice(5) } });
    expect(put.ok(), await put.text()).toBeTruthy();
  }
  const count = async (q) => (await (await request.get(`/api/owner/clients/list?segment=birthday${q}`, { headers: SH })).json()).total;
  return { week: await count(`&birthday_from=${day(0)}&birthday_to=${day(6)}`), today: await count(`&birthday_from=${day(0)}`),
    eight: await count(`&birthday_from=${day(0)}&birthday_to=${day(7)}`), month: await count('') };
}

const total = (page) => page.getByTestId('clients-total');
const starts = (n) => new RegExp(`^${n}\\b`);
const segment = async (page, name, on = true) => {
  await page.getByRole('button', { name: 'Segment', exact: true }).click();
  await page.getByRole('group', { name: 'Choix — Segment' }).getByRole('checkbox', { name }).setChecked(on);
  await page.getByRole('button', { name: 'Segment', exact: true }).click();
};

test.use({ viewport: { width: 1536, height: 1000 } });

test('dates first, then « Anniversaires »: the birthdays of those days', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const SH = await asOwner(page, request);
  const n = await withBirthdays(request, SH);
  expect(n.eight).toBeGreaterThan(n.week);
  expect(n.week).toBeGreaterThan(n.today);
  await page.goto('/dashboard/customers');
  await page.getByLabel('Ventes du … au … — du').fill(day(0));
  await page.getByLabel('Ventes du … au … — au').fill(day(7));
  await segment(page, 'Anniversaires');
  await expect(total(page)).toHaveText(starts(n.eight), SETTLE);
  await expect(page.getByLabel('Anniversaires du … au … — du')).toHaveValue(day(0));
  await expect(page.getByLabel('Anniversaires du … au … — au')).toHaveValue(day(7));
  await expect(page.getByTestId('period-strip')).toHaveCount(0);          // not sales any more
  await expect(page.getByRole('columnheader', { name: 'Anniversaire', exact: true })).toBeVisible();

  // the ready-made days
  await page.getByRole('button', { name: '7 prochains jours' }).click();
  await expect(total(page)).toHaveText(starts(n.week), SETTLE);
  await expect(page.getByLabel('Trier par').locator('option:checked')).toHaveText("Date d'anniversaire");
  await page.getByRole('button', { name: "Aujourd'hui", exact: true }).click();
  await expect(total(page)).toHaveText(starts(n.today), SETTLE);
  await page.getByRole('button', { name: 'Ce mois-ci', exact: true }).click();
  await expect(total(page)).toHaveText(starts(n.month), SETTLE);
  expect(errors).toEqual([]);
});

test('no date: the month; leaving the segment leaves the dates too', async ({ page, request }) => {
  const SH = await asOwner(page, request);
  const n = await withBirthdays(request, SH);
  await page.goto('/dashboard/customers');
  await expect(total(page)).toHaveText(/^[1-9]/, SETTLE);
  const all = await total(page).textContent();
  await segment(page, 'Anniversaires');
  await expect(total(page)).toHaveText(starts(n.month), SETTLE);
  await page.getByRole('button', { name: '7 prochains jours' }).click();
  await expect(total(page)).toHaveText(starts(n.week), SETTLE);
  // the chip says « du mois »: it is the month, whatever the dates were
  await page.getByRole('button', { name: /Anniversaires du mois/ }).first().click();
  await expect(total(page)).toHaveText(starts(n.month), SETTLE);
  await page.getByRole('button', { name: '7 prochains jours' }).click();
  await segment(page, 'Anniversaires', false);
  await expect(total(page)).toHaveText(all, SETTLE);
  await expect(page.getByLabel('Ventes du … au … — du')).toHaveValue('');
});

test('« Contacter (N) » writes to the clients on the list, not to the month', async ({ page, request }) => {
  const SH = await asOwner(page, request);
  await withBirthdays(request, SH);
  await page.goto('/dashboard/customers');
  await segment(page, 'Anniversaires');
  await page.getByRole('button', { name: "Aujourd'hui", exact: true }).click();
  await expect(page.getByRole('button', { name: /^Contacter \(/ })).toBeVisible(SETTLE);
  const asked = page.waitForRequest((r) => r.url().includes('/clients/ids'));
  await page.getByRole('button', { name: /^Contacter \(/ }).click();
  expect((await asked).url()).toContain(`birthday_from=${day(0)}`);
});

test('… and neither for « Ventes du … au … »', async ({ page, request }) => {
  await asOwner(page, request);
  let asked = '';
  await page.route('**/api/owner/clients/ids*', (r) => { asked = r.request().url(); r.fulfill({ json: { ids: [], total: 0 } }); });
  await page.goto(`/dashboard/customers`);
  await page.getByRole('button', { name: '30 derniers jours', exact: true }).click();
  await expect(page.getByTestId('period-strip')).toBeVisible(SETTLE);
  await page.route('**/api/owner/clients/list*', (r) => r.fulfill({ json: { rows: [], total: 3, pages: 1, page: 1, per_page: 10 } }));
  await page.getByPlaceholder('Rechercher un client (nom, email, téléphone…)').fill('a');
  await expect(total(page)).toHaveText(/^3/, SETTLE);
  await page.getByRole('button', { name: /^Contacter \(/ }).click();
  await expect.poll(() => asked).toContain(`sales_from=${day(-29)}`);
});

test("FidClic IA's link opens its days, and a reload keeps them", async ({ page, request }) => {
  const SH = await asOwner(page, request);
  const n = await withBirthdays(request, SH);
  await page.goto(`/dashboard/customers?segment=birthday&birthday_from=${day(0)}&birthday_to=${day(6)}`);
  await expect(total(page)).toHaveText(starts(n.week), SETTLE);
  await expect(page.getByLabel('Anniversaires du … au … — au')).toHaveValue(day(6));
  await expect(page.getByTestId('clients-total')).toBeInViewport(SETTLE);
  await page.reload();
  await expect(total(page)).toHaveText(starts(n.week), SETTLE);
  // the owner changes the days: theirs win, the address lets go
  await page.getByRole('button', { name: "Aujourd'hui", exact: true }).click();
  await expect(total(page)).toHaveText(starts(n.today), SETTLE);
  await expect(page).not.toHaveURL(/birthday_from/);
  // dates that mean nothing in an address: the month, no crash
  await page.goto('/dashboard/customers?segment=birthday&birthday_from=%3Cscript%3E&birthday_to=x');
  await expect(total(page)).toHaveText(starts(n.month), SETTLE);
});

test('saved, then opened again: the same days', async ({ page, request }) => {
  const SH = await asOwner(page, request);
  const n = await withBirthdays(request, SH);
  const name = `Semaine ${Date.now() % 100000}`;
  await page.goto('/dashboard/customers');
  await segment(page, 'Anniversaires');
  await page.getByRole('button', { name: '7 prochains jours' }).click();
  await expect(total(page)).toHaveText(starts(n.week), SETTLE);
  await page.getByRole('button', { name: 'Enregistrer ce filtre' }).click();
  await page.getByPlaceholder('Nom du segment').fill(name);
  await page.getByRole('button', { name: 'Enregistrer ce filtre' }).click();
  await page.reload();
  await page.getByRole('button', { name, exact: true }).click();
  await expect(total(page)).toHaveText(starts(n.week), SETTLE);
  await expect(page.getByLabel('Anniversaires du … au … — du')).toHaveValue(day(0));
});
