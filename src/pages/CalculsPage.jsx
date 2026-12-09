import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowLeft, Calculator, ChevronDown, ExternalLink, Loader2, Search } from 'lucide-react';
import { ownerAPI } from '../lib/api';

/**
 * « Comment c'est calculé » — every figure of FidClic, its rule in plain
 * words, and the calculation with this shop's own numbers (user, 2026-12-09:
 * the Copilote gave a figure and could not say where it came from). The same
 * list the Copilote answers from (api/features/calculs.py). `?c=<figure>`
 * opens one. Only the figures of the pages this account may see.
 */
const fold = (s) => (s || '').normalize('NFD').replace(/\p{Diacritic}/gu, '').toLowerCase();

const Figure = ({ item, open, onToggle, onGo }) => {
  const [live, setLive] = useState(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!open || live || !item.detail) return undefined;
    let alive = true;
    ownerAPI.calcul(item.key)
      .then(({ data }) => { if (alive) setLive(data.chez_vous || []); })
      .catch(() => { if (alive) setFailed(true); });
    return () => { alive = false; };
  }, [open]);   // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <div className="border-b border-[#EEF3FB] last:border-0" data-testid={`calcul-${item.key}`}>
      <button type="button" onClick={onToggle} aria-expanded={open}
              className="flex w-full items-center gap-3 py-3 text-left">
        <span className="min-w-0 flex-1 text-[13.5px] font-semibold text-[#0B1C3F]">{item.nom}</span>
        <span className={`shrink-0 rounded-full px-2 py-0.5 text-[10.5px] font-semibold ${item.type === 'estimation' ? 'bg-[#FFF3E3] text-[#B45309]' : 'bg-[#E7F7EE] text-[#0F8B58]'}`}>
          {item.type === 'estimation' ? 'Estimation' : 'Chiffre exact'}
        </span>
        <ChevronDown size={16} className={`shrink-0 text-[#94A3B8] transition ${open ? 'rotate-180' : ''}`} />
      </button>
      {open && (
        <div className="pb-4 text-[13px] leading-relaxed text-[#475569]">
          <p className="whitespace-pre-line">{item.regle}</p>
          {item.detail && (
            <div className="mt-3 rounded-xl bg-[#F8FAFF] px-3.5 py-3" data-testid="calcul-live">
              <p className="mb-1 text-[11px] font-bold uppercase tracking-[0.08em] text-[#2F6BFF]">Chez vous, maintenant</p>
              {failed ? <p>Le calcul n'a pas pu être lu. Réessayez dans un instant.</p>
                : live === null ? <p className="flex items-center gap-2"><Loader2 size={13} className="animate-spin" /> Calcul…</p>
                  : live.length === 0 ? <p>Pas encore assez de données pour ce chiffre.</p>
                    : live.map((l) => <p key={l}>{l}</p>)}
            </div>
          )}
          {item.ou?.to && (
            <button type="button" onClick={() => onGo(item.ou.to)}
                    className="mt-2.5 inline-flex items-center gap-1.5 text-[12px] font-semibold text-[#2F6BFF] hover:underline">
              <ExternalLink size={12} /> Voir sur « {item.ou.label} »
            </button>
          )}
        </div>
      )}
    </div>
  );
};

export default function CalculsPage() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [pages, setPages] = useState(null);
  const [error, setError] = useState(false);
  const [query, setQuery] = useState('');
  const [openKey, setOpenKey] = useState(params.get('c') || null);

  useEffect(() => {
    let alive = true;
    ownerAPI.calculs()
      .then(({ data }) => { if (alive) setPages(data.pages || []); })
      .catch(() => { if (alive) setError(true); });
    return () => { alive = false; };
  }, []);

  // opened on one figure: bring it into view once the list is there
  useEffect(() => {
    if (!pages || !params.get('c')) return;
    document.querySelector(`[data-testid="calcul-${CSS.escape(params.get('c'))}"]`)?.scrollIntoView({ block: 'center' });
  }, [pages]);   // eslint-disable-line react-hooks/exhaustive-deps

  const shown = useMemo(() => {
    const q = fold(query.trim());
    if (!q) return pages || [];
    return (pages || [])
      .map((p) => ({ ...p, items: p.items.filter((i) => fold(`${i.nom} ${i.mots} ${i.regle} ${p.label}`).includes(q)) }))
      .filter((p) => p.items.length);
  }, [pages, query]);
  const total = (pages || []).reduce((n, p) => n + p.items.length, 0);

  return (
    <div>
      <button type="button" onClick={() => navigate('/dashboard/aide')}
              className="mb-3 inline-flex items-center gap-1.5 text-[12.5px] font-semibold text-[#2F6BFF] hover:underline">
        <ArrowLeft size={14} /> Besoin d'aide ?
      </button>
      <header className="mb-5 flex items-center gap-3">
        <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-[#EAF1FF] text-[#2F6BFF]"><Calculator size={21} /></span>
        <div>
          <h1 className="text-[22px] font-bold leading-tight text-[#0B1C3F]">Comment c'est calculé</h1>
          <p className="text-[13px] text-[#64748B]">
            Chaque chiffre de FidClic, sa règle, et le calcul avec vos propres données. Vous pouvez aussi le demander à FidClic IA.
          </p>
        </div>
      </header>

      <div className="relative mb-4 max-w-xl">
        <Search size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-[#94A3B8]" />
        <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Rechercher un chiffre : panier moyen, CA FidClic…"
               aria-label="Rechercher un chiffre"
               className="w-full rounded-xl border border-[#E6EEFB] bg-white py-2.5 pl-9 pr-3 text-[13px] text-[#0B1C3F] outline-none focus:border-[#2F6BFF]" />
      </div>

      {error && <p className="text-[13px] text-[#B91C1C]">La liste n'a pas pu être chargée. Rechargez la page.</p>}
      {!pages && !error && <p className="flex items-center gap-2 text-[13px] text-[#64748B]"><Loader2 size={15} className="animate-spin" /> Chargement…</p>}
      {pages && shown.length === 0 && <p className="text-[13px] text-[#64748B]">{query.trim() ? `Aucun chiffre ne correspond à « ${query} ».` : "Les pages ouvertes à votre accès n'affichent pas de chiffres."}</p>}

      <div className="grid items-start gap-4 xl:grid-cols-2" data-total={total}>
        {shown.map((p) => (
          <section key={p.key} className="rounded-2xl border border-[#E6EEFB] bg-white px-5 py-3 shadow-[0_18px_40px_-34px_rgba(11,28,63,.45)]">
            <h2 className="pb-1 pt-1.5 text-[15px] font-bold text-[#0B1C3F]">{p.label}</h2>
            {p.items.map((i) => (
              <Figure key={i.key} item={i} open={openKey === i.key}
                      onToggle={() => setOpenKey(openKey === i.key ? null : i.key)} onGo={(to) => navigate(to)} />
            ))}
          </section>
        ))}
      </div>
    </div>
  );
}
