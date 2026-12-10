import React, { useState } from 'react';
import { FlaskConical, ChevronDown } from 'lucide-react';
import { leadsWithEuros } from '../lib/temoin';

/**
 * Groupe témoin (user, 2026-10-25): what one send — or one relance automation,
 * or the period on Analyses — really brought in. `t` is features/temoin.py's
 * figures; only the counts, never the témoin's names.
 *
 * 2026-12-09 (user): measured over the campaign's own dates (21 days without
 * one); ALWAYS a number — under 30 témoin clients it is expected vs actual
 * (« ≈ »), never « pas encore assez de données »; under 100 € the clients lead
 * and the € sits in « Comment c'est calculé ? ».
 */
const nf = (n) => new Intl.NumberFormat('fr-FR').format(Math.round(n || 0));
const eur = (n) => new Intl.NumberFormat('fr-FR', { style: 'currency', currency: 'EUR', maximumFractionDigits: 0 }).format(n || 0);
const pct = (n) => `${String(n ?? 0).replace('.', ',')} %`;
const day = (iso) => (iso ? new Date(iso).toLocaleDateString('fr-FR', { day: 'numeric', month: 'long' }) : '');

export const hasResult = (t) => t?.extra_clients !== null && t?.extra_clients !== undefined;

/** The headline: « +680 € grâce à FidClic », « +8 clients revenus grâce à FidClic »,
 * « ≈ » when it comes from habits, « ≈ 0 » when nothing showed. */
export function upliftText(t) {
  // « ≈ » whenever habits made part of it (a send with no témoin: PR B)
  const about = t.method === 'attendus' || t.method === 'mixte' ? '≈ ' : '';
  // from 100 € the € leads, whatever the clients (fewer came but spent more);
  // under it the clients — a shop that types no amounts (0 €) still shows them
  // (user, 2026-12-09); nothing either way: « ≈ 0 »
  if (leadsWithEuros(t)) return `${about}+${eur(t.extra_revenue)} grâce à FidClic`;
  if ((t.extra_clients || 0) <= 0) return '≈ 0 client de plus pour l\'instant';
  return `${about}+${nf(t.extra_clients)} client${t.extra_clients > 1 ? 's' : ''} revenu${t.extra_clients > 1 ? 's' : ''} grâce à FidClic`;
}

export function Uplift({ t, big = false }) {
  if (!hasResult(t)) return null;
  const up = leadsWithEuros(t) || (t.extra_clients || 0) > 0;
  return (
    <p className={`${big ? 'text-[24px]' : 'text-[19px]'} font-extrabold leading-tight ${up ? 'text-[#059669]' : 'text-[#475569]'}`} data-testid="uplift">
      {upliftText(t)}
    </p>
  );
}

/** A small send's number was pulled toward the average (PR C, user 2026-12-10). */
const pulledTo = (t) => (t.steady?.source === 'shop' ? 'de vos autres envois' : 'des commerces de votre secteur');
const pulledShows = (t) => Boolean(t?.steady && t.raw && upliftText({ ...t, ...t.raw }) !== upliftText(t));

export function HowItWorks({ t }) {
  const [open, setOpen] = useState(false);
  const share = t?.share || 15;
  const free = t?.no_duration_days || 21;
  const own = t?.raw || t;                                // what this send did alone, before the average
  return (
    <div className="mt-2">
      <button type="button" onClick={() => setOpen((v) => !v)} aria-expanded={open}
              className="inline-flex items-center gap-1 text-[13px] font-semibold text-[#6D28D9]">
        Comment c'est calculé ? <ChevronDown size={14} className={open ? 'rotate-180' : ''} />
      </button>
      {open && (
        <div className="mt-2 space-y-1.5 rounded-xl bg-white p-3 text-[13px] leading-snug text-[#334155]" data-testid="temoin-how">
          <p>Une campagne est mesurée <b>pendant sa durée</b>, jusqu'à sa date de fin ({free} jours pour un message sans date).</p>
          <p>Pour une campagne d'<b>au moins 7 jours</b> envoyée à <b>au moins 200 clients</b>, {share} % d'entre eux, tirés au hasard,
            ne reçoivent pas le message : c'est le <b>groupe témoin</b>. À la fin, on compare ce qu'ont dépensé ceux qui ont reçu le message
            et ceux du groupe témoin. Les clients qui seraient venus de toute façon sont dans les deux groupes : ils s'annulent.</p>
          <p>Pour un envoi plus petit ou plus court, tout le monde reçoit le message, et on compare les clients revenus à ceux que
            leurs habitudes annonçaient (« ≈ » : une estimation, moins précise que le groupe témoin).</p>
          {hasResult(t) && t.method === 'temoin' && t.sent?.n > 0 && t.temoin?.n > 0 && (
            <p>Ici : ({eur(t.sent.per_client)} − {eur(t.temoin.per_client)}) par client × {nf(t.sent.n)} clients
              = <b>{eur(t.extra_revenue)}</b>, soit environ {nf(Math.max(0, t.extra_clients))} client{t.extra_clients > 1 ? 's' : ''} de plus.</p>
          )}
          {hasResult(t) && t.method === 'mixte' && t.parts && (
            <p>Ici : <b>{eur(t.parts.temoin?.extra_revenue)}</b> mesurés avec le groupe témoin, et ≈ <b>{eur(t.parts.attendus?.extra_revenue)}</b> estimés
              d'après les habitudes pour les envois sans groupe témoin.</p>
          )}
          {hasResult(t) && t.method === 'attendus' && t.basis === 'boutique' && t.sent?.n > 0 && (
            <p data-testid="temoin-usual">Ici : {nf(t.sent.came)} clients revenus sur {nf(t.sent.n)}. Sans message, sur la même durée, des clients comme eux
              auraient été environ {nf(t.expected_clients)} à venir, d'après vos périodes passées :
              {' '}<b>{nf(own.extra_clients)} client{Math.abs(own.extra_clients) > 1 ? 's' : ''}</b> de plus, soit <b>{eur(own.extra_revenue)}</b>.</p>
          )}
          {hasResult(t) && t.method === 'attendus' && t.basis !== 'boutique' && t.sent?.n > 0 && (
            <p>Ici : {nf(t.sent.came)} clients revenus sur {nf(t.sent.n)}, leurs habitudes en annonçaient {String(t.expected_clients ?? 0).replace('.', ',')} :
              {' '}<b>{nf(own.extra_clients)} client{Math.abs(own.extra_clients) > 1 ? 's' : ''}</b> de plus, soit <b>{eur(own.extra_revenue)}</b>.</p>
          )}
          {hasResult(t) && pulledShows(t) && (
            <p data-testid="temoin-steady-how">Sur un petit envoi, deux ou trois clients changent tout. Le chiffre affiché est donc rapproché
              de la moyenne {pulledTo(t)}{t.steady.points != null ? ` (${String(t.steady.points).replace('.', ',')} client${Math.abs(t.steady.points) >= 2 ? 's' : ''} de plus sur 100)` : ''} :
              {' '}<b>≈ {nf(t.extra_clients)} client{Math.abs(t.extra_clients) > 1 ? 's' : ''}</b>, soit <b>{eur(t.extra_revenue)}</b>.</p>
          )}
          <p>Groupe témoin désactivé dans les Paramètres : tout le monde reçoit le message, et le résultat vient de leurs habitudes (« ≈ »).</p>
          <p>Jamais de groupe témoin pour un anniversaire, une récompense, un message de bienvenue ou un message à un seul client.
            Réglage : Paramètres › Notifications.</p>
        </div>
      )}
    </div>
  );
}

