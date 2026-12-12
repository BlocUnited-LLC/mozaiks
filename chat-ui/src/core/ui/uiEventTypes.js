// ==============================================================================
// FILE: chat-ui/src/core/ui/uiEventTypes.js
// DESCRIPTION: Typed event contract for the ui.* WebSocket event namespace.
//
// These constants are the frontend side of the L2 event contract defined on the
// Python side in mozaiksai/core/transport/ui_events.py.  Keep both files in
// sync whenever the contract changes.
// ==============================================================================

// ---------------------------------------------------------------------------
// Outbound event types (Python → frontend)
// ---------------------------------------------------------------------------

/** Render a named UI component inside the chat stream or artifact panel. */
export const UI_RENDER = 'ui.render';

/** Patch an already-rendered component's payload without re-mounting it. */
export const UI_UPDATE = 'ui.update';

/** Tear down a rendered component. */
export const UI_DISMISS = 'ui.dismiss';
