/* FidClic inside the Zelty till (pages/ZeltyTillPage.jsx): Zelty's Loyalty SDK
   bridge, and what the page decides from the order it reads.
   docs.zelty.fr › Loyalty SDK, read 2026-12-10: messages go out through
   window.webkit.messageHandlers.zeltyLoyaltyHandler; statuses come back on
   window.zeltyHandleFunction, the order on window.zeltySetOrder. Answers carry
   no request number, so one action at a time; a missing answer is never sent
   again by itself (the till may have done it). Amounts are cents. */

const fail = (code) => Object.assign(new Error(code), { code });

export function makeBridge(win, wait = 6000) {
  const handler = () => win.webkit?.messageHandlers?.zeltyLoyaltyHandler || null;
  let pending = null;                       // { event, done, no }
  let queue = Promise.resolve();
  const settle = (how, value) => { const p = pending; pending = null; p?.[how](value); };

  win.zeltyHandleFunction = (r) => {
    if (!pending || !r || r.event !== pending.event) return;
    if (r.status !== 'ok') settle('no', fail(String(r.status || 'error')));
    else if (pending.event !== 'get_order') settle('done');      // the order itself comes by zeltySetOrder
  };
  win.zeltySetOrder = (_version, order) => { if (pending?.event === 'get_order') settle('done', order); };

  const send = (event, data) => new Promise((done, no) => {
    const h = handler();
    if (!h) { no(fail('no_bridge')); return; }
    const timer = setTimeout(() => { if (pending === mine) settle('no', fail('timeout')); }, wait);
    const mine = { event, done: (v) => { clearTimeout(timer); done(v); }, no: (e) => { clearTimeout(timer); no(e); } };
    pending = mine;
    h.postMessage(data === undefined ? { event, version: 1 } : { event, version: 1, data });
  });
  const act = (event, data) => {
    const p = queue.then(() => send(event, data));
    queue = p.catch(() => {});
    return p;
  };
  return {
    ready: () => !!handler(),
    act,
    order: () => act('get_order'),
    close: () => { try { handler()?.postMessage({ event: 'dismiss', version: 1 }); } catch { /* the window is closing */ } },
  };
}

/* The card code FidClic wrote on a Zelty customer. */
export function cardOnOrder(customer) {
  const ref = String(customer?.remote_id || '').trim().toUpperCase();
  return /^FT-[A-Z0-9]{4,}$/.test(ref) ? ref : null;
}

/* Zelty's order → what the page needs; null when there is no order to work on. */
export function readOrder(o) {
  if (!o || !Number.isInteger(o.id) || o.id <= 0) return null;
  const total = Number(o.price?.final_amount_inc_tax);
  return {
    id: o.id,
    restaurant: o.restaurant_id,
    total: Number.isFinite(total) ? Math.max(0, Math.round(total)) : 0,
    discounted: Array.isArray(o.price?.discounts) && o.price.discounts.length > 0,
    split: !!o.sub_bill,
    empty: !(Array.isArray(o.items) && o.items.length),
    card: cardOnOrder(o.customer),
  };
}

/* apply: the reward comes off now; ask: a discount is already on the order and
   Zelty keeps only one, the cashier decides; show: nothing to do on the till. */
export function nextStep(reward, order) {
  if (!reward?.cents) return 'show';
  if (reward.state === 'ready') return order.discounted ? 'ask' : 'apply';
  if (reward.state === 'applied' && !order.discounted) return 'apply';
  return 'show';
}

export const euros = (cents) => `${(cents / 100).toLocaleString('fr-FR', { minimumFractionDigits: cents % 100 ? 2 : 0, maximumFractionDigits: 2 })} €`;
