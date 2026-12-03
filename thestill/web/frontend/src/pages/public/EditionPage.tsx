// Spec #121 — the weekly editions for signed-in readers, outside the public
// site's layout (as HelpPage does for the help pages).
import { Link } from 'react-router-dom'
import '../../styles/public.css'
import Edition, { EditionIndex } from './Edition'

export default function EditionPage({ index = false }: { index?: boolean }) {
  return (
    <div className="public-theme" style={{ minHeight: '100vh' }}>
      <div className="ts-container" style={{ paddingTop: 24 }}>
        <Link to="/" className="ts-wordmark">
          thestill
        </Link>
      </div>
      {index ? <EditionIndex /> : <Edition />}
    </div>
  )
}
