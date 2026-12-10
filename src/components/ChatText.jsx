import React from 'react';
import { useTranslation } from 'react-i18next';
import { blocks, inline, plain } from '../lib/chatText';
import { protectedNames } from '../lib/translator';

/* One line of a message: bold, and the shop's own names kept out of the
   browser's translator (« ROYAL TRIM LIBERTÉ » read « FREEDOM »). Read in
   another language through FidClic, a line stays whole: cut at each bold
   word, it would be translated in pieces. */
export function ChatLine({ text }) {
  const { i18n } = useTranslation();
  if (!String(i18n.language || 'fr').startsWith('fr')) return plain(text);
  return inline(text, protectedNames()).map((p, i) => {
    const said = p.name ? <span translate="no" className="notranslate">{p.text}</span> : p.text;
    return p.bold ? <strong key={i} className="font-bold text-[#0B1C3F]">{said}</strong>
      : <React.Fragment key={i}>{said}</React.Fragment>;
  });
}

export default function ChatText({ text }) {
  return (
    <div data-testid="chat-answer" className="space-y-1.5">
      {blocks(text).map((b, i) => (b.type === 'p'
        ? <p key={i}><ChatLine text={b.text} /></p>
        : React.createElement(b.ordered ? 'ol' : 'ul', { key: i, className: `space-y-1 pl-4 ${b.ordered ? 'list-decimal' : 'list-disc'} marker:text-[#2F6BFF]` },
          b.items.map((t, j) => <li key={j}><ChatLine text={t} /></li>))))}
    </div>
  );
}