/** Why a send held nobody back (PR B: features/temoin._why). */
const WHY = {
  small: 'envoi à moins de 200 clients',
  short: 'campagne de moins de 7 jours',
  off: 'groupe témoin désactivé dans les Paramètres',
};

export default function TemoinResult({ t, what = 'cet envoi' }) {
  if (!t) return null;
  const c = t.counts || { sent: t.sent?.n, temoin: t.temoin?.n };
  const ready = hasResult(t);
  const none = !c.temoin && t.method === 'attendus';       // nobody held back: from habits alone
  return (
    <div className="rounded-2xl border border-[#E9E3FF] bg-[#F8F6FF] p-4" data-testid="temoin-result">
      <p className="flex items-center gap-2 text-[14.5px] font-bold text-[#0B1C3F]">
        <FlaskConical size={18} className="text-[#7C3AED]" /> {none ? 'Résultat de la campagne' : 'Groupe témoin'}
      </p>
      <p className="mt-1 text-[13px] text-[#475569]" data-testid="temoin-counts">
        {none ? (
          <>{nf(c.sent)} client{c.sent > 1 ? 's' : ''} ont reçu le message · pas de groupe témoin
            {WHY[t.why] ? ` (${WHY[t.why]})` : ''} : estimé d'après leurs habitudes</>
        ) : (
          <>{nf(c.sent)} client{c.sent > 1 ? 's' : ''} ont reçu le message · {nf(c.temoin)} en groupe témoin
            ({t.share || 15} %, tirés au hasard, sans message)</>
        )}
      </p>
      {ready ? (
        <>
          <div className="mt-3"><Uplift t={t} /></div>
          {pulledShows(t) && <p className="mt-1 text-[12.5px] text-[#64748B]" data-testid="temoin-steady">Chiffre rapproché de la moyenne {pulledTo(t)}.</p>}
          <div className="mt-2 grid grid-cols-2 gap-2 text-[13px]">
            <div className="rounded-xl bg-white p-2.5">
              <p className="text-[#64748B]">Avec le message</p>
              <p className="font-bold text-[#0B1C3F]">{pct(t.sent.rate)} revenus</p>
              <p className="text-[#64748B]">{eur(t.sent.per_client)} par client</p>
            </div>
            {t.method === 'attendus' ? (
              <div className="rounded-xl bg-white p-2.5">
                <p className="text-[#64748B]">D'après leurs habitudes</p>
                <p className="font-bold text-[#0B1C3F]">{String(t.expected_clients ?? 0).replace('.', ',')} attendus</p>
                <p className="text-[#64748B]">sans le message</p>
              </div>
            ) : (
              <div className="rounded-xl bg-white p-2.5">
                <p className="text-[#64748B]">Groupe témoin</p>
                <p className="font-bold text-[#0B1C3F]">{pct(t.temoin.rate)} revenus</p>
                <p className="text-[#64748B]">{eur(t.temoin.per_client)} par client</p>
              </div>
            )}
          </div>
          {t.pending > 0 && <p className="mt-1 text-[12.5px] text-[#64748B]">{nf(t.pending)} message{t.pending > 1 ? 's' : ''} dont la campagne n'est pas finie : comptés à sa fin.</p>}
        </>
      ) : (
        <p className="mt-2 text-[13px] text-[#475569]">
          Résultat {t.ready_on ? `le ${day(t.ready_on)}, à la fin de la campagne` : 'à la fin de chaque campagne'} : on comparera alors
          {none ? ' les clients revenus à ceux que leurs habitudes annonçaient' : ' les visites des deux groupes'} pour mesurer ce que {what} vous a vraiment rapporté.
        </p>
      )}
      <HowItWorks t={t} />
    </div>
  );
}
