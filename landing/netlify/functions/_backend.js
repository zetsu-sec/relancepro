const BACKEND_ORIGIN = process.env.RELANCEPRO_BACKEND_ORIGIN || 'http://155.254.97.244:8080';

function filterHeaders(headers = {}) {
  const out = {};
  for (const [key, value] of Object.entries(headers || {})) {
    const lower = key.toLowerCase();
    if (['host', 'content-length', 'x-forwarded-proto', 'x-forwarded-host'].includes(lower)) continue;
    out[key] = value;
  }
  return out;
}

async function proxy(event, backendPath) {
  const url = `${BACKEND_ORIGIN}${backendPath}`;
  const method = event.httpMethod || 'GET';
  const headers = filterHeaders(event.headers || {});
  const init = {
    method,
    headers,
  };

  if (!['GET', 'HEAD'].includes(method) && event.body != null) {
    init.body = event.isBase64Encoded ? Buffer.from(event.body, 'base64') : event.body;
  }

  const response = await fetch(url, init);
  const text = await response.text();
  return {
    statusCode: response.status,
    headers: {
      'content-type': response.headers.get('content-type') || 'text/plain; charset=utf-8',
      'cache-control': 'no-store',
    },
    body: text,
  };
}

module.exports = { proxy, BACKEND_ORIGIN };
