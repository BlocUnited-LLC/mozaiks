import { useRef } from 'react';
import { useChatUI } from '../../context/ChatUIContext';
import { useNavigation } from '../../providers/NavigationProvider';
import BrowserConsoleBridge from './BrowserConsoleBridge.jsx';

/** Connect console diagnostics only after trusted shell and actor bootstrap. */
export default function ShellConsoleBridge({ endpointUrl, metadata = {} }) {
  const { user, auth, config, loading, initialized } = useChatUI();
  const { navigation, loading: navigationLoading } = useNavigation();
  const authority = useRef({ user, auth, revision: 0 });
  if (authority.current.user !== user || authority.current.auth !== auth) {
    authority.current = { user, auth, revision: authority.current.revision + 1 };
  }
  const actorId = user && typeof user === 'object' ? user.id || user.user_id || user.sub : null;
  const appId = navigation?.appId;
  const consistentApp = !navigation?.appId || !config?.chat?.defaultAppId
    || navigation.appId === config.chat.defaultAppId;
  const actorKnown = user === null || (typeof actorId === 'string' && !!actorId.trim());
  const ready = !loading && initialized === true && !navigationLoading
    && typeof appId === 'string' && !!appId.trim() && consistentApp && actorKnown;
  // Internal authority key: never sent as log metadata, and contains no credential.
  const scopeKey = ready ? JSON.stringify([
    appId, actorId, navigation?.auth || null, authority.current.revision,
  ]) : null;

  return <BrowserConsoleBridge
    endpointUrl={endpointUrl}
    metadata={{ ...metadata, app_id: appId || null }}
    enabled={ready && navigation?.client_console_bridge_enabled === true}
    scopeKey={scopeKey}
  />;
}
