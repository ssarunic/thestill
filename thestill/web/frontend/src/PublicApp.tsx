// Spec #94 — the route tree a signed-out visitor sees in multi-user mode.
// Public pages render inside PublicLayout; every other path asks for
// sign-in and comes back afterwards. No player, inbox or per-user hooks
// are mounted here.
import { lazy, Suspense } from 'react'
import { Navigate, Route, Routes, useLocation } from 'react-router-dom'
import PublicLayout from './components/public/PublicLayout'
import PublicPageViews from './analytics/PublicPageViews'
import { EntityPage, Edition, EditionIndex, Episode, Help, Landing, Show, TopChart } from './pages/public/registry'

const Legal = lazy(() => import('./pages/public/Legal'))
const NotFound = lazy(() => import('./pages/public/NotFound'))
const Login = lazy(() => import('./pages/Login'))

function SignInRedirect() {
  const location = useLocation()
  return <Navigate to={`/login?next=${encodeURIComponent(location.pathname + location.search + location.hash)}`} replace />
}

export default function PublicApp() {
  return (
    <>
    <PublicPageViews />
    <Routes>
      <Route
        path="/login"
        element={
          <Suspense fallback={null}>
            <Login />
          </Suspense>
        }
      />
      <Route element={<PublicLayout />}>
        {[
          ['/', <Landing />],
          ['/top', <TopChart />],
          ['/podcasts/:podcastSlug', <Show />],
          ['/podcasts/:podcastSlug/episodes/:episodeSlug', <Episode />],
          ['/entities/:entityType/:slug', <EntityPage />],
          ['/terms', <Legal doc="terms" />],
          ['/privacy', <Legal doc="privacy" />],
          ['/claude', <Help doc="claude" />],
          ['/how-this-is-made', <Help doc="how-this-is-made" />],
          ['/who-said-what', <EditionIndex />],
          ['/who-said-what/:series', <EditionIndex />],
          ['/who-said-what/:series/:date', <Edition />],
        ].map(([path, element]) => (
          <Route key={path as string} path={path as string} element={<Suspense fallback={null}>{element}</Suspense>} />
        ))}
        {/* Signed-in areas: ask for sign-in, then come back. /oauth/consent
            (spec #109) keeps its #request= fragment through the round trip. */}
        {['/inbox', '/briefings/*', '/search', '/settings', '/episodes', '/status', '/queue', '/failed', '/analytics', '/podcasts', '/oauth/consent', '/report'].map((path) => (
          <Route key={path} path={path} element={<SignInRedirect />} />
        ))}
        <Route
          path="*"
          element={
            <Suspense fallback={null}>
              <NotFound />
            </Suspense>
          }
        />
      </Route>
    </Routes>
    </>
  )
}
