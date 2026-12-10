/**
 * The chat of FidClic IA, made readable (user, 2026-12-10: « ye response is not
 * very structured, samajhne mein mushkil hogi owner ko »). The model writes
 * light Markdown; shown raw, the owner read « **874 clients** … - Google Wallet:
 * 163 - Samsung… » in one block, because the browser's translator joins the
 * lines of a single text. Here it becomes real paragraphs and lists.
 * Pure functions, no HTML: nothing a message says can become markup.
 */
const ITEM = /^\s*(?:[-•*–·]|(\d{1,2})[.)])\s+(.*)$/;

// « …: - **A** : 1 - **B** : 2 » on one line: one line each
function unrolled(line) {
  const marks = line.match(/\s[-•]\s+(?=\*\*)/g) || [];
  return marks.length >= 2 ? line.split(/\s+(?=[-•]\s+\*\*)/) : [line];
}

/** [{ type: 'p', text } | { type: 'list', ordered, items: [text] }] */
export function blocks(text) {
  const out = [];
  let open = false;                                   // an empty line ends a list
  String(text ?? '').replace(/\r/g, '').split('\n').flatMap(unrolled).forEach((raw) => {
    const line = raw.trim();
    if (!line) { open = false; return; }
    const m = line.match(ITEM);
    if (m && m[2].trim()) {
      const ordered = m[1] != null;
      const last = out[out.length - 1];
      if (open && last?.type === 'list' && last.ordered === ordered) last.items.push(m[2].trim());
      else out.push({ type: 'list', ordered, items: [m[2].trim()] });
      open = true;
      return;
    }
    open = false;
    const head = line.match(/^#{1,6}\s+(.*)$/);
    out.push({ type: 'p', text: head ? `**${head[1].replace(/\*\*/g, '')}**` : line });
  });
  return out;
}

const escapeRe = (t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** [{ text, bold?, name? }] — `names`: proper names, which no translator touches. */
export function inline(text, names = []) {
  const out = [];
  const known = names.filter((n) => n && n.length >= 4).sort((a, b) => b.length - a.length).map(escapeRe);
  const rx = known.length ? new RegExp(`(?<![\\p{L}\\p{N}])(${known.join('|')})(?![\\p{L}\\p{N}])`, 'giu') : null;
  const push = (t, bold) => {
    if (!t) return;
    (rx ? t.split(rx) : [t]).forEach((part, i) => {
      if (part) out.push({ text: part, ...(bold ? { bold: true } : {}), ...(rx && i % 2 ? { name: true } : {}) });
    });
  };
  String(text ?? '').split(/\*\*(.+?)\*\*/).forEach((part, i) => push(part.replace(/\*\*/g, ''), i % 2 === 1));
  return out;
}

export const plain = (text) => String(text ?? '').replace(/\*\*/g, '');

/* Is this message in French? The merchant's own words are shown as typed when
   they are not (« impact fidclic » came back « fidclic impact », 2026-12-09) —
   but a French question must follow the page's language like its answer
   (user, 2026-12-10). */
const FR = new Set(('le la les l un une des du de d au aux et ou est sont ont avons suis quel quelle quels quelles qui que qu quoi '
  + 'comment combien pourquoi quand où mes mon ma nos notre vos votre ce cet cette ces c j je tu il elle nous vous ils '
  + 'dans sur avec sans pour par plus moins moi fais faire fait peux peut aujourd hui hier demain mois semaine jour jours '
  + 'dernier derniers dernière dernières chiffre affaires visites ventes clients campagnes automatisations lesquelles '
  + 'anniversaire anniversaires bonjour merci oui non relancer augmenter analyser proposer ramener offrir proposez').split(' '));
const EN = new Set(('the a an is are was were what which who how many much my your our their this that these those me i you we they '
  + 'in on of for from to with without and or not do does did can could show tell give last next week month today yesterday '
  + 'customers sales visits have has it').split(' '));

export function looksFrench(text) {
  const t = String(text ?? '').toLowerCase();
  const words = t.match(/\p{L}+/gu) || [];
  const fr = words.filter((w) => FR.has(w)).length + (/[àâçéèêëîïôùûœ]/.test(t) ? 1 : 0);
  const en = words.filter((w) => EN.has(w)).length;
  return fr > 0 && fr > en;
}
