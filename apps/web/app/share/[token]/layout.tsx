import type { Metadata } from 'next'
import { headers } from 'next/headers'
import { getServerBranding } from '@/lib/branding-server'
import { INTERNAL_API_URL, SERVER_FETCH_TIMEOUT_MS } from '@/lib/server-api'

// Link previews (Slack, iMessage, social) read the tags in the HTML a crawler
// is served, and the share page itself is a client component. So the title and
// image are resolved here, on the server, from the same endpoint the page uses.
// Anything that needs a password or a sign-in reveals nothing about the project.
// Never `log_open`: a crawler's request is not a visit.

const PUBLIC_API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'

export async function generateMetadata({
  params,
}: {
  params: Promise<{ token: string }>
}): Promise<Metadata> {
  try {
    const { token } = await params
    const requestHeaders = await headers()
    const visitorIp =
      requestHeaders.get('x-real-ip') ??
      requestHeaders.get('x-forwarded-for')?.split(',').pop()?.trim() ??
      undefined

    const [branding, response] = await Promise.all([
      getServerBranding(),
      fetch(`${INTERNAL_API_URL}/share/${encodeURIComponent(token)}`, {
        cache: 'no-store',
        signal: AbortSignal.timeout(SERVER_FETCH_TIMEOUT_MS),
        headers: visitorIp ? { 'x-real-ip': visitorIp } : undefined,
      }),
    ])
    if (!response.ok) return {}
    const link = await response.json()
    const orgName = branding?.org_name || 'FreeFrame'

    if (link.requires_password || link.requires_auth) return { title: orgName }

    const name = link.title || link.asset?.name || link.folder_name || link.project_name
    const title = name ? `${name} · ${orgName}` : orgName

    // The crawler loads the image from the browser-facing API address, which on
    // a production install is a path (`/api`) on the page's own host.
    const host = (requestHeaders.get('x-forwarded-host') ?? requestHeaders.get('host'))
      ?.split(',')[0]
      .trim()
    const forwardedProto = requestHeaders.get('x-forwarded-proto')?.split(',')[0].trim()
    const proto = forwardedProto === 'http' || forwardedProto === 'https' ? forwardedProto : 'https'
    // `preview_image` says what the image route answers with: the asset's own
    // thumbnail for an asset link, else the project logo, else nothing (404).
    const previewImage: 'thumbnail' | 'logo' | null = link.preview_image ?? null
    const image =
      previewImage && host
        ? new URL(
            `${PUBLIC_API_URL}/share/${encodeURIComponent(token)}/preview-image`,
            `${proto}://${host}`,
          ).toString()
        : undefined

    return {
      title,
      openGraph: {
        title,
        ...(link.description ? { description: link.description } : {}),
        ...(image ? { images: [image] } : {}),
      },
      // A thumbnail is a frame of the asset: worth the wide card. A logo is not.
      twitter: { card: image && previewImage === 'thumbnail' ? 'summary_large_image' : 'summary' },
    }
  } catch {
    return {}
  }
}

export default function ShareLayout({ children }: { children: React.ReactNode }) {
  return children
}
