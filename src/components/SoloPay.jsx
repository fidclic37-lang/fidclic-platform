import React, { useEffect, useRef, useState } from 'react';
import { CreditCard, Loader2, X, CheckCircle2, AlertCircle } from 'lucide-react';
import { ownerAPI } from '../lib/api';

/* « Payer sur le terminal » — the SumUp Solo driven from the till's récap
   (api/features/pos_pay.py, user 2026-11-30). The cashier has already picked
   the offer or reward on the récap (nothing preselected); this box works out
   with the server what is left to pay, sends it to the Solo, and waits for
   SumUp's answer. The visit is written by the server only once SumUp says the
   card paid that exact amount — so « Enregistrer la visite » is not needed. */

const KEY = 'fc:solo-pay';
const READER = 'fc:solo-reader';
const money = (n) => `${Number(n || 0).toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} €`;
const say = (e, fb) => {
  const d = e?.response?.data?.detail;
  return typeof d === 'string' ? d : (d?.message || fb);
};
const store = {
  get: (k) => { try { return window.sessionStorage.getItem(k) || ''; } catch { return ''; } },
  set: (k, v) => { try { if (v) window.sessionStorage.setItem(k, v); else window.sessionStorage.removeItem(k); } catch { /* private mode */ } },
  lget: (k) => { try { return window.localStorage.getItem(k) || ''; } catch { return ''; } },
  lset: (k, v) => { try { window.localStorage.setItem(k, v); } catch { /* private mode */ } },
};
const FINAL = ['paid', 'failed', 'cancelled', 'expired', 'mismatch'];

