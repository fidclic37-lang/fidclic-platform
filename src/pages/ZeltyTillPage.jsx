import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Camera, CheckCircle2, Gift, Keyboard, Loader2, RotateCw, ScanLine, X } from 'lucide-react';
import { makeBridge, readOrder, nextStep, euros } from '../lib/zeltyTill';

/* FidClic inside the Zelty till: what opens under Zelty's « Fidélité » button
   (/zelty/caisse, the address given to Zelty: never move it). api: features/pos_till.py.
   The card is scanned → the client goes on the order, the reward comes off by
   itself, « Garder pour plus tard » puts it back. The visit is counted when
   the order ends. French only, big buttons: a cashier with a queue. */

const KEY = 'fidclic_till_zelty';
const BLUE = '#2F6BFF';
const INK = '#0B1C3F';
// private mode, or a till that keeps nothing: the code is asked again
let memory = '';
const readToken = () => { try { return localStorage.getItem(KEY) || memory; } catch { return memory; } };
const keepToken = (t) => { memory = t; try { if (t) localStorage.setItem(KEY, t); else localStorage.removeItem(KEY); } catch { /* memory only */ } };

async function call(path, body) {
  let r;
  try {
    r = await fetch(`/api/pos/zelty/till/${path}`, {
      method: body ? 'POST' : 'GET', cache: 'no-store', credentials: 'omit',
      headers: { 'content-type': 'application/json', 'X-FidClic-Till': readToken() },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
  } catch { throw Object.assign(new Error('Pas de connexion internet : réessayez.'), { code: 'offline' }); }
  const d = await r.json().catch(() => ({}));
  if (r.ok) return d;
  const det = d?.detail;
  throw Object.assign(new Error((typeof det === 'string' ? det : det?.message) || 'FidClic ne répond pas : réessayez.'),
    { code: det?.code || `http_${r.status}`, status: r.status });
}

const jsQR = () => new Promise((ok, no) => {
  if (window.jsQR) { ok(window.jsQR); return; }
  const el = document.createElement('script');
  el.src = '/vendor/jsqr-1.4.0.js';
  el.onload = () => ok(window.jsQR);
  el.onerror = () => no(new Error('jsqr'));
  document.head.appendChild(el);
});

/* The iPad's camera. Zelty may not lend it to the page: said plainly, the
   hand scanner and the typed code stay. */
function CameraReader({ onCode, onError }) {
  const ref = useRef(null);
  useEffect(() => {
    let stream; let frame; let off = false;
    (async () => {
      try {
        const [read] = await Promise.all([jsQR(), (async () => {
          stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 } } });
        })()]);
        if (off) { stream.getTracks().forEach((t) => t.stop()); return; }
        const video = ref.current;
        video.srcObject = stream;
        await video.play();
        const canvas = document.createElement('canvas');
        const g = canvas.getContext('2d', { willReadFrequently: true });
        const look = () => {
          if (off) return;
          if (video.videoWidth) {
            canvas.width = video.videoWidth; canvas.height = video.videoHeight;
            g.drawImage(video, 0, 0);
            const hit = read(g.getImageData(0, 0, canvas.width, canvas.height).data, canvas.width, canvas.height);
            if (hit?.data) { onCode(hit.data); return; }
          }
          frame = setTimeout(look, 120);
        };
        look();
      } catch { if (!off) onError(); }
    })();
    return () => { off = true; clearTimeout(frame); stream?.getTracks().forEach((t) => t.stop()); };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  return <video ref={ref} playsInline muted className="w-full rounded-[0.8em] bg-black object-cover" style={{ height: '13em' }} />;
}

const Big = ({ tone = 'blue', className = '', ...p }) => (
  <button type="button" {...p}
    className={`inline-flex w-full items-center justify-center gap-[0.5em] rounded-[0.8em] px-[1em] py-[0.8em] font-semibold disabled:opacity-50 ${className}`}
    style={tone === 'blue' ? { background: BLUE, color: '#fff' } : { background: '#fff', color: INK, border: '1px solid #DCE3EE' }} />
);
const Title = ({ children }) => <h1 className="text-[1.35em] font-bold leading-tight" style={{ color: INK }}>{children}</h1>;
const Small = ({ children }) => <p className="mt-[0.4em] text-[0.8em] text-[#64748B]">{children}</p>;

