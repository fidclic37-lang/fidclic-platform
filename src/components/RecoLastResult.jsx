import React, { useState } from 'react';

/**
 * « La dernière fois : +X € (mesuré avec le groupe témoin) » — what this idea
 * brought the last time it was sent here (user, 2026-10-29). The server
 * writes the sentence (api/features/reco_journal.py `line`); nothing when the
 * idea was never measured.
 */
export default function RecoLastResult({ r, className = '' }) {
  const t = r?.last_result?.text;
  if (!t) return null;
  const won = r.last_result.won ?? (r.last_result.euros || 0) > 0;
  return (
    <p data-testid="reco-last" className={`text-[11.5px] leading-snug ${won ? 'text-[#0F8B58]' : 'text-[#64748B]'} ${className}`}>{t}</p>
  );
}

/**
 * « Pourquoi cette idée ? » — its place, how its figure was reached, what it
 * brought here (api/features/reco_ranking.py `place` and `why`). It read
 * « Pourquoi en premier ? » under every card, the third too (user, 2026-12-09).
 */
export function RecoWhy({ r, className = '' }) {
  const [open, setOpen] = useState(false);
  const t = r?.why_rank?.text;
  const lines = r?.why_rank?.lines;        // the Copilote's; Insights and the Tableau de bord have the sentence alone
  // « Ce que FidClic IA retient » changed this advice (2026-10-30): said on the card, not behind the toggle
  const said = r?.why_rank?.selon;
  if (!t) return null;
  return (
    <div className={className}>
      {said && <p data-testid="reco-said" className="mb-1 text-[11.5px] font-medium leading-snug text-[#7C3AED]">{said}</p>}
      <button type="button" aria-expanded={open} onClick={(e) => { e.stopPropagation(); setOpen((o) => !o); }}
              className="text-[11.5px] font-semibold text-[#2F6BFF] hover:underline">Pourquoi cette idée ?</button>
      {open && (
        <div data-testid="reco-why" className="mt-1 space-y-1 rounded-lg bg-[#F8FAFF] px-2.5 py-1.5 text-left text-[11.5px] leading-snug text-[#475569]">
          {lines?.length
            ? lines.map((x) => <p key={x.label}><strong className="font-semibold text-[#0B1C3F]">{x.label} :</strong> {x.text}</p>)
            : <p>{t}</p>}
        </div>
      )}
    </div>
  );
}

/** A link into the composer, saying which surface the idea was taken from. */
export function withFrom(to, surface) {
  if (typeof to !== 'string' || !to.includes('template=') || /[?&]from=/.test(to)) return to;
  return `${to}${to.includes('?') ? '&' : '?'}from=${encodeURIComponent(surface)}`;
}
