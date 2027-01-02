import { useContext, useEffect, useRef } from 'react'
import { useChatUI } from '@mozaiks/chat-ui/context/ChatUIContext'
import { NavigationContext } from '@mozaiks/chat-ui/providers/NavigationProvider'

// Preserve an editor only across a confirmed renewal. A matching user ID or
// identical claims alone cannot distinguish renewal from a new sign-in.
export function useStudioSessionKey() {
  const { user, config, loading, auth: adapter } = useChatUI()
  const navigationContext = useContext(NavigationContext)
  const auth = navigationContext?.navigation?.auth ?? config?.auth
  useEffect(() => adapter?.observeSessionRenewals?.(), [adapter])
  const current = useRef({ adapter, user, revision: 0 })
  const previous = current.current
  if (previous.adapter !== adapter || previous.user !== user) {
    const renewed = previous.adapter === adapter && adapter?.isSessionRenewal?.(previous.user, user) === true
    current.current = { adapter, user, revision: previous.revision + (renewed ? 0 : 1) }
  }
  return JSON.stringify({
    revision: current.current.revision, loading,
    principal: {
      id: user?.id, user_id: user?.user_id, sub: user?.sub, issuer: user?.iss || user?.issuer,
      app_id: user?.app_id, tenant_id: user?.tenant_id, workspace_id: user?.workspace_id,
      roles: user?.roles, role: user?.role, groups: user?.groups, scopes: user?.scopes,
      admin_entry: user?.admin_entry, scope: user?.scope, permissions: user?.permissions, is_admin: user?.is_admin === true,
    },
    app: { appId: config?.appId, app_id: config?.app_id, defaultAppId: config?.chat?.defaultAppId },
    auth: { required: auth?.required, enabled: auth?.runtime?.enabled, provider: auth?.runtime?.provider,
      local_development: auth?.runtime?.local_development, authority: auth?.frontend?.authority,
      discovery_url: auth?.frontend?.discovery_url, client_id: auth?.frontend?.client_id },
  })
}