export default function SoloPay({ card, apply, chosen, lines, manual, amountPaid, persons, paper, branchId, onPaid, blocked }) {
  const [terminals, setTerminals] = useState(null);
  const [ready, setReady] = useState(false);
  const [readerId, setReaderId] = useState('');
  const [rewardItem, setRewardItem] = useState('');
  const [rewardValue, setRewardValue] = useState('');
  const [quote, setQuote] = useState(null);
  const [quoteErr, setQuoteErr] = useState('');
  const [payment, setPayment] = useState(null);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const poll = useRef(null);

  useEffect(() => {
    ownerAPI.posTerminals().then(({ data }) => {
      const list = (data?.terminals || []).filter((t) => !branchId || !t.branch_id || t.branch_id === branchId);
      setTerminals(list); setReady(Boolean(data?.ready));
      const last = store.lget(READER);
      setReaderId(list.some((t) => t.id === last) ? last : (list[0]?.id || ''));
    }).catch(() => setTerminals([]));
  }, [branchId]);

  const needsValue = chosen && (chosen.kind === 'card' || chosen.kind === 'defi');
  useEffect(() => { setRewardItem(''); setRewardValue(''); }, [apply]);

  const body = () => ({
    reader_id: readerId,
    barcode_id: card.customer.barcode_id,
    amount_paid: manual ? parseFloat(String(amountPaid || '0').replace(',', '.')) || 0 : 0,
    amount_manual: manual || !lines.length,
    items: lines.length ? lines.map((l) => ({ item_id: l.id, qty: l.qty })) : undefined,
    apply: apply || undefined,
    reward_item_id: needsValue && rewardItem && rewardItem !== 'other' ? rewardItem : undefined,
    reward_value: needsValue && rewardItem === 'other' && rewardValue ? rewardValue : undefined,
    persons: persons > 1 ? persons : undefined,
    paper_stamps: paper > 0 ? paper : undefined,
    branch_id: branchId || undefined,
  });

  // what the Solo will ask, from the server (it has the prices and the offers)
  const sig = JSON.stringify([readerId, card?.customer?.barcode_id, manual, amountPaid, lines, apply, rewardItem, rewardValue, persons, paper]);
  useEffect(() => {
    setQuote(null); setQuoteErr('');
    if (!readerId || !card || payment) return undefined;
    if (needsValue && (!rewardItem || (rewardItem === 'other' && !rewardValue))) return undefined;
    let alive = true;
    const t = setTimeout(() => {
      ownerAPI.posPayQuote(body()).then(({ data }) => { if (alive) setQuote(data); })
        .catch((e) => { if (alive) setQuoteErr(say(e, 'Montant impossible à calculer.')); });
    }, 300);
    return () => { alive = false; clearTimeout(t); };
  }, [sig, payment]); // eslint-disable-line react-hooks/exhaustive-deps

  const stopPoll = () => { clearTimeout(poll.current); poll.current = null; };
  const follow = (pid) => {
    stopPoll();
    const tick = () => {
      ownerAPI.posPayRead(pid).then(({ data }) => {
        const p = data.payment;
        setPayment(p);
        if (FINAL.includes(p.status)) {
          store.set(KEY, '');
          if (p.status === 'paid') onPaid(p.result || {}, p);
          return;
        }
        poll.current = setTimeout(tick, 2000);
      }).catch(() => { poll.current = setTimeout(tick, 4000); });
    };
    poll.current = setTimeout(tick, 1500);
  };
  useEffect(() => {          // a reload while the client pays: carry on waiting for that payment
    const pid = store.get(KEY);
    if (pid) { setPayment({ id: pid, status: 'waiting', message: 'Le client paie sur le terminal…' }); follow(pid); }
    return stopPoll;
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const send = async () => {
    if (!quote) return;
    setBusy(true); setErr('');
    store.lset(READER, readerId);
    try {
      const { data } = await ownerAPI.posPay({ ...body(), expected_net: quote.net });
      setPayment(data.payment);
      store.set(KEY, data.payment.id);
      follow(data.payment.id);
    } catch (e) {
      const d = e?.response?.data?.detail;
      if (d?.code === 'amount_changed' && d.quote) setQuote(d.quote);
      setErr(say(e, "Le paiement n'a pas pu partir vers le terminal."));
    } finally { setBusy(false); }
  };
  const cancel = async () => {
    if (!payment) return;
    try { const { data } = await ownerAPI.posPayCancel(payment.id); setPayment(data.payment); } catch (e) { setErr(say(e, 'Annulation impossible.')); }
  };
  const close = () => { stopPoll(); store.set(KEY, ''); setPayment(null); setErr(''); };

  if (!terminals || !terminals.length || !ready || !card) return null;
  const open = payment && !FINAL.includes(payment.status);
  const reader = terminals.find((t) => t.id === readerId);

  return (
    <div className="mt-4 rounded-xl border border-[#D7E4FF] bg-[#F7FAFF] p-4" data-testid="solo-pay">
      <p className="flex items-center gap-2 text-[14px] font-bold text-[#0B1C3F]"><CreditCard size={16} /> Payer sur le terminal SumUp</p>
      <p className="mt-0.5 text-[12.5px] text-[#64748B]">Le montant part sur le terminal ; {chosen ? `la visite et « ${chosen.title} » sont enregistrées` : 'la visite est enregistrée'} dès que la carte bancaire a payé.</p>

      {terminals.length > 1 && (
        <label className="mt-3 flex items-center gap-2 text-[13px] text-[#334155]">Terminal
          <select value={readerId} onChange={(e) => setReaderId(e.target.value)} disabled={open} aria-label="Terminal"
                  className="h-9 rounded-lg border border-[#DCE3EE] bg-white px-2 text-[13px]" translate="no">
            {terminals.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
          </select>
        </label>
      )}

      {needsValue && !open && (
        <div className="mt-3" data-testid="solo-reward-value">
          <p className="text-[13px] font-semibold text-[#0B1C3F]">Que vaut « {chosen.title} » ?</p>
          <p className="text-[12px] text-[#64748B]">Ce montant est retiré de ce que paie le client.</p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <select value={rewardItem} onChange={(e) => setRewardItem(e.target.value)} aria-label="Produit offert"
                    className="h-9 rounded-lg border border-[#DCE3EE] bg-white px-2 text-[13px]">
              <option value="">Choisir…</option>
              {lines.map((l) => <option key={l.id} value={l.id}>{l.name} — {money(l.price)}</option>)}
              <option value="other">Autre montant</option>
            </select>
            {rewardItem === 'other' && (
              <input inputMode="decimal" value={rewardValue} onChange={(e) => setRewardValue(e.target.value.replace(/[^\d.,]/g, ''))}
                     placeholder="Montant en €" aria-label="Valeur de la récompense"
                     className="h-9 w-32 rounded-lg border border-[#DCE3EE] bg-white px-2 text-[13px]" />
            )}
          </div>
        </div>
      )}

      {quote && !open && (
        <p className="mt-3 text-[13px] text-[#334155]" data-testid="solo-quote">
          {quote.discount > 0 ? <>{money(quote.gross)} − {money(quote.discount)} <span className="text-[#0F7A45]">({quote.apply_title})</span> = </> : null}
          <b className="text-[15px] text-[#0B1C3F]">{money(quote.net)}</b> à encaisser
        </p>
      )}
      {quoteErr && !open && <p className="mt-3 text-[12.5px] text-[#B45309]">{quoteErr}</p>}
      {err && <p className="mt-3 flex items-start gap-1.5 text-[12.5px] text-[#B91C1C]"><AlertCircle size={14} className="mt-0.5 shrink-0" />{err}</p>}

      {!payment && (
        <button type="button" disabled={blocked || busy || !quote} onClick={send} data-testid="solo-send"
                className="mt-3 inline-flex h-11 w-full items-center justify-center gap-2 rounded-xl bg-[#0B1C3F] text-[14.5px] font-semibold text-white disabled:opacity-50">
          {busy ? <Loader2 size={16} className="animate-spin" /> : <CreditCard size={16} />}
          {quote ? `Encaisser ${money(quote.net)} sur ${reader?.name || 'le terminal'}` : 'Encaisser sur le terminal'}
        </button>
      )}

      {payment && (
        <div className="mt-3 rounded-xl bg-white p-3" role="status" data-testid="solo-status">
          {open ? (
            <>
              <p className="flex items-center gap-2 text-[14px] font-semibold text-[#0B1C3F]"><Loader2 size={16} className="animate-spin text-[#2F6BFF]" />
                {payment.net ? `${money(payment.net)} — ` : ''}{payment.message || 'Le client paie sur le terminal…'}</p>
              <p className="mt-1 text-[12px] text-[#64748B]">Le client présente sa carte bancaire sur le terminal.</p>
              <button type="button" onClick={cancel} className="mt-2 inline-flex h-9 items-center gap-1.5 rounded-lg border border-[#E2E8F0] px-3 text-[13px] font-medium text-[#334155]">
                <X size={14} /> Annuler sur le terminal</button>
            </>
          ) : payment.status === 'paid' ? (
            <p className="flex items-center gap-2 text-[14px] font-semibold text-[#0F7A45]"><CheckCircle2 size={16} /> Payé {money(payment.net)} — visite enregistrée</p>
          ) : (
            <>
              <p className="flex items-start gap-2 text-[13.5px] font-semibold text-[#B91C1C]"><AlertCircle size={16} className="mt-0.5 shrink-0" />{payment.message}</p>
              <button type="button" onClick={close} className="mt-2 inline-flex h-9 items-center rounded-lg border border-[#E2E8F0] px-3 text-[13px] font-medium text-[#334155]">Fermer</button>
            </>
          )}
        </div>
      )}
    </div>
  );
}
