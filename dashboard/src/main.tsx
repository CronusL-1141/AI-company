import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { loadInitialLanguage } from '@/i18n'

// An update replaces the page files this tab was opened with, so a page opened later
// cannot load its code. Opening the new Dashboard fixes it; only once a minute, so a
// file that is really missing ends in the page's error message instead of a loop.
const RELOADED_AT = 'ai-team-os:reloaded-for-update'
window.addEventListener('vite:preloadError', (event) => {
  if (Date.now() - Number(sessionStorage.getItem(RELOADED_AT)) < 60_000) return
  sessionStorage.setItem(RELOADED_AT, String(Date.now()))
  event.preventDefault()
  window.location.reload()
})

void loadInitialLanguage().then(() => {
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  )
})
