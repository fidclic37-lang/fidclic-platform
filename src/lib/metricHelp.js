/**
 * Ce que veut dire chaque chiffre — l'aide « ? » de la plateforme
 * (components/InfoTip, user 2026-10-02).
 *
 * The texts are api/features/calculs.json: the same list the page « Comment
 * c'est calculé » and the Copilote read (user, 2026-12-09), so a figure is
 * never explained two ways. Each entry: t (name), what (c'est quoi), how
 * (comment c'est calculé), why (à quoi ça sert).
 * Keys are « page:figure » when a name means something else on another page.
 */
import H from '../../api/features/calculs.json';

export const help = (key, page) => (page && H[`${page}:${key}`]) || H[key] || null;
export default H;
