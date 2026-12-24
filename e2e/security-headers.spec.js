/**
 * The pages' security rules (audit 2026-12-21, user 2026-12-23 « charon abhi
 * on »): every page carries nosniff, SAMEORIGIN, HSTS and an ENFORCING CSP,
 * and the pages people use every day open without the browser blocking
 * anything — the login, a shop's signup, a client's card, the dashboard, the
 * campaigns, the scan page, and the poster printed from « Lien d'inscription ».
 * The local server sends the same headers as vercel.json (scripts/dev_local.py).
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only

test.use({ viewport: { width: 1536, height: 960 } });

function watch(page) {
  const blocked = [];
  page.on('console', (m) => {
    const t = m.text();
    if (/Content Security Policy|Refused to (load|execute|apply|connect|frame)/i.test(t)) blocked.push(t.slice(0, 300));
  });
  return blocked;
}

async function asOwner(page, request) {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
  }, [login.access_token, store]);
}

test('every page carries the four rules', async ({ request }) => {
  for (const path of ['/', '/login', '/join/cafe-lumiere', '/dashboard']) {
    const r = await request.get(path);
    const h = r.headers();
    expect(h['x-content-type-options'], path).toBe('nosniff');
    expect(h['x-frame-options'], path).toBe('SAMEORIGIN');
    expect(h['strict-transport-security'] || '', path).toContain('max-age=');
    const csp = h['content-security-policy'] || '';
    expect(csp, path).toContain("default-src 'self'");
    expect(csp, path).toContain("frame-ancestors 'self'");
    expect(csp.split('script-src')[1].split(';')[0], path).not.toContain("'unsafe-inline'");
  }
  const api = (await request.get('/api/health')).headers();
  expect(api['x-content-type-options']).toBe('nosniff');
  expect(api['content-security-policy'] || '').toContain("default-src 'none'");
});

test('login, signup and a client card open with nothing blocked', async ({ page, request }) => {
  const blocked = watch(page);
  await page.goto('/login');
  await expect(page.locator('input[type="password"]').first()).toBeVisible();
  await page.goto('/join/cafe-lumiere');
  await expect(page.getByLabel('Nom complet')).toBeVisible();
  const pub = await (await request.get('/api/join/cafe-lumiere/page')).json();
  const slug = (pub.stores || [])[0]?.slug;
  const made = await (await request.post('/api/join/cafe-lumiere', { data: {
    name: `Csp Test ${Date.now() % 100000}`, phone: `07${String(Date.now()).slice(-8)}`, postal_code: '37000',
    birthday: '03/04/1992', consent: true, ...(slug ? { store: slug } : {}) } })).json();
  expect(made.barcode_id, JSON.stringify(made).slice(0, 200)).toBeTruthy();
  await page.goto(`/card/${made.barcode_id}?k=${made.card_key}`);
  await page.waitForFunction(() => window.__fcCardOk === true, null, { timeout: 20_000 });
  await page.waitForTimeout(800);
  expect(blocked, blocked.join('\n')).toEqual([]);
});

test('the dashboard, campaigns and scan pages open with nothing blocked', async ({ page, request }) => {
  const blocked = watch(page);
  await asOwner(page, request);
  for (const path of ['/dashboard', '/dashboard/campaigns', '/dashboard/scan', '/dashboard/customers']) {
    await page.goto(path);
    await page.waitForLoadState('networkidle');
  }
  expect(blocked, blocked.join('\n')).toEqual([]);
});

test('a page another site frames is refused', async ({ page, baseURL }) => {
  // a page of ANOTHER origin framing ours: the browser must refuse to show it
  await page.route('http://other.example/frame', (r) => r.fulfill({ contentType: 'text/html',
    body: `<iframe id="f" src="${baseURL}/login"></iframe>` }));
  const blocked = [];
  page.on('console', (m) => { if (/frame-ancestors|X-Frame-Options|Refused to (display|frame)/i.test(m.text())) blocked.push(m.text()); });
  await page.goto('http://other.example/frame');
  await page.waitForTimeout(1500);
  const inner = page.frames().find((f) => f !== page.mainFrame());
  const shown = inner ? await inner.locator('input[type="password"]').count().catch(() => 0) : 0;
  expect(shown, 'our login never shows inside another site').toBe(0);
});

test('« Imprimer le QR code » still opens the poster and prints it, nothing blocked', async ({ page, request }) => {
  const blocked = watch(page);
  await asOwner(page, request);
  await page.goto('/dashboard/parametres/lien-inscription');
  const btn = page.getByRole('button', { name: /Imprimer le QR code/ });
  await expect(btn).toBeVisible({ timeout: 20_000 });
  await page.waitForTimeout(500);                         // the QR picture is drawn
  const popupP = page.waitForEvent('popup');
  await btn.click();
  const pop = await popupP;
  const popBlocked = watch(pop);
  await pop.evaluate(() => { window.__printed = 0; window.print = () => { window.__printed += 1; }; });
  await expect(pop.locator('.q img')).toBeVisible();
  await expect.poll(() => pop.evaluate(() => window.__printed || 0), { timeout: 5000 }).toBeGreaterThan(0);
  expect([...blocked, ...popBlocked], [...blocked, ...popBlocked].join('\n')).toEqual([]);
});
