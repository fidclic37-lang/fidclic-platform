/**
 * One idea, one truth (user, 2026-12-10): asked for a recommendation of the
 * page, FidClic IA says what the card says — the same clients, number of days
 * and estimate — and its button opens the message it showed. And Insights
 * speaks the shop's trade. Local server and demo data only.
 */
import { test, expect } from '@playwright/test';

const OWNER = { email: 'demo.owner@fidelitour.com', password: 'Owner!Demo2026' };   // local seed only
const SETTLE = { timeout: 30_000 };
test.use({ viewport: { width: 1536, height: 1000 } });

async function asOwner(page, request) {
  const login = await (await request.post('/api/auth/login', { data: OWNER })).json();
  const H = { Authorization: `Bearer ${login.access_token}` };
  const br = await (await request.get('/api/owner/branches', { headers: H })).json();
  const store = ((br && br.branches) || br || []).find((b) => b.status !== 'closed')?.id || '';
  await page.goto('/login');
  await page.evaluate(([t, s]) => {
    localStorage.setItem('fidelitour_access_token', t);
    if (s) localStorage.setItem('ft_selected_branch_v1', s);
    localStorage.setItem('fidclic:lang-chosen', '1');
    localStorage.setItem('fidelitour:lang', 'fr');
    try { sessionStorage.removeItem('ft_pick_store'); } catch (_e) { /* ignore */ }
  }, [login.access_token, store]);
  return { ...H, ...(store ? { 'X-FidClic-Store': store } : {}) };
}

const RULE_DAYS = 8;
const ASK = { relance_inactifs: 'Relancer mes clients inactifs', offre_jour: 'Augmenter mes ventes', proximite: 'Attirer les clients du quartier',
  seconde_visite: 'Attirer les nouveaux clients', anniversaires: 'Souhaiter les anniversaires', a_risque: 'Retenir mes clients à risque' };
const payload = (rules) => ({ rules: rules.map(({ id, key, name, icon, tone, conditions, description, enabled }) => ({
  id, key, name, icon, tone, conditions, description, enabled })) });
let restore = null;
test.afterEach(async () => { if (restore) { await restore(); restore = null; } });

test('the card and the chat say the same thing, the button opens it', async ({ page, request }) => {
  const H = await asOwner(page, request);
  // the demo shop's own « Client actif » rule, short enough for it to have inactive clients
  const saved = (await (await request.get('/api/owner/customer-rules', { headers: H })).json()).rules;
  // a real copy: the rules share their conditions, so changing one changed what is put back
  // (status-ladder then found « 0 – 8 jours », CI 2026-12-10)
  const rules = payload(JSON.parse(JSON.stringify(saved)));
  rules.rules.find((r) => r.key === 'actif').conditions[0].value = RULE_DAYS;
  expect((await request.put('/api/owner/customer-rules', { headers: H, data: rules })).ok()).toBeTruthy();
  restore = () => request.put('/api/owner/customer-rules', { headers: H, data: payload(saved) });
  const d = await (await request.get('/api/owner/copilot/page', { headers: H })).json();
  // any campaign idea of the page: which ones are there depends on what the other tests did before (CI 2026-12-10)
  const card = d.recommendations.all.find((r) => r.kind === 'campaign' && ASK[r.key]);
  expect(card, `an idea of the page among ${d.recommendations.all.map((r) => r.key)}`).toBeTruthy();
  if (card.key === 'relance_inactifs') expect(card.body).toContain(`plus de ${RULE_DAYS} jours`);
  await page.goto('/dashboard/ai-assistant');
  await page.getByPlaceholder('Posez votre question...').fill(ASK[card.key]);
  await page.getByRole('button', { name: 'Envoyer' }).click();
  const answer = page.getByTestId('chat-answer').last();
  await expect(answer).toContainText(card.body.slice(1), SETTLE);
  await expect(answer).toContainText(`${card.audience} client`);
  for (const m of card.metrics) await expect(answer).toContainText(m.label);
  await expect(answer.locator('li').filter({ hasText: 'Quand' })).toHaveCount(1);
  const step = (d.plan.steps || []).find((s) => s.key === card.key);
  if (step && ["Aujourd'hui", 'Demain'].includes(step.when)) await expect(answer).toContainText(step.when.toLowerCase());
  const said = (await answer.locator('li').filter({ hasText: 'Message' }).innerText()).match(/« (.*) »/s)[1];
  await answer.screenshot({ path: 'test-results/same-idea.png' });
  await page.getByRole('button', { name: card.cta.label }).last().click();
  await expect(page).toHaveURL(/campaigns/, SETTLE);
  const [title, message] = said.split(' — ');
  await expect.poll(async () => page.evaluate(() => [...document.querySelectorAll('input,textarea')].map((x) => x.value).join('\n') + document.body.innerText), SETTLE)
    .toContain(message.trim());
  expect(title.length).toBeGreaterThan(3);
});

test('Insights: a barber is never told to sell at the till', async ({ page, request }) => {
  const H = await asOwner(page, request);
  const before = (await (await request.get('/api/owner/etablissement', { headers: H })).json()).business;
  const put = (business) => request.put('/api/owner/etablissement', { headers: H, data: { business } });
  restore = () => put({ sector: before.sector || 'cafe', activity_key: before.activity_key || '' });
  expect((await put({ sector: 'salon', activity_key: 'barbier' })).ok()).toBeTruthy();
  const d = await (await request.get('/api/owner/insights/page', { headers: H })).json();
  expect(d.opportunities.all.find((o) => o.key === 'panier_moyen').body).toMatch(/avant|installant/i);
  await page.goto('/dashboard/insights');
  await expect(page.getByText('pour votre activité : Barbier')).toBeVisible(SETTLE);
  const more = page.getByRole('button', { name: /Voir toutes les opportunités/ });
  if (await more.isVisible()) await more.click();
  await expect(page.getByText(/caisse|encaiss/i).filter({ hasText: /propos/i })).toHaveCount(0);
  await page.screenshot({ path: 'test-results/barbier-insights.png' });
});
