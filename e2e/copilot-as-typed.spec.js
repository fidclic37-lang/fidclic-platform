/**
 * What the merchant types stays as typed (user, 2026-12-09, Royal Trim): the
 * app read in English, « tell me impact fidclic… » showed in the chat as
 * « …fidclic impact… » — the page translator took the merchant's own words
 * for French and translated them. A chat shows each message like any chat
 * does: as it was written. FidClic IA's French answers are still translated.
 *
 * Google's answer is played here (no network): it swaps the two words like
 * the real one did, and turns the French greeting into English. The chat's
 * answer is given here too (no language model locally). Local server only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const ASKED = 'tell me impact fidclic for me the last month';
test.use({ viewport: { width: 1536, height: 960 } });

async function fakeGoogle(page) {
  await page.route('https://translate.googleapis.com/**', async (route) => {
    const q = new URL(route.request().url()).searchParams.get('q') || '';
    const out = q.replace(/impact (QQ\w+|fidclic)/gi, '$1 impact')   // the brand goes out hidden as QQ…ZZ
      .replace(/Que souhaitez-vous faire aujourd'hui \?/g, 'What would you like to do today?')
      .replace(/Le mois dernier, (\S+) vous a rapporté 64 €\./g, 'Last month, $1 brought you €64.');
    await route.fulfill({ contentType: 'application/json', body: JSON.stringify([[[out, q]]]) });
  });
}

test('the merchant\'s message shows as typed, the answer is translated', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((x) => x.status !== 'closed')?.id || '';
  await request.put('/api/me/preferences', { headers: H, data: { language: 'en' } });
  await fakeGoogle(page);
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    localStorage.setItem('fidclic:lang-chosen', '1');
    localStorage.setItem('fidelitour:lang', 'en');
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);

  await page.route('**/api/owner/copilot/chat', (route) => {
    if (route.request().method() !== 'POST') return route.continue();
    return route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify({ reply: 'Le mois dernier, FidClic vous a rapporté 64 €.', actions: [], source: 'model',
                             sources: [{ label: 'Impact FidClic (le mois dernier)', to: '/dashboard/analytics' }] }),
    });
  });
  await page.goto('/dashboard/ai-assistant');
  await expect(page.getByText('What would you like to do today?')).toBeVisible({ timeout: 20_000 });   // translated page
  const box = page.getByPlaceholder(/Posez votre question|Ask your question/);
  await box.fill(ASKED);
  await box.press('Enter');

  const mine = page.getByTestId('chat-user-message').last();
  await expect(mine).toHaveText(ASKED, { timeout: 20_000 });
  await expect(page.getByText('Last month, FidClic brought you €64.')).toBeVisible();   // the answer, translated
  await page.waitForTimeout(2500);                          // every « translation » has come back
  await expect(mine).toHaveText(ASKED);
  expect(await mine.getAttribute('translate')).toBe('no');
  const swapped = await page.evaluate(() => {
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const out = []; let n;
    while ((n = w.nextNode())) if (/me fidclic impact/i.test(n.nodeValue)) out.push(n.nodeValue);
    return out;
  });
  expect(swapped).toEqual([]);
  await mine.screenshot({ path: 'test-results/copilot-as-typed.png' });
  expect(errors).toEqual([]);
});

// the demo owner reads the app in French again for the specs after this one
test.afterAll(async ({ request }) => {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  await request.put('/api/me/preferences', { headers: { Authorization: `Bearer ${login.access_token}` }, data: { language: 'fr' } });
});
