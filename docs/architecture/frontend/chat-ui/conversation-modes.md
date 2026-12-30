# Conversation Modes

Every session in Mozaiks operates in one of two conversation modes. The mode controls what kind of chat the user is having, which layout is used, and which message cache is active.

---

## The two modes

### `ask` mode

A lightweight, general-purpose Q&A conversation — think of it like a floating assistant that can answer questions about anything related to the user's context. There is no artifact panel, no structured workflow, and no visual output beyond the chat messages themselves.

- Layout is always `full` (chat takes 100% of the screen)
- The artifact panel is hidden
- Messages are stored in `askMessages` in context
- Driven by the `GeneralChatSessions` collection on the backend

### `workflow` mode

A structured agentic run. The user is working through a defined workflow — a multi-agent process that produces visual output (a form, a table, a card, a composite artifact). The artifact panel is open alongside the chat.

- Default layout is `split` (chat 50% + artifact 50%)
- The artifact panel is visible and receives streaming updates
- Messages are stored in `workflowMessages` in context
- Driven by the `ChatSessions` collection and the workflow runtime runner on the backend

---

## How the mode is set

The mode is stored in `ChatUIContext` as `conversationMode` and persisted to `localStorage` under `mozaiks.conversation_mode` so it survives page reloads.

### Initial mode on first load

The bootstrap effect in ChatPage determines the starting mode using this priority:

1. **URL query param** — `?mode=ask` or `?mode=workflow` always wins (used by widget navigation and deep links)
2. **`chat_startup_mode` from `app/config/ai.json`** — `"ask"` or `"workflow"`. This is the app-level default that controls what the user sees when they first open the app
3. **Fallback** — if `chat_startup_mode` is not set, the app defaults to `workflow`

The current Mozaiks workspace ships with `chat_startup_mode: "ask"` during local testing, so the app opens in ask mode. Workflow launches are routed through the active app's transition/workflow configuration rather than a hardcoded entry-point workflow.

### Mode changes after load

After the initial bootstrap, the mode is changed by:

- The user clicking the Ask / Workflow toggle in the UI
- A URL query param (`?mode=ask` or `?mode=workflow`) on navigation to ChatPage
- The widget's left button, which navigates to ChatPage with the appropriate mode set
- Backend workflow-start signals routed through the current live chat transport
  path

---

## Switching from Ask to Workflow mode

When the user clicks the workflow toggle from ask mode, the handler (`handleConversationModeChange`) follows this sequence:

1. Looks up the configured entry-point workflow from `app/config/ai.json`, projected through `/api/workflows`
2. Starts a fresh session for that workflow
3. If no `entry_point` workflow is configured, the toggle does nothing and logs a warning

The toggle is always safe to click. It starts a clean session for the designated `entry_point` workflow. Continuing an existing workflow is an explicit navigation path using a concrete `chat_id` selected from session history or an admin/build surface.

---

## How `chat_startup_mode` and `entry_point` relate

These are two separate settings that work together:

- **`chat_startup_mode`** (in `app/config/ai.json`) — decides which **mode** the ChatPage opens in. It doesn't know or care about specific workflows.
- **`entry_point`** (configured in `app/config/ai.json`) — decides which **workflow** runs when the app needs one. It doesn't know or care about modes.

The connection: when `chat_startup_mode` is `"ask"` and the user toggles to workflow mode, the app needs to know *which* workflow to start — that's where `entry_point` comes in. When `chat_startup_mode` is `"workflow"`, the entry_point workflow connects immediately on load.

---

## Mode and layout are separate

Conversation mode and layout mode are two different things that happen to influence each other. The rules:

| Situation | Enforced layout |
|-----------|----------------|
| `conversationMode === 'ask'` | Always `full` — ask mode has no artifact panel |
| `conversationMode === 'workflow'` | Default `split`; user can change to `minimized` or `view` |
| `view` layout requested in `ask` mode | Blocked — `ask` mode is locked to `full` |

This enforcement happens inside `uiSurfaceReducer.js`. When a `SET_CONVERSATION_MODE` action fires, the reducer also resets the layout to the appropriate default for that mode.

---

## Derived value: `surfaceMode`

`surfaceMode` is a read-only derived value computed from the combination of `conversationMode` and `layoutMode`. It represents the semantic meaning of the current state in terms a component can act on without needing to reason about both values.

| `conversationMode` | `layoutMode` | `surfaceMode` |
|--------------------|-------------|--------------|
| `ask` | `full` | `ASK` |
| `workflow` | `split` or `minimized` | `WORKFLOW` |
| any | `view` | `VIEW` |

`surfaceMode` is exposed on `ChatUIContext` and is used primarily by the `ArtifactPanel` and `FluidChatLayout` to decide what to render.

---

## Readable workspace presentation

Studio's default `app/brand/theme_config.json` uses system body text, a local
Oxanium heading font, the existing Mozaiks wordmark image, and a solid background.
Chat text uses the active app's body font at normal weight; emphasis retains that
font. App previews continue to load their own brand configuration.

Concept review shows the app name, a short benefit, core features, and the declared
approval action without requiring a full report read. Product, design, and technical
details expand on demand. Technical IDs stay in that disclosure. Submission errors
remain visible and never imply approval; expired interactions must be reopened.

When a live review arrives during a workflow switch, the chat records it immediately.
Connection setup and metadata that omit the current review must preserve its live
response handler, even before the next render. A saved copy alone stays read-only
on re-entry until the server confirms the active review. A server denial still
disables the matching review.

Saved revision results use the Studio artifact-bundle response's `workbench_ui`
descriptor (`component`, `workflow_name`) to open the registered review surface.
The generic chat page does not choose a Factory workflow. A missing descriptor
shows an error instead of guessing a component owner.

## Message caches

Each mode has its own message array in context. They are independent and both survive navigation:

```js
const {
  askMessages,      // Q&A messages — active in ask mode
  workflowMessages, // Workflow agent messages — active in workflow mode
} = useChatUI();
```

Switching modes does not clear the other mode's messages. If the user was in a workflow conversation, switches to ask mode to ask a question, then switches back — both histories are intact.
