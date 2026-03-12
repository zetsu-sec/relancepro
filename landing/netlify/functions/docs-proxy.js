const { proxy } = require('./_backend');
exports.handler = async (event) => {
  const path = (event.queryStringParameters && event.queryStringParameters.path) || '';
  return proxy(event, `/docs${path ? `/${path}` : ''}`);
};
