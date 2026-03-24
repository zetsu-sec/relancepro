// DISABLED — Twilio abandoned (FR regulatory bundle never approved).
// Inbound SMS will use OVH poller instead of webhooks in V1.
// See reviews/01-architecture.md for details.
exports.handler = async () => ({ statusCode: 410, body: 'Gone — Twilio integration disabled' });
