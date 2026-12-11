import React from 'react';
import { Sparkles } from 'lucide-react';

/** FidClic IA wrote this text and nobody has changed it yet (user, 2026-12-10). */
export default function AiWritten() {
  return (
    <p data-testid="ai-written" className="mt-1 flex items-center gap-1.5 text-[12.5px] font-medium text-[#B45309]">
      <Sparkles size={14} className="shrink-0" /> Message écrit par FidClic IA : relisez-le avant de l'envoyer.
    </p>
  );
}
