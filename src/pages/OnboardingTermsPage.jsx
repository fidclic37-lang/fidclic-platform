import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ShieldCheck } from 'lucide-react';
import { useAuth } from '../contexts/AuthContext';
import { onboardingAPI } from '../lib/api';
import { LEGAL_LINKS } from '../lib/legal';

/**
 * OnboardingTermsPage — /onboarding/conditions
 *
 * The first login of an owner whose shop FidClic's team created from the
 * super admin (« Ajouter un commerce »): the sign-up's CGU / Confidentialité
 * / DPA checkbox, which the team cannot tick for them. Nothing else opens
 * until it is accepted (lib/onboarding.js → needs_terms); the server keeps
 * the date and the version (features/onboarding.accept_terms).
 */
export default function OnboardingTermsPage() {
  const { user, checkAuth, logout } = useAuth();
  const navigate = useNavigate();
  const [ok, setOk] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  const submit = async (e) => {
    e.preventDefault();
    if (!ok) return setErr('Cochez la case pour continuer.');
    setBusy(true); setErr('');
    try {
      await onboardingAPI.acceptTerms();
      await checkAuth();
      navigate('/dashboard', { replace: true });
    } catch (ex) {
      setErr(ex?.response?.data?.detail || 'Enregistrement impossible. Réessayez.');
    } finally { setBusy(false); }
  };

  const link = (href, label) => <a href={href} target="_blank" rel="noreferrer" className="font-medium text-[#0B1C3F] underline">{label}</a>;

  return (
    <div className="flex min-h-screen items-center justify-center bg-[#F5F8FF] p-4">
      <form onSubmit={submit} className="w-full max-w-[520px] rounded-3xl border border-[#E3E9F4] bg-white p-8 shadow-sm" data-testid="terms-page">
        <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-2xl bg-[#EEF4FF] text-[#2F6BFF]"><ShieldCheck size={24} /></div>
        <h1 className="text-[24px] font-extrabold tracking-[-0.01em] text-[#0B1C3F]">Bienvenue{user?.first_name ? `, ${user.first_name}` : ''} !</h1>
        <p className="mt-2 text-[14.5px] leading-relaxed text-[#4B5C7A]">
          L'équipe FidClic a préparé votre espace{user?.tenant_name ? <> pour <b className="notranslate" translate="no">{user.tenant_name}</b></> : null}.
          Avant de commencer, merci de lire et d'accepter nos conditions.
        </p>
        <label className="mt-6 flex cursor-pointer items-start gap-2.5 text-[13.5px] leading-relaxed text-[#4B5C7A]">
          <input type="checkbox" checked={ok} onChange={(e) => { setOk(e.target.checked); setErr(''); }} data-testid="terms-check"
                 className="mt-0.5 h-4 w-4 shrink-0 rounded border-[#D6D3D1] accent-[#2F6BFF]" />
          <span>
            J'accepte les {link(LEGAL_LINKS.cgu, 'Conditions Générales')}, {link(LEGAL_LINKS.privacy, 'la Politique de Confidentialité')} et{' '}
            {link(LEGAL_LINKS.dpa, 'le Contrat de Sous-traitance (DPA)')} de FidClic.
          </span>
        </label>
        {err && <p className="mt-3 text-[13px] text-[#C0392B]">{err}</p>}
        <button type="submit" disabled={busy} className="mt-6 w-full rounded-full bg-[#2F6BFF] py-3 text-[15px] font-semibold text-white disabled:opacity-50">
          {busy ? '…' : 'Accepter et continuer'}
        </button>
        <button type="button" onClick={logout} className="mt-3 w-full text-center text-[12.5px] text-[#8B95A8] hover:underline">Se déconnecter</button>
      </form>
    </div>
  );
}
