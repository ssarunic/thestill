import { createContext, useContext, useState, useEffect, useCallback, ReactNode } from 'react'
import { safeNextPath } from '../utils/safeNext'
import { resetAnalytics } from '../analytics/client'
import { apiErrorMessage } from '../api/errors'
import { readErrorBody, readJson } from '../api/http'

// User type matching backend model
export interface User {
  id: string
  email: string
  name: string | null
  picture: string | null
  created_at: string
  last_login_at: string | null
  region: string | null
  region_locked: boolean
  is_admin: boolean
  // Spec #95 — the Settings switch for usage events.
  usage_analytics_enabled?: boolean
  // Spec #118 — the Settings switch "Product tips by email".
  product_tips_email_enabled?: boolean
}

// Auth status response from /auth/status
interface AuthStatus {
  multi_user: boolean
  authenticated: boolean
  user: User | null
  // Spec #51 capability flag: false when EMAIL_PROVIDER=none, hiding the
  // briefing email-delivery checkbox in settings.
  email_delivery_available?: boolean
  // Spec #94: signed-out visitors get the public site (PUBLIC_PAGES_ENABLED).
  public_pages?: boolean
  // Spec #95: usage events exist (shows the Settings switch), and the key
  // this reader's app initialises with — null when off, opted out or GPC.
  usage_analytics_available?: boolean
  analytics?: { key: string } | null
  // Spec #118: welcome and product-tips emails can be sent here (shows the
  // Settings switch and the sign-in page's line about tips).
  product_tips_email_available?: boolean
  // Spec #104: the session belongs to a suspended or banned account — it
  // reads as signed out, and /login says why (with the operator contact).
  account_disabled?: boolean
  admin_contact_email?: string | null
  // Spec #110: the named permissions this session holds (e.g.
  // "transcript.edit"). Entry points check ``can(permission)``, not
  // ``isAdmin``, so a moderator role later changes nothing here.
  permissions?: string[]
}

/** Spec #110 — the named permissions the app knows about. */
export type Permission = 'transcript.edit' | 'drift.align' | 'drift.align.unverified'

interface AuthContextType {
  user: User | null
  isLoading: boolean
  isMultiUser: boolean
  isAuthenticated: boolean
  // Spec #94 — a signed-out visitor in multi-user mode (false while the
  // auth status is still loading, and always false in single-user mode).
  isAnonymous: boolean
  isAdmin: boolean
  // Spec #110 — whether the session holds a named permission.
  can: (permission: Permission) => boolean
  emailDeliveryAvailable: boolean
  // Spec #95 — see AuthStatus.
  usageAnalyticsAvailable: boolean
  analyticsKey: string | null
  // Spec #118 — see AuthStatus.
  productTipsEmailAvailable: boolean
  // Spec #104 — see AuthStatus.
  accountDisabled: boolean
  adminContactEmail: string | null
  // ``next``: same-origin path to return to after sign-in (spec #94).
  login: (next?: string) => void
  logout: () => Promise<void>
  refreshAuth: () => Promise<void>
  updateRegion: (region: string | null) => Promise<void>
  updateUsageAnalytics: (enabled: boolean) => Promise<void>
  updateProductTipsEmail: (enabled: boolean) => Promise<void>
}

const AuthContext = createContext<AuthContextType | null>(null)

const AUTH_BASE = '/api/auth'

