import type { Message } from '../../types'
import type { shell as en } from '../en/shell'

export const shell: Record<keyof typeof en, Message> = {
  'shell.projects': 'Projets',
  'shell.notifications': 'Notifications',
  'shell.settings': 'Paramètres',
  'shell.uploads': 'Imports',
  'shell.new': 'Nouveau',
  'shell.upload': 'Importer',
  'shell.account': 'Compte',
  'shell.profile': 'Profil',
  'shell.logout': 'Se déconnecter',
  'shell.logoutUploadsStop': {
    one: "{count} import va s'arrêter. Se déconnecter quand même ?",
    other: "{count} imports vont s'arrêter. Se déconnecter quand même ?",
  },
  'shell.expandSidebar': 'Déplier la barre latérale',
  'shell.collapseSidebar': 'Replier la barre latérale',
  'shell.collapse': 'Replier',
  'shell.search': 'Rechercher',
  'shell.hidePanel': 'Masquer le panneau',
  'shell.showPanel': 'Afficher le panneau',

  'shell.errorTitle': 'Une erreur est survenue',
  'shell.errorId': "Identifiant de l'erreur :",
  'shell.notFoundTitle': 'Page introuvable',
  'shell.notFoundBody': "La page que vous cherchez n'existe pas ou a été déplacée.",
  'shell.backHome': "Retour à l'accueil",

  'settings.title': 'Paramètres',
  'settings.backToProjects': 'Retour aux projets',
  'settings.sections': 'Sections des paramètres',
  'settings.section.account': 'Compte',
  'settings.section.instance': 'Instance',
  'settings.section.projects': 'Projets',
  'settings.nav.profile': 'Profil',
  'settings.nav.appearance': 'Apparence',
  'settings.nav.notifications': 'Notifications',
  'settings.nav.users': 'Utilisateurs',
  'settings.nav.storage': 'Stockage',
  'settings.nav.instanceSettings': "Paramètres de l'instance",
  'settings.nav.branding': 'Personnalisation',
}
