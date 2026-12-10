import type { Metadata } from "next"
import { AuthBrandingHeader } from "@/components/auth/auth-branding-header"
import { cookies, headers } from "next/headers"
import { getServerBranding } from "@/lib/branding-server"
import { LOCALE_COOKIE, resolveRequestLocale, type Locale } from "@/lib/i18n/locales"
import { translate } from "@/lib/i18n/translate"

// A static "FreeFrame — Auth" here overrode the root layout's title, so the
// sign-in tab named the product no matter how the instance was branded. The
// name is resolved on the server for the same reason it is in the root layout:
// the tab is readable before any script has run.
export async function generateMetadata(): Promise<Metadata> {
  const [branding, locale] = await Promise.all([getServerBranding(), requestLocale()])
  return { title: translate(locale, "auth.pageTitle", { org: branding?.org_name || "FreeFrame" }) }
}

/** The viewer's saved language, else their browser's, as the root layout reads it. */
async function requestLocale(): Promise<Locale> {
  const [cookieStore, headerList] = await Promise.all([cookies(), headers()])
  return resolveRequestLocale(cookieStore.get(LOCALE_COOKIE)?.value, headerList.get("accept-language"))
}

export default async function AuthLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const locale = await requestLocale()
  return (
    <div className="relative min-h-screen bg-bg-primary flex flex-col items-center justify-center px-4">
      {/* Subtle radial glow */}
      <div className="pointer-events-none absolute inset-0 overflow-hidden">
        <div className="absolute left-1/2 top-1/3 -translate-x-1/2 -translate-y-1/2 h-[600px] w-[600px] rounded-full bg-accent/[0.04] blur-[120px]" />
      </div>

      {/* Branding header — shown on every auth screen (login, setup, invite) */}
      <AuthBrandingHeader />

      {/* Card */}
      <div className="relative w-full max-w-sm rounded-xl border border-border bg-bg-secondary/50 backdrop-blur-sm p-6 shadow-xl animate-fade-in">
        {children}
      </div>

      {/* Footer */}
      <p className="relative mt-8 text-2xs text-text-tertiary">
        {translate(locale, "auth.footer")}
      </p>
    </div>
  )
}
