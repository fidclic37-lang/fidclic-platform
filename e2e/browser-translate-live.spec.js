// « 0 customerss » (user, 2026-12-09): Clients, read through Chrome's own
// « Translate this page ». The page said 0 clients while it listed 1 069, with
// a second « s » stuck to the word.
//
// Chrome's translator replaces each text by a <font> holding its translation,
// from its own isolated world (the page's patches never see it), and does not
// check that the text is still the one it read. Its exact steps were recorded
// with Google's translate script on the local demo (2026-12-09): every <font>
// put before its text, then the texts taken out. They are played here, with no
// network. Local server only (scripts/dev_local.py — demo data in memory).
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only

test.use({ viewport: { width: 1536, height: 1000 } });

async function asOwner(page, request) {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const br = await (await request.get('/api/owner/branches', { headers: { Authorization: `Bearer ${login.access_token}` } })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
}

// Chrome's translator, `late` ms after it read the text. `sel`: what it reads.
const TRANSLATOR = (sel, late) => `(() => {
  const roots = () => [...document.querySelectorAll(${JSON.stringify(sel)})];
  const word = (t) => t.replace(/ ?clients?/i, 'customers').replace('Contacter (', 'Contact ( ').replace(/^\\)$/, ' )');
  const inFont = (n) => { for (let p = n.parentNode; p; p = p.parentNode) if (p.nodeName === 'FONT') return true; return false; };
  const busy = new Set();
  const read = () => {
    const texts = [];
    for (const r of roots()) {
      const w = document.createTreeWalker(r, NodeFilter.SHOW_TEXT);
      let n; while ((n = w.nextNode())) if (n.nodeValue.trim() && !inFont(n) && !busy.has(n)) texts.push(n);
    }
    if (!texts.length) return;
    texts.forEach((t) => busy.add(t));
    const out = texts.map((t, i) => {
      const before = texts[i - 1];
      const plural = t.nodeValue === 's' && before && before.nextSibling === t && /client$/.test(before.nodeValue);
      return plural ? '' : word(t.nodeValue);
    });
    setTimeout(() => {
      const fonts = texts.map((t, i) => {
        busy.delete(t);
        if (!t.parentNode) return null;
        const f = document.createElement('font'); const g = document.createElement('font');
        t.parentNode.insertBefore(f, t); f.appendChild(g); g.appendChild(document.createTextNode(out[i]));
        return f;
      });
      texts.forEach((t, i) => { if (fonts[i] && t.parentNode) t.parentNode.removeChild(t); });
      window.__done = (window.__done || 0) + 1;
    }, ${late});
  };
  let timer;
  new MutationObserver((rs) => {
    if (rs.some((r) => [...r.addedNodes].some((n) => n.nodeName !== 'FONT' && !inFont(n)))) { clearTimeout(timer); timer = setTimeout(read, 50); }
  }).observe(document.documentElement, { childList: true, subtree: true });
  read();
})()`;

async function chromeTranslates(page, sel, late) {
  const cdp = await page.context().newCDPSession(page);
  const { frameTree } = await cdp.send('Page.getFrameTree');
  const { executionContextId } = await cdp.send('Page.createIsolatedWorld', { frameId: frameTree.frame.id, worldName: 'translate' });
  await cdp.send('Runtime.evaluate', { contextId: executionContextId, expression: TRANSLATOR(sel, late) });
}

// the list answers when the test says so
async function heldList(page, totals) {
  let go; let n = 0;
  const held = new Promise((r) => { go = r; });
  await page.route('**/clients/list**', async (route) => {
    const res = await route.fetch();
    const body = await res.json();
    const total = totals[Math.min(n, totals.length - 1)]; n += 1;
    await held;
    await route.fulfill({ response: res, json: { ...body, total } });
  });
  return () => go();
}

const HEAD = '#clients-list > header';
const count = (page) => page.getByTestId('clients-total');
const squeeze = (s) => s.replace(/[\s  ]+/g, '');

for (const [name, late, wait] of [['the translation is done before the list arrives', 100, 900], ['the list arrives while Chrome is translating', 1500, 500]]) {
  test(`Clients in English: ${name}`, async ({ page, request }) => {
    await asOwner(page, request);
    const go = await heldList(page, [1069]);
    await page.goto('/dashboard/customers');
    await expect(count(page)).toHaveText(/0 client/);
    await chromeTranslates(page, HEAD, late);
    await page.waitForTimeout(wait);
    go();
    await expect.poll(async () => squeeze(await count(page).innerText()), { timeout: 12000 }).toBe('1069customers');
    await page.waitForTimeout(2500);                          // and it stays so
    expect(squeeze(await count(page).innerText())).toBe('1069customers');
    expect(squeeze(await page.getByRole('button', { name: /Contact/ }).first().innerText())).toMatch(/\(1069\)$/);
  });
}

test('the figure follows each filter: 1 069, then 1, then 62 — never « customerss »', async ({ page, request }) => {
  await asOwner(page, request);
  const go = await heldList(page, [1069, 1, 62]);
  go();
  await page.goto('/dashboard/customers');
  await expect(count(page)).toHaveText(/1\D?069 clients/);
  await chromeTranslates(page, HEAD, 100);
  await expect.poll(async () => squeeze(await count(page).innerText())).toBe('1069customers');
  const search = page.getByPlaceholder(/Rechercher un client \(/);
  for (const [q, n] of [['a', 1], ['ab', 62]]) {
    await search.fill(q);
    await expect.poll(async () => squeeze(await count(page).innerText()), { timeout: 12000 }).toBe(`${n}customers`);
  }
});

test('any plural of the app: a text written as « {n} client{s} » stays one sentence', async ({ page }) => {
  // The page's own rule (src/main.jsx), without React: what React does to the
  // three texts of a sentence, as it does it.
  await page.goto('/login');
  const set = (n) => page.evaluate((v) => {
    const el = window.__sentence;
    el.num.nodeValue = String(v);
    if (v > 1 && !el.s) { el.s = document.createTextNode('s'); el.box.appendChild(el.s); }
    if (v <= 1 && el.s) { el.box.removeChild(el.s); el.s = null; }
  }, n);
  await page.evaluate(() => {
    const box = document.createElement('p'); box.id = 'plural';
    const num = document.createTextNode('0');
    box.appendChild(num); box.appendChild(document.createTextNode(' client'));
    document.body.appendChild(box);
    window.__sentence = { box, num, s: null };
  });
  const text = async () => squeeze(await page.locator('#plural').innerText());
  await chromeTranslates(page, '#plural', 60);
  await expect.poll(text).toBe('0customers');
  for (const n of [5, 1, 12, 13, 0, 2]) {
    await set(n);
    await expect.poll(text).toBe(`${n}customers`);
    await page.waitForTimeout(400);
    expect(await text()).toBe(`${n}customers`);
  }
});
