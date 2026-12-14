function sameOriginUrl(path) {
  const url = new URL(path, window.location.href);
  if (url.origin !== window.location.origin) {
    throw new TypeError("API 请求必须使用当前页面的来源");
  }
  return url;
}

async function parseApiError(response) {
  const body = await response.json().catch(() => null);
  let message = body?.message ?? `请求失败（${response.status}）`;
  if (body?.error_code === "VALIDATION_ERROR" && Array.isArray(body?.detail)) {
    const reasons = body.detail
      .map((item) =>
        typeof item?.msg === "string"
          ? item.msg.replace(/^Value error,\s*/i, "").trim()
          : ""
      )
      .filter(Boolean);
    if (reasons.length > 0) {
      message = reasons.join("；");
    }
  }
  const error = new Error(message);
  error.code = body?.error_code;
  error.detail = body?.detail;
  error.status = response.status;
  return error;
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
    throw await parseApiError(response);
  }
  return response.status === 204 ? null : response.json();
}

export async function apiFetchStream(path, options = {}, onEvent = null) {
  const headers = new Headers(options.headers);
  headers.set("X-Requested-With", "frame-labeler");
  const response = await fetch(sameOriginUrl(path), {
    cache: "no-store",
    ...options,
    headers,
    mode: "same-origin",
  });
  if (!response.ok) {
    throw await parseApiError(response);
  }

  let finalPayload = null;
  const emitLine = (rawLine) => {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      return;
    }
    const event = JSON.parse(trimmed);
    if (event?.type === "done" && event.payload) {
      finalPayload = event.payload;
    }
    if (typeof onEvent === "function") {
      onEvent(event);
    }
  };

  if (response.body && typeof response.body.getReader === "function") {
    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          break;
        }
        buffer += decoder.decode(value, { stream: true });
        let newlineIdx = buffer.indexOf("\n");
        while (newlineIdx !== -1) {
          emitLine(buffer.slice(0, newlineIdx));
          buffer = buffer.slice(newlineIdx + 1);
          newlineIdx = buffer.indexOf("\n");
        }
      }
      buffer += decoder.decode();
      if (buffer.trim()) {
        emitLine(buffer);
      }
    } finally {
      try {
        reader.releaseLock();
      } catch {
        // ignore
      }
    }
    return finalPayload;
  }

  const text = await response.text();
  for (const line of text.split("\n")) {
    emitLine(line);
  }
  return finalPayload;
}

export function subscribeEvents(path, listeners) {
  const stream = new EventSource(sameOriginUrl(path));
  for (const [type, listener] of Object.entries(listeners)) {
    stream.addEventListener(type, listener);
  }
  return () => stream.close();
}
