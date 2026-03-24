// DISABLED — Twilio abandoned (FR regulatory bundle never approved).
// Delivery status will use OVH API polling in V1.
// See reviews/01-architecture.md for details.
exports.handler = async () => ({ statusCode: 410, body: 'Gone — Twilio integration disabled' });
