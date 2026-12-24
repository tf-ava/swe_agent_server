export function logout() {
  sessionStorage.removeItem("token");
  location.replace("/");
}

async function fetchResponse(path, { method = "GET", data, signal }) {
  const headers = {};
  const token = sessionStorage.getItem("token");
  if (token) headers.Authorization = `Bearer ${token}`;
  if (data) headers["Content-Type"] = "application/json";

  let response;
  try {
    response = await fetch(path, { method, headers, signal, body: JSON.stringify(data) });
  } catch {
    throw new Error("无法连接服务器，请检查网络后重试");
  }
  if (response.status === 401 && token) logout();
  if (!response.ok) {
    const { detail } = await response.json().catch(() => ({}));
    if (Array.isArray(detail)) {
      throw new Error(detail[0].msg.replace(/^Value error, /, ""));
    }
    const error = new Error(detail || "请求失败，请稍后重试");
    error.status = response.status;
    throw error;
  }
  return response;
}

export async function request(path, method = "GET", data) {
  const response = await fetchResponse(path, { method, data });
  if (response.status === 204) return;
  if (response.headers.get("Content-Type") === "application/octet-stream") return response.blob();
  return response.json();
}

export async function readEvents(taskId, signal, onReady, onEvent) {
  const response = await fetchResponse(`/tasks/${taskId}/events`, { signal });
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    // 服务端返回响应头时已订阅 Redis，先核对当前任务状态，再处理期间到达的事件。
    await onReady();
    while (!signal.aborted) {
      const { value, done } = await reader.read();
      if (done) break;
      // 后端每个事件只发一行 JSON。分块可能把一行拆开，也可能包含多行。
      const lines = (buffer + value).split("\n");
      buffer = lines.pop();
      for (const line of lines) {
        if (signal.aborted) return;
        if (line.startsWith("data:")) await onEvent(JSON.parse(line.slice(5)));
      }
    }
  } finally {
    reader.cancel().catch(() => {});
  }
}
