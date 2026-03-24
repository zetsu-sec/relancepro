// DISABLED — Twilio abandoned (FR regulatory bundle never approved).
// WhatsApp intake replaced by web upload in V1.
// See reviews/01-architecture.md for details.
exports.handler = async () => ({ statusCode: 410, body: 'Gone — Twilio integration disabled' });
