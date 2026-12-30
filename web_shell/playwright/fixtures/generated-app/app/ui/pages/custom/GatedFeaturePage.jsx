import { useState } from 'react'
import { isEntitlementRequiredError, moduleAction } from '../../lib/moduleApi.js'

export default function GatedFeaturePage() {
  const [message, setMessage] = useState('')
  async function generate() {
    try {
      await moduleAction('premium_reports', 'generate_report', { period: 'monthly' })
      setMessage('Report generated.')
    } catch (error) {
      if (isEntitlementRequiredError(error)) return
      setMessage(error.message)
    }
  }
  return <main>
    <label>Notes<input name="notes" /></label>
    <button type="button" onClick={generate}>Generate report</button>
    <p role="status">{message}</p>
  </main>
}
