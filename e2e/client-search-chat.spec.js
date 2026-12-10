/**
 * The search of the Clients page finds any word of a client's details, and
 * FidClic IA's answers are readable and follow the page's language with their
 * question (user, 2026-12-10). Local server and demo data only; the model's
 * answer and Google's are played here.
 */
import { test, expect } from '@playwright/test';
import { blocks, inline, looksFrench } from '../src/lib/chatText.js';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const SETTLE = { timeout: 30_000 };

test.describe('chatText', () => {
  test('lines become a list, stars become bold', () => {
    expect(blocks('**874 clients** ont Apple Wallet.\n\nLes 195 autres :\n- Google Wallet : 163\n- Jamais ajoutée : 25\n\nVoilà.')).toEqual([
      { type: 'p', text: '**874 clients** ont Apple Wallet.' }, { type: 'p', text: 'Les 195 autres :' },
      { type: 'list', ordered: false, items: ['Google Wallet : 163', 'Jamais ajoutée : 25'] }, { type: 'p', text: 'Voilà.' }]);
    expect(blocks('1. Un\n2. Deux')[0]).toEqual({ type: 'list', ordered: true, items: ['Un', 'Deux'] });
    expect(blocks('Idées : • **Quoi :** A • **Qui :** B')).toEqual([{ type: 'p', text: 'Idées :' }, { type: 'list', ordered: false, items: ['**Quoi :** A', '**Qui :** B'] }]);
    expect(blocks('-5 % hier\n**gras** au début')).toEqual([{ type: 'p', text: '-5 % hier' }, { type: 'p', text: '**gras** au début' }]);
    expect(blocks('')).toEqual([]);
    expect(blocks(undefined)).toEqual([]);
  });
  test('inline: bold, the shop\'s names, no star left, no markup', () => {
    expect(inline('À **ROYAL TRIM LIBERTÉ**, 3', ['royal trim liberté'])).toEqual([{ text: 'À ' }, { text: 'ROYAL TRIM LIBERTÉ', bold: true, name: true }, { text: ', 3' }]);
    expect(inline('un ** seul')).toEqual([{ text: 'un  seul' }]);
    expect(inline('FidClics', ['fidclic'])).toEqual([{ text: 'FidClics' }]);
    expect(inline('<b>x</b>')).toEqual([{ text: '<b>x</b>' }]);
  });
  test('a French question is French, what is typed in English stays', () => {
    for (const q of ['Combien ont la carte dans Apple Wallet ?', 'Mes campagnes du mois dernier ?', 'Mes automatisations, lesquelles marchent ?',
      'Quels produits font revenir les clients ?', 'Augmenter mes ventes ce week-end', 'Relancer mes clients inactifs',
      'Faire revenir les nouveaux clients', 'Analyser mes derniers résultats', 'Proposer une offre anniversaire', 'chiffre d\'affaires hier']) expect(looksFrench(q), q).toBe(true);
    for (const q of ['tell me impact fidclic for me the last month', 'impact fidclic', 'how did u count 28 visits ?', 'birthdays in the next 7 days',
      'mera CA kitna hai', 'ok', '', '123']) expect(looksFrench(q), q).toBe(false);
  });
});

async function asOwner(page, request, lang = 'fr') {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  await request.put('/api/me/preferences', { headers: H, data: { language: lang } });
  await page.goto('/login');
  await page.evaluate(([t, s, l]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    localStorage.setItem('fidclic:lang-chosen', '1');
    localStorage.setItem('fidelitour:lang', l);
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store, lang]);
  return { ...H, ...(store ? { 'X-FidClic-Store': store } : {}) };
}
test.use({ viewport: { width: 1536, height: 1000 } });

