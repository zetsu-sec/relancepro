const { proxy } = require('./_backend');
exports.handler = async (event) => {
  return proxy(event, '/webhooks/stripe');
};