export function AuthProvider({
  children,
  initialViewer,
}: {
  children: ReactNode
  // Spec #105 — the server wrote this page for a signed-out visitor (its
  // data block says so). The public site renders from the first frame;
  // /api/auth/status then only confirms it, or switches to the app.
  initialViewer?: 'anonymous'
}) {
  const anonymous = initialViewer === 'anonymous'
  const [user, setUser] = useState<User | null>(null)
  const [isLoading, setIsLoading] = useState(!anonymous)
  const [isMultiUser, setIsMultiUser] = useState(anonymous)
  const [emailDeliveryAvailable, setEmailDeliveryAvailable] = useState(false)
  const [publicPages, setPublicPages] = useState(anonymous)
  const [usageAnalyticsAvailable, setUsageAnalyticsAvailable] = useState(false)
  const [analyticsKey, setAnalyticsKey] = useState<string | null>(null)
  const [productTipsEmailAvailable, setProductTipsEmailAvailable] = useState(false)
  const [accountDisabled, setAccountDisabled] = useState(false)
  const [adminContactEmail, setAdminContactEmail] = useState<string | null>(null)
  const [permissions, setPermissions] = useState<string[]>([])

  const refreshAuth = useCallback(async () => {
    try {
      const response = await fetch(`${AUTH_BASE}/status`, { credentials: 'include' })
      if (!response.ok) {
        throw new Error('Failed to fetch auth status')
      }
      const authStatus = await response.json() as AuthStatus

      setIsMultiUser(authStatus.multi_user)
      setUser(authStatus.user)
      setEmailDeliveryAvailable(authStatus.email_delivery_available === true)
      setPublicPages(authStatus.public_pages === true)
      setUsageAnalyticsAvailable(authStatus.usage_analytics_available === true)
      setAnalyticsKey(authStatus.analytics?.key ?? null)
      setProductTipsEmailAvailable(authStatus.product_tips_email_available === true)
      setAccountDisabled(authStatus.account_disabled === true)
      setAdminContactEmail(authStatus.admin_contact_email ?? null)
      setPermissions(Array.isArray(authStatus.permissions) ? authStatus.permissions : [])
    } catch (error) {
      console.error('Auth status check failed:', error)
      setUser(null)
      setPermissions([])
    } finally {
      setIsLoading(false)
    }
  }, [])

  // PATCH /me changes only the fields sent.
  const patchMe = useCallback(async (fields: Record<string, unknown>, what: string) => {
    const response = await fetch(`${AUTH_BASE}/me`, {
      method: 'PATCH',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(fields),
    })
    if (!response.ok) {
      const body = await readErrorBody(response)
      throw new Error(body ? apiErrorMessage(body, response.status) : `Failed to update ${what} (${response.status})`)
    }
    const body = await readJson<{ user?: User } | null>(response)
    if (body?.user) {
      setUser(body.user)
    }
  }, [])

  const updateRegion = useCallback(
    (region: string | null) => patchMe({ region }, 'region'),
    [patchMe],
  )

  // Spec #95 — the status decides whether this reader gets a key, so re-read
  // it after the switch flips; AnalyticsBridge then starts or stops.
  const updateUsageAnalytics = useCallback(
    async (enabled: boolean) => {
      await patchMe({ usage_analytics_enabled: enabled }, 'usage events')
      await refreshAuth()
    },
    [patchMe, refreshAuth],
  )

  // Spec #118 — PATCH returns the updated user, so no status re-read.
  const updateProductTipsEmail = useCallback(
    (enabled: boolean) => patchMe({ product_tips_email_enabled: enabled }, 'product tips'),
    [patchMe],
  )

  // Check auth status on mount
  useEffect(() => {
    // Fetch-on-mount: every setState in refreshAuth runs after an await, so
    // nothing updates synchronously inside this effect.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    refreshAuth()
  }, [refreshAuth])

  const login = useCallback((next?: string) => {
    // Redirect to Google OAuth login; the server validates ``next`` again
    // and returns here after the callback.
    const safe = safeNextPath(next)
    window.location.href = `${AUTH_BASE}/google/login${safe ? `?next=${encodeURIComponent(safe)}` : ''}`
  }, [])

  const logout = useCallback(async () => {
    try {
      await fetch(`${AUTH_BASE}/logout`, { method: 'POST' })
      resetAnalytics()
      setUser(null)
      setAnalyticsKey(null)
      setPermissions([])
      // In multi-user mode, redirect to login page after logout
      if (isMultiUser) {
        window.location.href = '/login'
      }
    } catch (error) {
      console.error('Logout failed:', error)
    }
  }, [isMultiUser])

  const isAuthenticated = user !== null
  // A signed-out visitor who gets the public site; with public pages off
  // they stay on the sign-in wall like before spec #94.
  const isAnonymous = !isLoading && isMultiUser && !isAuthenticated && publicPages
  // Single-user mode: the local user is always the operator (admin), even if
  // the stored flag is unset on a pre-existing database. In multi-user mode,
  // admin is gated on the server-provided is_admin flag.
  const isAdmin = isMultiUser ? user?.is_admin === true : true
  // Spec #110 — the server lists the session's permissions; the app never
  // derives one from ``isAdmin`` so the two can diverge later (moderators).
  const can = useCallback((permission: Permission) => permissions.includes(permission), [permissions])

  return (
    <AuthContext.Provider
      value={{
        user,
        isLoading,
        isMultiUser,
        isAuthenticated,
        isAnonymous,
        isAdmin,
        can,
        emailDeliveryAvailable,
        usageAnalyticsAvailable,
        analyticsKey,
        productTipsEmailAvailable,
        accountDisabled,
        adminContactEmail,
        login,
        logout,
        refreshAuth,
        updateRegion,
        updateUsageAnalytics,
        updateProductTipsEmail,
      }}
    >
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const context = useContext(AuthContext)
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider')
  }
  return context
}

// For providers that also render outside an AuthProvider (isolated tests):
// null instead of a throw.
export function useOptionalAuth(): AuthContextType | null {
  return useContext(AuthContext)
}
