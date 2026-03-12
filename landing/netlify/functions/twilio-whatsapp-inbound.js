const { proxy } = require('./_backend');
exports.handler = async (event) => proxy(event, '/webhooks/whatsapp/inbound');
