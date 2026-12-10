// Zelty's bridge and the page's decisions (lib/zeltyTill.js).
// Run: node --test src/lib/zeltyTill.test.js
import test from 'node:test';
import assert from 'node:assert/strict';
import { makeBridge, readOrder, cardOnOrder, nextStep, euros } from './zeltyTill.js';

const order = (o = {}) => ({ id: 77, restaurant_id: 119, customer: null, price: { final_amount_inc_tax: 2500, discounts: [] }, items: [{ id: 1 }], ...o });

// a till that answers like Zelty's documentation says
function till({ order: o = order(), silent = [], refuse = {} } = {}) {
  const win = { sent: [], webkit: { messageHandlers: {} } };
  win.webkit.messageHandlers.zeltyLoyaltyHandler = { postMessage: (m) => {
    win.sent.push(m);
    if (silent.includes(m.event)) return;
    setTimeout(() => {
      const status = refuse[m.event] || 'ok';
      if (m.event === 'get_order' && status === 'ok') win.zeltySetOrder(1, o);
      win.zeltyHandleFunction({ event: m.event, status });
    }, 1);
  } };
  return win;
}

test('outside Zelty: no bridge', () => {
  assert.equal(makeBridge({}).ready(), false);
  assert.equal(makeBridge({ webkit: { messageHandlers: {} } }).ready(), false);
});
test('reads the order: callbacks on window before the first message, version 1', async () => {
  const w = till(); const b = makeBridge(w);
  assert.equal(typeof w.zeltySetOrder, 'function');
  assert.equal((await b.order()).id, 77);
  assert.deepEqual(w.sent[0], { event: 'get_order', version: 1 });
});
test('an action resolves on ok, with its data', async () => {
  const w = till(); const b = makeBridge(w);
  await b.act('global_discount', { amount: 1000 });
  assert.deepEqual(w.sent[0], { event: 'global_discount', version: 1, data: { amount: 1000 } });
});
test('an action refused by the till says why', async () => {
  const b = makeBridge(till({ refuse: { global_discount: 'not_available_with_sub_bill' } }));
  await assert.rejects(b.act('global_discount', { amount: 1 }), (e) => e.code === 'not_available_with_sub_bill');
});
test('no answer → timeout, never sent again by itself', async () => {
  const w = till({ silent: ['global_discount'] }); const b = makeBridge(w, 20);
  await assert.rejects(b.act('global_discount', { amount: 1 }), (e) => e.code === 'timeout');
  assert.equal(w.sent.length, 1);
});
test('one action at a time: the second waits for the first', async () => {
  const w = till(); const b = makeBridge(w);
  const a = b.act('add_customer', { customer_id: 1 }); const c = b.act('global_discount', { amount: 1 });
  await Promise.resolve();
  assert.equal(w.sent.length, 1);
  await Promise.all([a, c]);
  assert.deepEqual(w.sent.map((m) => m.event), ['add_customer', 'global_discount']);
});
test('a late answer to another event is not taken for this one', async () => {
  const w = till({ silent: ['global_discount'] }); const b = makeBridge(w, 30);
  const p = b.act('global_discount', { amount: 1 });
  setTimeout(() => w.zeltyHandleFunction({ event: 'add_customer', status: 'ok' }), 2);
  await assert.rejects(p, (e) => e.code === 'timeout');
});
test('garbage from the till does not break the page', () => {
  const w = till(); makeBridge(w);
  for (const v of [undefined, null, 'x', 5, {}]) { w.zeltyHandleFunction(v); w.zeltySetOrder(1, v); }
});

test('readOrder keeps what is needed', () => {
  assert.deepEqual(readOrder(order()), { id: 77, restaurant: 119, total: 2500, discounted: false, split: false, empty: false, card: null });
});
test('readOrder: no order, no number yet, no items', () => {
  for (const o of [null, undefined, {}, order({ id: null }), order({ id: -4 }), order({ id: 0 })]) assert.equal(readOrder(o), null);
  assert.equal(readOrder(order({ items: [] })).empty, true);
});
test('readOrder: a discount, a split bill', () => {
  assert.equal(readOrder(order({ price: { final_amount_inc_tax: 900, discounts: [{ amount: 100 }] } })).discounted, true);
  assert.equal(readOrder(order({ sub_bill: { items: [] } })).split, true);
});
test('the card already on the order', () => {
  assert.equal(cardOnOrder({ remote_id: 'FT-AAA111' }), 'FT-AAA111');
  assert.equal(cardOnOrder({ remote_id: 'ft-aaa111 ' }), 'FT-AAA111');
  for (const c of [null, {}, { remote_id: null }, { remote_id: 'fidclic-supprime-9' }, { remote_id: '123' }]) assert.equal(cardOnOrder(c), null);
});
test('what to do with the reward', () => {
  const o = readOrder(order()); const d = { ...o, discounted: true };
  assert.equal(nextStep({ state: 'ready', cents: 1000 }, o), 'apply');
  assert.equal(nextStep({ state: 'ready', cents: 1000 }, d), 'ask');          // a discount is already there: never replaced in silence
  assert.equal(nextStep({ state: 'ready', cents: 0 }, o), 'show');
  assert.equal(nextStep({ state: 'applied', cents: 1000 }, d), 'show');
  assert.equal(nextStep({ state: 'applied', cents: 1000 }, o), 'apply');      // noted, but the discount is not on the order
  for (const state of ['none', 'kept', 'held', 'manual']) assert.equal(nextStep({ state }, o), 'show');
});
test('euros, the French way', () => {
  assert.equal(euros(1000), '10 €'); assert.equal(euros(1050), '10,50 €'); assert.equal(euros(0), '0 €'); assert.equal(euros(5), '0,05 €');
});
