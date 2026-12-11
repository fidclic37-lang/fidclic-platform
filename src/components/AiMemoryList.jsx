import React, { useEffect, useRef, useState } from 'react';
import { ArrowDown, ArrowUp, Ban, Check, Lightbulb, Loader2, Pencil, Plus, Trash2, X } from 'lucide-react';
import { ownerAPI } from '../lib/api';

/**
 * « Ce que FidClic IA retient » — what this account told FidClic IA about
 * itself (user, 2026-10-30): kept from the chat (« Retiens que… », or found
 * by the regular pass) or written here. Each account sees, edits and
 * deletes its own; phone numbers and e-mails are hidden by the server.
 * Under each line, what it changes (user, 2026-12-10): a line just written is
 * read by FidClic IA at once; a shop with several establishments is asked
 * which one it is about — never guessed (user, 2026-12-10).
 * api/features/copilot_memory.py
 */
const EFFECT = {
  idea: ['bg-[#E7F7EE] text-[#0F8B58]', Lightbulb], up: ['bg-[#EAF1FF] text-[#1D4ED8]', ArrowUp],
  down: ['bg-[#FFF7E6] text-[#B45309]', ArrowDown], full: ['bg-[#FDECEF] text-[#BE123C]', Ban],
  closed: ['bg-[#FDECEF] text-[#BE123C]', Ban], plain: ['bg-[#EEF2F8] text-[#475569]', Check],
};

