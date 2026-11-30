/**
 * A business made by the super admin for a test, the way « Ajouter un
 * commerce » makes it (features/admin_commerces.add_commerce): a sector of
 * the list, an address from the address search (offline list in e2e —
 * scripts/dev_local.py E2E_OFFLINE), the owner's names, e-mail and phone.
 * No password comes back: the owner gets « Créer mon mot de passe » by e-mail.
 */
import { expect } from '@playwright/test';

export async function addBusiness(request, H, { name, email, ...extra }) {
  const s = await request.get('/api/admin/commerces/address-search?q=Nationale&country=FR', { headers: H });
  expect(s.ok(), await s.text()).toBeTruthy();
  const token = (await s.json()).results[0].token;
  const made = await request.post('/api/admin/commerces', { headers: H, data: {
    name, sector: 'cafe', country: 'FR', address_token: token, owner_first_name: 'Test', owner_last_name: 'Owner',
    // a phone of its own: the CRM takes two businesses with one phone for the same one
    owner_email: email, owner_phone: `07${String(Date.now() + Math.floor(Math.random() * 1000)).slice(-8)}`, ...extra } });
  expect(made.ok(), await made.text()).toBeTruthy();
  return made.json();
}