test.describe('Clients › la recherche', () => {
  const box = (page) => page.getByRole('textbox', { name: 'Rechercher un client' });
  const total = (page) => page.getByTestId('clients-total');
  const starts = (n) => new RegExp(`^${n.toLocaleString('fr-FR')}\\s+client`);

  test('a word of their details filters the list, the page says how it read it', async ({ page, request }) => {
    const H = await asOwner(page, request);
    const all = async (q) => (await (await request.get(`/api/owner/clients/list?${q}`, { headers: H })).json());
    const site = await all('source=website');
    const every = await all('');
    expect(every.total).toBeGreaterThan(site.total);
    await page.goto('/dashboard/customers');
    await expect(total(page)).toHaveText(starts(every.total), SETTLE);
    await box(page).fill('Site web');
    await expect(total(page)).toHaveText(starts(site.total), SETTLE);
    await expect(page.getByTestId('search-read')).toContainText('Source : Site web');
    await box(page).fill('jamais ajoutée');
    await expect(page.getByTestId('search-read')).toContainText('jamais ajoutée au Wallet', SETTLE);
    const never = await all(`search=${encodeURIComponent('jamais ajoutée')}`);
    await expect(total(page)).toHaveText(starts(never.total));
    await page.screenshot({ path: 'test-results/client-search.png' });
    // a name is a name
    const name = every.rows[0].name;
    await box(page).fill(name);
    await expect(page.getByRole('button', { name, exact: true }).first()).toBeVisible(SETTLE);
    await expect(page.getByTestId('search-read')).toHaveCount(0);
    await box(page).fill('');
    await expect(total(page)).toHaveText(starts(every.total), SETTLE);
  });

  test('what is searched is what is contacted', async ({ page, request }) => {
    const H = await asOwner(page, request);
    const ids = await (await request.get('/api/owner/clients/ids?search=Instagram', { headers: H })).json();
    await page.goto('/dashboard/customers?q=Instagram');
    await expect(total(page)).toHaveText(starts(ids.total), SETTLE);
    await expect(page.getByTestId('search-read')).toContainText('Instagram');
  });
});

test.describe('FidClic IA › le chat', () => {
  const ANSWER = 'À ROYAL TRIM LIBERTÉ, **874 clients** ont leur carte dans Apple Wallet.\n\nLes 195 autres clients :\n- Google Wallet (Android) : 163\n- Carte jamais ajoutée : 25\n- <img src=x onerror="window.__xss=1">\n\nRetrouvez-les sur la page Clients.';
  const open = async (page) => {
    await page.route('**/api/owner/copilot/chat', (route) => (route.request().method() !== 'POST' ? route.continue() : route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify({ reply: ANSWER, actions: [], source: 'model', sources: [
        { label: 'Comment c\'est calculé', to: '/dashboard/aide/calculs?c=a' }, { label: 'Comment c\'est calculé', to: '/dashboard/aide/calculs?c=b' }] }),
    })));
    await page.goto('/dashboard/ai-assistant');
  };
  const say = async (page, text) => {
    const input = page.locator('form input[maxlength="500"]');
    await input.fill(text);
    await input.press('Enter');
    await expect(page.getByTestId('chat-user-message').last()).toBeVisible(SETTLE);
  };

  test('an answer is a sentence and a list; the French question is left to the translator', async ({ page, request }) => {
    await asOwner(page, request);
    await open(page);
    await say(page, 'Combien ont la carte dans Apple Wallet ?');
    const answer = page.getByTestId('chat-answer').last();
    await expect(answer.locator('li')).toHaveCount(3, SETTLE);
    await expect(answer.locator('strong').first()).toHaveText('874 clients');
    expect(await answer.innerText()).not.toContain('**');
    await expect(answer.locator('img')).toHaveCount(0);
    expect(await page.evaluate(() => window.__xss)).toBeUndefined();
    const mine = page.getByTestId('chat-user-message').last();
    expect(await mine.getAttribute('translate')).toBeNull();
    expect(await mine.getAttribute('class')).not.toContain('notranslate');
    await expect(page.getByTestId('chat-sources').last().getByRole('link')).toHaveCount(1);
    await answer.screenshot({ path: 'test-results/chat-answer.png' });
    await say(page, 'tell me impact fidclic for me the last month');
    await expect(page.getByTestId('chat-user-message').last()).toHaveAttribute('translate', 'no');
  });

  test('read in English: the French question and each line are translated', async ({ page, request }) => {
    await page.route('https://translate.googleapis.com/**', async (route) => {
      const q = new URL(route.request().url()).searchParams.get('q') || '';
      const out = q.replace('Combien ont la carte dans Apple Wallet ?', 'How many have the card in Apple Wallet?')
        .replace('Carte jamais ajoutée : 25', 'Card never added: 25');
      await route.fulfill({ contentType: 'application/json', body: JSON.stringify([[[out, q]]]) });
    });
    await asOwner(page, request, 'en');
    await open(page);
    await say(page, 'Combien ont la carte dans Apple Wallet ?');
    await expect(page.getByTestId('chat-user-message').last()).toHaveText('How many have the card in Apple Wallet?', SETTLE);
    await expect(page.getByTestId('chat-answer').last().locator('li').nth(1)).toHaveText('Card never added: 25', SETTLE);
    expect(await page.getByTestId('chat-answer').last().innerText()).not.toContain('**');
  });
});

test.afterAll(async ({ request }) => {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  await request.put('/api/me/preferences', { headers: { Authorization: `Bearer ${login.access_token}` }, data: { language: 'fr' } });
});