export default function AiMemoryList({ onCount, onChange }) {
  const [items, setItems] = useState(null);
  const [max, setMax] = useState(300);
  const [stores, setStores] = useState([]);
  const [store, setStore] = useState('');            // the new line's establishment: '' not said, 'all', or its id
  const [draft, setDraft] = useState('');
  const [edit, setEdit] = useState(null);          // {id, text}
  const [busy, setBusy] = useState('');
  const [err, setErr] = useState('');

  const show = (data) => { setItems(data.items || []); setMax(data.max_chars || 300); setStores(data.stores || []); onCount?.(data.count || 0); };
  const load = () => ownerAPI.aiMemory().then(({ data }) => show(data)).catch(() => setItems((l) => l || []));
  // a line just written is read by FidClic IA now: what it changes appears under it
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const readNow = () => ownerAPI.readAiMemory().then(({ data }) => { if (alive.current) show(data); }).catch(() => {}).finally(() => onChange?.());
  useEffect(() => { load(); }, []);                 // eslint-disable-line react-hooks/exhaustive-deps

  const run = async (key, fn) => {
    setBusy(key); setErr('');
    try { await fn(); await load(); onChange?.(); if (key !== 'del' && !key.startsWith('store-')) readNow(); }
    catch (e) { setErr(e?.response?.data?.detail || "L'enregistrement a échoué."); }
    finally { setBusy(''); }
  };
  const add = (e) => { e.preventDefault(); if (draft.trim()) run('add', async () => { await ownerAPI.addAiMemory(draft.trim(), store); setDraft(''); setStore(''); }); };
  const choose = (id, s) => run(`store-${id}`, () => ownerAPI.chooseAiMemoryStore(id, s));
  const save = () => run(edit.id, async () => { await ownerAPI.editAiMemory(edit.id, edit.text.trim()); setEdit(null); });

  if (items === null) return <p className="flex items-center gap-2 text-[12.5px] text-[#64748B]"><Loader2 size={14} className="animate-spin" /> Chargement…</p>;
  return (
    <div data-testid="ai-memory">
      {items.length === 0 ? (
        <p className="rounded-xl bg-[#F8FAFF] px-3 py-2.5 text-[12.5px] text-[#64748B]">
          Rien pour l'instant. Dites-le dans le chat (« Retiens que je ferme le lundi ») ou écrivez-le ci-dessous.
        </p>
      ) : (
        <ul className="divide-y divide-[#F1F5F9]">
          {items.map((it) => (
            <li key={it.id} className="flex items-start gap-2 py-2">
              {edit?.id === it.id ? (
                <>
                  <input value={edit.text} maxLength={max} autoFocus aria-label="Nouveau texte"
                         onChange={(e) => setEdit({ ...edit, text: e.target.value })}
                         onKeyDown={(e) => { if (e.key === 'Enter') save(); if (e.key === 'Escape') setEdit(null); }}
                         className="min-w-0 flex-1 rounded-lg border border-[#DCE3EE] px-2.5 py-1.5 text-[13px] outline-none focus:border-[#2F6BFF]" />
                  <button type="button" onClick={save} disabled={!edit.text.trim() || busy === it.id} aria-label="Enregistrer"
                          className="rounded-md p-1.5 text-[#0F8B58] hover:bg-[#F1FBF5] disabled:opacity-50"><Check size={15} /></button>
                  <button type="button" onClick={() => setEdit(null)} aria-label="Annuler"
                          className="rounded-md p-1.5 text-[#64748B] hover:bg-[#F4F7FC]"><X size={15} /></button>
                </>
              ) : (
                <>
                  <div className="min-w-0 flex-1">
                    <p className="text-[13px] leading-snug text-[#0B1C3F]">{it.text}</p>
                    <p className="text-[11px] text-[#64748B]">
                      {it.source === 'vous' ? 'Ajouté par vous' : 'Retenu dans le chat'}{it.store_name ? ` · ${it.store_name}` : ''}
                    </p>
                    {it.ask_store && (
                      <div className="mt-1.5 rounded-lg border border-[#FCD9A5] bg-[#FFF9EE] px-2.5 py-2" data-testid="ai-memory-ask-store">
                        <p className="text-[12px] font-semibold text-[#92400E]">De quel établissement parle cette phrase ?</p>
                        <div className="mt-1.5 flex flex-wrap gap-1.5">
                          {[{ id: '', name: 'Tous' }, ...stores].map((s) => (
                            <button key={s.id || 'all'} type="button" disabled={busy === `store-${it.id}`} onClick={() => choose(it.id, s.id)}
                                    className="rounded-md border border-[#F1C27D] bg-white px-2 py-1 text-[11.5px] font-semibold text-[#92400E] hover:bg-[#FFF3DC] disabled:opacity-50">
                              {s.name}
                            </button>
                          ))}
                        </div>
                      </div>
                    )}
                    <ul className="mt-1 flex flex-wrap gap-1" data-testid="ai-memory-effects">
                      {(it.effects || []).map((e) => {
                        const [tone, Icon] = EFFECT[e.kind] || EFFECT.plain;
                        return (
                          <li key={e.text} className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-medium ${tone}`}>
                            <Icon size={11} className="shrink-0" /> {e.text}
                          </li>
                        );
                      })}
                      {it.reading && (
                        <li className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-[#64748B]">
                          <Loader2 size={11} className="animate-spin" /> FidClic IA lit cette phrase…
                        </li>
                      )}
                    </ul>
                  </div>
                  <button type="button" onClick={() => setEdit({ id: it.id, text: it.text })} aria-label={`Modifier « ${it.text} »`}
                          className="rounded-md p-1.5 text-[#64748B] hover:bg-[#F4F7FC]"><Pencil size={14} /></button>
                  <button type="button" disabled={busy === 'del'} aria-label={`Supprimer « ${it.text} »`}
                          onClick={() => run('del', () => ownerAPI.deleteAiMemory(it.id))}
                          className="rounded-md p-1.5 text-[#DC2626] hover:bg-[#FEF2F2] disabled:opacity-50"><Trash2 size={14} /></button>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
      <form onSubmit={add} className="mt-3 flex flex-wrap items-center gap-2">
        <input value={draft} onChange={(e) => setDraft(e.target.value)} maxLength={max}
               placeholder="Ex. : Le samedi est complet, je veux plus de monde le mardi…" aria-label="Ajouter ce que FidClic IA doit retenir"
               className="min-w-[200px] flex-1 rounded-lg border border-[#DCE3EE] px-3 py-2 text-[13px] outline-none focus:border-[#2F6BFF]" />
        {stores.length > 1 && (
          <select value={store} onChange={(e) => setStore(e.target.value)} aria-label="Établissement concerné"
                  className="max-w-[190px] rounded-lg border border-[#DCE3EE] bg-white px-2 py-2 text-[12.5px] text-[#334155] outline-none focus:border-[#2F6BFF]">
            <option value="">Quel établissement ?</option>
            <option value="all">Tous les établissements</option>
            {stores.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select>
        )}
        <button type="submit" disabled={!draft.trim() || busy === 'add'}
                className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-[#2F6BFF] px-3 py-2 text-[12.5px] font-semibold text-white hover:bg-[#2559DB] disabled:opacity-50">
          {busy === 'add' ? <Loader2 size={14} className="animate-spin" /> : <Plus size={14} />} Ajouter
        </button>
      </form>
      {err && <p role="alert" className="mt-2 text-[12px] text-[#DC2626]">{err}</p>}
    </div>
  );
}