export default function ZeltyTillPage() {
  const bridge = useMemo(() => makeBridge(window), []);
  const [phase, setPhase] = useState('start');   // start outside pair none split scan work client fail
  const [order, setOrder] = useState(null);
  const [found, setFound] = useState(null);      // what FidClic says of the card
  const [note, setNote] = useState('');
  const [code, setCode] = useState('');
  const [typing, setTyping] = useState(false);
  const [camera, setCamera] = useState(false);
  const [busy, setBusy] = useState(false);
  const field = useRef(null);
  const running = useRef(false);                 // one thing at a time, whatever is tapped twice

  const alone = useCallback(async (fn) => {
    if (running.current) return;
    running.current = true; setBusy(true);
    try { await fn(); } finally { running.current = false; setBusy(false); }
  }, []);

  const trouble = useCallback((e, back) => {
    if (e.code === 'not_paired') { keepToken(''); setNote(''); setPhase('pair'); return; }
    setNote(e.message); setPhase(back);
  }, []);

  const readTill = useCallback(async () => {
    const o = readOrder(await bridge.order());
    setOrder(o);
    return o;
  }, [bridge]);

  // the reward → the order. FidClic is told first (it reserves the reward), and
  // told back when the till did not take it.
  const apply = useCallback(async (o) => {
    const { cents } = await call('reward', { order_id: o.id, applied: true, total_cents: o.total });
    try {
      try { await bridge.act('global_discount', { amount: cents }); } catch (e) {
        if (e.code !== 'timeout') throw e;                           // no answer: look at the order before saying anything
        const seen = await readTill();
        if (!seen || seen.total >= o.total) throw e;
      }
    } catch {
      await call('reward', { order_id: o.id, applied: false }).catch(() => {});
      setFound((f) => ({ ...f, reward: { ...f.reward, state: 'kept' } }));
      setNote('La caisse n’a pas pris la remise. Vérifiez la commande, puis réessayez.');
      return;
    }
    await readTill().catch(() => {});
    setFound((f) => ({ ...f, reward: { ...f.reward, state: 'applied', cents }, ask: false }));
  }, [bridge, readTill]);

  // a card on an order that carries another client's reward: that discount comes off
  // the till first, only then does the new card take its place
  const scanCard = useCallback(async (raw, o) => {
    const ask = (total) => call('scan', { code: raw, order_id: o.id, restaurant_id: o.restaurant, total_cents: total });
    try { return { d: await ask(o.total), order: o }; } catch (e) { if (e.code !== 'reward_on_order') throw e; }
    try { await bridge.act('global_discount', { amount: 0 }); } catch {
      throw new Error('La récompense du client précédent n’a pas pu être retirée de la commande : réessayez.');
    }
    await call('reward', { order_id: o.id, applied: false });
    const seen = await readTill().catch(() => null);
    const now = { ...o, ...(seen ? { total: seen.total, discounted: seen.discounted } : { discounted: false }) };
    return { d: await ask(now.total), order: now, note: 'La récompense du client précédent a été retirée de la commande.' };
  }, [bridge, readTill]);

  const identify = useCallback((raw, first, quiet = false) => alone(async () => {
    setPhase('work'); setNote(''); setCamera(false); setCode('');
    try {
      const { d, order: o, note: said } = await scanCard(raw, first);
      if (said) setNote(said);
      if (d.zelty_customer_id && !o.card) {
        // the till may not know this client yet: FidClic remembers the order anyway
        await bridge.act('add_customer', { customer_id: d.zelty_customer_id }).catch(() => {});
      }
      const step = nextStep(d.reward, o);
      setFound({ ...d, ask: step === 'ask' });
      if (step === 'apply') await apply(o);
      setPhase('client');
    } catch (e) {
      if (quiet && e.status === 404) { setPhase('scan'); return; }
      trouble(e, e.code === 'wrong_restaurant' || e.code === 'order_done' || e.code === 'plan' || e.code === 'unknown_caisse' ? 'fail' : 'scan');
    }
  }), [alone, apply, bridge, scanCard, trouble]);

  const start = useCallback(async () => {
    setNote(''); setFound(null);
    if (!bridge.ready()) { setPhase('outside'); return; }
    if (!readToken()) { setPhase('pair'); return; }
    setPhase('work');
    let o;
    try { o = await readTill(); } catch { setNote('La caisse ne répond pas.'); setPhase('fail'); return; }
    if (!o || o.empty) { setPhase('none'); return; }
    if (o.split) { setPhase('split'); return; }
    if (o.card) identify(o.card, o, true);
    else setPhase('scan');
  }, [bridge, identify, readTill]);

  const once = useRef(false);
  useEffect(() => { if (!once.current) { once.current = true; start(); } }, [start]);
  useEffect(() => { document.title = 'FidClic · Fidélité'; }, []);

  // a hand scanner types like a keyboard, then Enter: its signs always land in the field
  useEffect(() => {
    if (phase !== 'scan') return undefined;
    field.current?.focus();
    const key = (e) => {
      if (document.activeElement === field.current || e.ctrlKey || e.metaKey) return;
      if (e.key.length === 1 || e.key === 'Enter') field.current?.focus();
      if (e.key.length === 1) { e.preventDefault(); setCode((c) => c + e.key); }
    };
    window.addEventListener('keydown', key);
    return () => window.removeEventListener('keydown', key);
  }, [phase, typing]);

  const pair = (e) => {
    e.preventDefault();
    let paired = false;
    alone(async () => {
      setNote('');
      try { const d = await call('pair', { code, name: 'Caisse Zelty' }); keepToken(d.token); setCode(''); paired = true; } catch (err) { setNote(err.message); }
    }).then(() => { if (paired) start(); });
  };
  // FidClic first, then the till: the client never loses a reward that is not on the order
  const keep = useCallback(async () => {
    await call('reward', { order_id: order.id, applied: false });
    try { await bridge.act('global_discount', { amount: 0 }); } catch (e) {
      await call('reward', { order_id: order.id, applied: true, total_cents: Math.max(order.total, found.reward.cents) }).catch(() => {});
      throw e;
    }
    await readTill().catch(() => {});
  }, [bridge, found, order, readTill]);
  const onKeep = () => alone(async () => {
    setNote('');
    try { await keep(); setFound((f) => ({ ...f, reward: { ...f.reward, state: 'kept' } })); } catch { setNote('La remise n’a pas pu être retirée : réessayez.'); }
  });
  const onApply = () => alone(async () => {
    setNote('');
    try { await apply(await readTill() || order); } catch (e) { setNote(e.message); }
  });
  const onOther = () => alone(async () => {
    setNote('');
    try { if (found.reward.state === 'applied') await keep(); } catch { setNote('La remise n’a pas pu être retirée : réessayez.'); return; }
    setOrder((o) => ({ ...o, card: null })); setFound(null); setPhase('scan');
  });
  const close = () => bridge.close();

  const r = found?.reward || {};
  const c = found?.customer || {};
  const spin = <Loader2 className="animate-spin" size="1em" />;
  return (
    <main translate="no" className="notranslate flex min-h-screen w-full justify-center bg-[#F4F7FD] p-[1em]" style={{ fontSize: 'calc(20px / var(--fit-z, 1))', color: INK }}>
      <div className="w-full" style={{ maxWidth: '30em' }} data-testid="zelty-till" data-phase={phase}>
        <header className="mb-[0.8em] flex items-center justify-between">
          <img src="/brand/fidclic-logo.webp" alt="FidClic" style={{ height: '1.7em' }} />
          {bridge.ready() && <button type="button" onClick={close} aria-label="Fermer" className="rounded-full bg-white p-[0.5em] text-[#64748B]"><X size="1.1em" /></button>}
        </header>
        <section className="rounded-[1em] border border-[#E6EEFB] bg-white p-[1.2em] shadow-[0_1px_2px_rgba(11,28,63,.04)]">
          {(phase === 'start' || phase === 'work') && <p role="status" className="flex items-center justify-center gap-[0.5em] py-[3em] text-[#64748B]">{spin} Un instant…</p>}

          {phase === 'outside' && <><Title>Ouvrez cette page depuis la caisse</Title><Small>Sur la caisse Zelty, ouvrez une commande puis touchez « Fidélité ».</Small></>}

          {phase === 'pair' && (
            <form onSubmit={pair}>
              <Title>Relier cette caisse à FidClic</Title>
              <Small>Une seule fois. Dans FidClic : Paramètres › API &amp; Intégrations › Caisse › « Obtenir un code ».</Small>
              <input aria-label="Code FidClic" value={code} onChange={(e) => setCode(e.target.value.toUpperCase())} maxLength={12} autoComplete="off" autoCapitalize="characters" spellCheck={false} placeholder="ABCD-2345"
                className="my-[0.8em] w-full rounded-[0.8em] border border-[#DCE3EE] px-[0.8em] py-[0.6em] text-center font-mono text-[1.4em] tracking-[0.15em]" />
              <Big type="submit" disabled={busy || code.replace(/[^A-Za-z0-9]/g, '').length < 8}>{busy ? spin : null} Relier</Big>
            </form>
          )}

          {phase === 'none' && <><Title>Aucune commande en cours</Title><Small>Ajoutez d’abord les articles sur la caisse, puis revenez ici.</Small>
            <div className="mt-[1em] grid gap-[0.6em]"><Big onClick={start}><RotateCw size="1em" /> Réessayer</Big><Big tone="white" onClick={close}>Retour à la caisse</Big></div></>}

          {phase === 'split' && <><Title>Addition partagée</Title><Small>La carte FidClic se scanne sur l’addition entière, avant de la partager. Revenez à la commande complète et touchez « Fidélité ».</Small>
            <div className="mt-[1em]"><Big onClick={close}>Retour à la caisse</Big></div></>}

          {phase === 'fail' && <><Title>Impossible pour l’instant</Title><p role="alert" className="mt-[0.4em] text-[0.85em] text-[#B45309]">{note}</p>
            <div className="mt-[1em] grid gap-[0.6em]"><Big onClick={start}><RotateCw size="1em" /> Réessayer</Big><Big tone="white" onClick={close}>Retour à la caisse</Big></div></>}

          {phase === 'scan' && (
            <>
              <div className="flex items-center gap-[0.6em]"><ScanLine size="1.6em" color={BLUE} /><Title>Scannez la carte du client</Title></div>
              <Small>Commande de {euros(order?.total || 0)}</Small>
              {note && <p role="alert" className="mt-[0.6em] rounded-[0.6em] bg-[#FFF7E6] px-[0.8em] py-[0.5em] text-[0.8em] text-[#B45309]">{note}</p>}
              {camera && <div className="mt-[0.8em]"><CameraReader onCode={(v) => identify(v, order)} onError={() => { setCamera(false); setNote('La caméra n’est pas disponible ici : utilisez la douchette ou saisissez le code.'); }} /></div>}
              <form className="mt-[0.8em] flex gap-[0.5em]" onSubmit={(e) => { e.preventDefault(); if (code.trim().length >= 4) identify(code.trim(), order); else setCode(''); }}>
                {/* inputMode none: the hand scanner writes here without the iPad's keyboard covering the page */}
                <input ref={field} aria-label="Code de la carte" value={code} onChange={(e) => setCode(e.target.value)} inputMode={typing ? 'text' : 'none'} maxLength={300}
                  autoComplete="off" autoCapitalize="characters" spellCheck={false} placeholder={typing ? 'FT-…' : 'En attente de la carte…'}
                  className="min-w-0 flex-1 rounded-[0.8em] border border-[#DCE3EE] px-[0.8em] py-[0.6em]" />
                {typing && <button type="submit" disabled={busy || code.trim().length < 4} className="rounded-[0.8em] px-[1em] font-semibold text-white disabled:opacity-50" style={{ background: BLUE }}>OK</button>}
              </form>
              <div className="mt-[0.8em] grid grid-cols-2 gap-[0.6em]">
                <Big onClick={() => { setNote(''); setCamera((v) => !v); }}><Camera size="1.1em" /> {camera ? 'Fermer' : 'Caméra'}</Big>
                <Big tone="white" onClick={() => { setTyping(true); setCamera(false); }}><Keyboard size="1.1em" /> Saisir le code</Big>
              </div>
            </>
          )}

          {phase === 'client' && (
            <>
              <div className="flex items-center gap-[0.6em]"><CheckCircle2 size="1.6em" color="#0F8B58" /><Title>{c.first_name || 'Client'}</Title></div>
              <Small>{c.programme === 'points' ? `${c.points} points` : `${c.stamps}/${c.threshold} tampons`} · le passage sera compté à la fin de la commande</Small>
              {note && <p role="alert" className="mt-[0.6em] rounded-[0.6em] bg-[#FFF7E6] px-[0.8em] py-[0.5em] text-[0.8em] text-[#B45309]">{note}</p>}

              {r.state === 'applied' && (
                <div className="mt-[0.9em] rounded-[0.8em] bg-[#E7F7EE] p-[0.9em]">
                  <p className="flex items-center gap-[0.4em] font-bold text-[#0F8B58]"><Gift size="1.1em" /> −{euros(r.cents)} appliqués</p>
                  <p className="text-[0.8em] text-[#0F8B58]">{r.name} · reste à payer {euros(order?.total || 0)}</p>
                </div>
              )}
              {found.ask && r.state === 'ready' && (
                <div className="mt-[0.9em] rounded-[0.8em] bg-[#FFF7E6] p-[0.9em] text-[0.85em] text-[#B45309]">
                  <b>{r.name} : −{euros(r.cents)}</b><br />Une remise est déjà sur la commande, et la caisse n’en garde qu’une. La remplacer par la récompense ?
                </div>
              )}
              {r.state === 'ready' && !found.ask && <p className="mt-[0.9em] rounded-[0.8em] bg-[#F4F7FD] p-[0.9em] text-[0.85em]">{r.name} disponible.</p>}
              {r.state === 'kept' && <p className="mt-[0.9em] rounded-[0.8em] bg-[#F4F7FD] p-[0.9em] text-[0.85em]">{r.name} : gardée pour plus tard.</p>}
              {r.state === 'held' && <p className="mt-[0.9em] rounded-[0.8em] bg-[#F4F7FD] p-[0.9em] text-[0.85em]">{r.name} : déjà en cours d’utilisation sur une autre commande.</p>}
              {r.state === 'manual' && <p className="mt-[0.9em] rounded-[0.8em] bg-[#F4F7FD] p-[0.9em] text-[0.85em]"><b>{r.name} disponible.</b> À donner depuis le scan FidClic : la remise automatique n’est pas activée dans Paramètres › Caisse.</p>}

              <div className="mt-[1em] grid gap-[0.6em]">
                {(r.state === 'kept' || r.state === 'ready') && r.cents > 0 && <Big onClick={onApply} disabled={busy}><Gift size="1.1em" /> {found.ask && r.state === 'ready' ? 'Remplacer par la récompense' : `Utiliser la récompense (−${euros(r.cents)})`}</Big>}
                <Big onClick={close} disabled={busy} tone={(r.state === 'kept' || r.state === 'ready') && r.cents > 0 ? 'white' : 'blue'}>{busy ? spin : null} Terminer</Big>
                <div className={`grid gap-[0.6em] ${r.state === 'applied' ? 'grid-cols-2' : ''}`}>
                  {r.state === 'applied' && <Big tone="white" onClick={onKeep} disabled={busy} className="text-[0.85em]">Garder pour plus tard</Big>}
                  <Big tone="white" onClick={onOther} disabled={busy} className="text-[0.85em]">Autre client</Big>
                </div>
              </div>
            </>
          )}
          {phase === 'pair' && note && <p role="alert" className="mt-[0.6em] text-[0.85em] text-[#B91C1C]">{note}</p>}
        </section>
      </div>
    </main>
  );
}
