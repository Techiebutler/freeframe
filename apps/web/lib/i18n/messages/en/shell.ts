import type { Catalog } from '../../types'

/** The dashboard frame: sidebar, header, settings frame and the error pages. */
export const shell = {
  'shell.projects': 'Projects',
  'shell.notifications': 'Notifications',
  'shell.settings': 'Settings',
  'shell.uploads': 'Uploads',
  'shell.new': 'New',
  'shell.upload': 'Upload',
  'shell.account': 'Account',
  'shell.profile': 'Profile',
  'shell.logout': 'Log out',
  'shell.logoutUploadsStop': {
    one: '{count} upload will stop. Log out anyway?',
    other: '{count} uploads will stop. Log out anyway?',
  },
  'shell.expandSidebar': 'Expand sidebar',
  'shell.collapseSidebar': 'Collapse sidebar',
  'shell.collapse': 'Collapse',
  'shell.search': 'Search',
  'shell.hidePanel': 'Hide panel',
  'shell.showPanel': 'Show panel',

  'shell.errorTitle': 'Something went wrong',
  'shell.errorId': 'Error ID:',
  'shell.notFoundTitle': 'Page not found',
  'shell.notFoundBody': "The page you're looking for doesn't exist or has been moved.",
  'shell.backHome': 'Back to home',

  'settings.title': 'Settings',
  'settings.backToProjects': 'Back to projects',
  'settings.sections': 'Settings sections',
  'settings.section.account': 'Account',
  'settings.section.instance': 'Instance',
  'settings.section.projects': 'Projects',
  'settings.nav.profile': 'Profile',
  'settings.nav.appearance': 'Appearance',
  'settings.nav.notifications': 'Notifications',
  'settings.nav.users': 'Users',
  'settings.nav.storage': 'Storage',
  'settings.nav.instanceSettings': 'Instance settings',
  'settings.nav.branding': 'Branding',
} satisfies Catalog
