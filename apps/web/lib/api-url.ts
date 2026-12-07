import { API_URL } from '@/lib/auth-transport'

/**
 * The API hands out some URLs as a path on its own host (a linked video is
 * streamed from `/stream/linked/...`). The browser needs the host in front.
 */
export function absoluteApiUrl(url: string): string {
  return url.startsWith('/') && !url.startsWith('//') ? `${API_URL}${url}` : url
}
