import { useContext, useRef } from 'react'
import { useChatUI } from '@mozaiks/chat-ui/context/ChatUIContext'
import { NavigationContext } from '@mozaiks/chat-ui/providers/NavigationProvider'

// Match the shell's trusted-user replacement lifetime without putting credentials in state.
export function useStudioSessionKey() {
  const { user, config, loading } = useChatUI()
  const navigationContext = useContext(NavigationContext)
  const auth = navigationContext?.navigation?.auth ?? config?.auth
  const current = useRef({ user, revision: 0 })
  if (current.current.user !== user) current.current = { user, revision: current.current.revision + 1 }
  return JSON.stringify({
    revision: current.current.revision, loading,
    principal: {
      id: user?.id, user_id: user?.user_id, sub: user?.sub, issuer: user?.iss || user?.issuer,
      app_id: user?.app_id, tenant_id: user?.tenant_id, workspace_id: user?.workspace_id,
      roles: user?.roles, role: user?.role, groups: user?.groups, scopes: user?.scopes,
      scope: user?.scope, permissions: user?.permissions, is_admin: user?.is_admin === true,
    },
    app: { appId: config?.appId, app_id: config?.app_id, defaultAppId: config?.chat?.defaultAppId },
    auth: { required: auth?.required, enabled: auth?.runtime?.enabled, provider: auth?.runtime?.provider,
      local_development: auth?.runtime?.local_development, authority: auth?.frontend?.authority,
      discovery_url: auth?.frontend?.discovery_url, client_id: auth?.frontend?.client_id },
  })
}
