function sameOriginUrl(path) {
  const url = new URL(path, window.location.href);
  if (url.origin !== window.location.origin) {
    throw new TypeError("API 请求必须使用当前页面的来源");
  }
  return url;
}

export async function apiFetch(path, options = {}) {
  const headers = new Headers(options.headers);
  headers.set("X-Requested-With", "frame-labeler");
  const response = await fetch(sameOriginUrl(path), {
    cache: "no-store",
    ...options,
    headers,
    mode: "same-origin",
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const error = new Error(body?.message ?? `请求失败（${response.status}）`);
    error.code = body?.error_code;
    error.detail = body?.detail;
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

export function subscribeEvents(path, listeners) {
  const stream = new EventSource(sameOriginUrl(path));
  for (const [type, listener] of Object.entries(listeners)) {
    stream.addEventListener(type, listener);
  }
  return () => stream.close();
}
