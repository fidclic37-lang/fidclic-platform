// Where an owner whose sign-up isn't finished belongs (features/onboarding.py):
// "verify" → the e-mail/SMS code, "company" → step 2, "plan" → step 3. null once the trial has started, and
// for every other role.
export const onboardingPath = (user) => {
  if (user?.role !== 'business_owner') return null;
  if (user.onboarding_status === 'verify') return '/onboarding/verification';
  if (user.onboarding_status === 'company') return '/onboarding/entreprise';
  if (user.onboarding_status === 'plan') return '/onboarding/formule';
  // A shop created by FidClic's team: the owner accepts the CGU / DPA first
  // (the server never sets needs_terms for the super admin's « Accéder au compte »).
  if (user.needs_terms && !user.view_as) return '/onboarding/conditions';
  return null;
};
