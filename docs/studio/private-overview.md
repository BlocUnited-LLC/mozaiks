# Private Overview

**Agent Chat** opens with a message box for the selected app. Type your own question or choose one of the two suggestions below the box to edit it. The suggestions follow the app’s progress, from planning a first build to welcoming users. Sending the message starts a private conversation and expands the panel to show replies. **History** reopens a saved conversation for this app. **New chat** returns to the compact message box.

**Project** shows build progress, available recovery actions and saved documents. Select a document or expand **All versions** to open an exact version in the build workspace. When a validated build is available, you can download its bundle here. Switching tabs keeps the chat and unsent text in place.

Opening the current chat from History keeps an unsent follow-up. Press Escape to return to History’s button. Selecting another conversation checks access again before opening it. A queued Ask message stays in its original conversation. When the project advisor is unavailable, the general assistant stays accessible where the host enables it.

## Reviewing a proposed change

When a host supports reviews, an eligible answer in **Agent Chat** can show a
proposal for the selected app. Read the impact before confirming. **Cancel**
declines the proposal. A change that is no longer eligible may offer
**Dismiss review** instead. Reading history never confirms a proposal.

If a reply is lost, use **Check status**. Studio checks the original attempt.
Avoid starting the same change again while the result is unknown.
**Resume workflow** reopens the verified run. **Return to Overview** brings
you back to the original conversation. After the workflow advances, use
**Project** to continue the current step. A verified closed conversation
with no outstanding work offers **New chat**.

Saved Ask links, the standalone assistant widget and dedicated workflow
chats remain separate entry points. Opening a saved Ask conversation does
not submit a question or start a build.

## Reuse in Studio hosts

Use the named `PrivateAppOverview` export from `@mozaiks/factory-app-ui` inside an existing authorized owner route. The first-party `StudioPrivateOverview` adapter uses the verified registry entry for the selected app. Keep the separate metrics view free of private content.

- Verify access before mounting the component. Key the owner route to the current account and workspace. Set `checking` during a temporary access check to hide the panel and its dialogs. Unmount it when access is lost.
- Supply `actorId`, `name` and the owner-facing `dashboardAppId`. Document links use that dashboard ID. Provide both `targetAppId` and `buildRegistryId` from the verified build binding when it exists. Project checks the target on the history response and every row. Unlinked projects show a pending state and make no history requests. Embedded hosts use the dashboard’s existing build route for start, resume and recovery so host-specific source preparation still runs.
- Pass the app’s `lifecycle` to customize the editable suggestions. Unknown states get general questions. Updating the lifecycle keeps the draft.
- Set `showHighlights` when the surrounding page does not already show app metrics. A verified, linked owner view with `lifecycle="active"` reads dashboard analytics for the last 30 days. Monthly recurring revenue, active users and paying users link to the dashboard’s Revenue and Audience pages. Failed, demo or mismatched results stay hidden. The standalone Studio page uses its existing analytics and usage reads instead.
- Pass an `advisor` with `workflow`, execution `appId`, `projectRegistryId` and `getAccessToken`. The read-only workflow must verify its authenticated owner and project each turn. The caller's project selection alone grants no access.
- Use the optional `projectExtras` slot for authorized app-specific operations inside Project. It mounts only after the selected build and history checks succeed. Existing `chatNotice` and `docsAction` slots remain available. `chatAction(answer)` and `replyActions(answer)` receive the current completed reply. Set `advisor.replyAgent` when the answering agent has a different name from the workflow. A new question clears the previous reply. Hosts control all writes and dialogs they add.
- Opening Overview, selecting Project and opening History make no model request. The server lists resumable conversations using `GET /api/studio/apps/{dashboard_app_id}/advisor/sessions`. It returns first-question labels only after checking owner, host, workflow and project.

## Optional agent mentions

The optional `mentions` prop on `PrivateAppOverview` is a version 1 UI extension. The host supplies callbacks and display rows, and keeps responsibility for authorization, pairing and delivery. The **@** button and typing **@** at a word boundary open the picker. Use the arrow keys and Enter to choose an agent, or Escape to close it. Selection edits the same draft. Only submitting a leading `@label` with a message sends it to that agent. Other messages still go to the advisor.

- `load()` resolves to `{ options, manage? }`. Each option has a stable `id`, unique `label`, and optional `description`, `disabled` and `disabledReason`. The optional setup entry has `label` and `onSelect()`. The picker reloads every time it opens. Submit also resolves the current options for typed or pasted addresses. A changed, disabled, unknown or ambiguous recipient keeps the text in the composer.
- `send({ option, text, conversationId })` receives the addressed text without the leading name. Resolve only after acceptance. Reject with a user-safe error to keep the draft and show a reason. The host verifies access and connection state on the server and owns idempotency for retries. No advisor transcript is supplied.
- `messages` contains plain text rows with `id`, `conversationId`, `role` (user or agent), `agentName`, `content`, ISO `timestamp` and optional `pending`. Update the rows when a reply arrives so it appears inline in the open tab. The component inserts them by time for display only. These rows do not drive workflow callbacks or reply actions.
- To reopen a saved advisor chat, set `mentions.initialConversationId` before mounting. The component checks the ID against the signed-in owner’s current sessions for this app, then resumes it without submitting a question. If verification fails, the owner can retry or explicitly start a new chat. Leave it null for an agent-only draft. Restore the host’s scoped rows separately without opening the picker.
- `conversationId` is the active advisor chat ID or explicitly `null` before an advisor session exists. Scope storage, retries and late responses to the verified owner, app and conversation. Use a separate temporary key per new draft. The optional `onConversationChange({ conversationId, adoptDraft })` signals History and New chat selections and the first advisor assignment. Only that first assignment can set `adoptDraft` to true. When switching conversations, discard stale responses and expose only the new scope’s rows.

## Conversation scope

Local Studio uses `StudioAdvisor` with the selected Factory build registry ID. It reads verified project facts and can summarize the saved brief and available metrics. The advisor itself cannot edit or launch an app. Its structured reply contains
`agent_message` and a nullable `action_id`. An ordinary answer or a replayed
message grants no action.

Protected reviews are opt-in. The default host does not register a launch
producer. A trusted host must call `register_overview(app, producer)` from
`mozaiksai.hosts.overview_producer` once before startup. Supply a verified
dashboard, registry and target mapping, a server-side refinement harness
that claims a committed human turn, and durable completion and recovery
callbacks. Advertise `overview_reviews` on the verified owner record only.
A custom adapter passes that hint as `advisor.overviewReviews`. The server
rechecks scope and eligibility regardless of the hint. See
[ADR 0031](../adr/0031-overview-recovery.md) for the supported route and
persistence requirements.

A host supplying `app.state.list_studio_app_bindings` must set `app.state.studio_dashboard_advisor_workflow` to the workflow that persists its verified dashboard ID in `project_registry_id`. An absent or ambiguous binding blocks history. Neither the workflow nor the authenticated owner comes from the history query.

Provide an async `app.state.verify_studio_advisor_owner` callback accepting the named arguments `host_app_id`, `owner_user_id` and `dashboard_app_id`. Return `True` only for the current owner of that project on that host. This lets the server recheck access when connecting or resuming a chat, including projects that do not yet have a linked build.

The shared `WorkflowChat` accepts `initialMessage` for a fresh user-initiated session or `existingChatId` for replay. Replay takes precedence and never submits an initial message. A failed send keeps the question available for manual retry.
