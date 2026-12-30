export async function submitToolCallResponse(eventId, responseData, { baseUrl = '', token, fetchImpl = fetch } = {}) {
  if (!eventId) throw new Error('This review is no longer active. If the workflow is unfinished, send a message in this chat to resume it and request a fresh review.');
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers.Authorization = `Bearer ${token}`;
  let response;
  try {
    response = await fetchImpl(`${baseUrl || ''}/api/tool-call/respond`, {
      method: 'POST', headers,
      body: JSON.stringify({ event_id: eventId, response_data: responseData }),
    });
  } catch {
    throw new Error('The server did not confirm your decision. Reconnect to check the current review before retrying.');
  }
  // Lookup can miss a pending waiter, and a failed acknowledgement can follow a committed write.
  if (response.status === 404 || response.status >= 500) {
    throw new Error('The server did not confirm your decision. Check this chat for the outcome. If this review is no longer active and work remains, send a message in this chat to resume with a fresh review.');
  }
  if (!response.ok) throw new Error('Your decision was not accepted. Please retry after reconnecting to the workflow.');
  const body = await response.json().catch(() => null);
  if (body?.status !== 'success') throw new Error('The server did not confirm your decision.');
  return true;
}
