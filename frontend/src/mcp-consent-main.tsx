import { createRoot } from 'react-dom/client'
import './foundation-semantic-tokens.css'
import '@datarelay-labs/ui/styles.css'
import '@datarelay-labs/auth-ui/styles.css'
import './index.css'
import { NativeMcpConsentPage } from './components/auth/native-mcp-consent-page'

createRoot(document.getElementById('root')!).render(
  <div className="dark min-h-screen" data-dr-theme="dark">
    <NativeMcpConsentPage />
  </div>,
)
