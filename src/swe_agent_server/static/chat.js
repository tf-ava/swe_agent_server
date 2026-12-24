import { request, readEvents } from "./api.js";

const conversation = document.querySelector("#conversation");
const history = document.querySelector("#history");
const composer = document.querySelector("#composer");
const input = composer.querySelector("textarea");
const send = composer.querySelector("button");
const error = document.querySelector("#error");
const changes = document.querySelector("#changes");
const patch = document.querySelector("#patch");
const download = patch.querySelector("a");
const statusNames = {
  PENDING: "排队中", RUNNING: "运行中", WAITING_APPROVAL: "等待审批",
  COMPLETED: "已完成", FAILED: "执行失败", CANCELLED: "已取消",
};

function element(tag, text = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

function formatJson(text) {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    // 截断的工具输出可能只包含一部分 JSON。
    return text;
  }
}

function toolDetails(name, args) {
  const tool = element("details");
  tool.append(element("summary", name), element("pre", formatJson(args)));
  return tool;
}

function renderSteps(task, records, container) {
  container.replaceChildren();
  const calls = new Map();
  for (const { item, output_is_preview } of records) {
    if (item.role === "assistant") {
      const text = item.content.map(part => part.text || part.refusal).join("\n").trim();
      if (text && text !== task.result) container.append(element("p", text));
    } else if (item.type === "function_call") {
      const tool = toolDetails(item.name, item.arguments);
      calls.set(item.call_id, tool);
      container.append(tool);
    } else if (item.type === "function_call_output") {
      const tool = calls.get(item.call_id);
      tool.append(element("strong", output_is_preview ? "执行结果（仅预览）" : "执行结果"),
                  element("pre", formatJson(item.output)));
    }
  }
  if (!container.childElementCount) container.textContent = "暂无中间回复或工具调用";
}

function executionDetails(task) {
  const details = element("details", "", "execution");
  const steps = element("div", "", "steps");
  details.append(element("summary", "执行记录"), steps);
  details.ontoggle = async () => {
    if (!details.open) return;
    steps.textContent = "正在加载…";
    try {
      const records = await request(`/tasks/${task.id}/messages`);
      renderSteps(task, records, steps);
    } catch (err) {
      steps.textContent = err.message;
    }
  };
  return details;
}

function isActive(task) {
  return ["PENDING", "RUNNING", "WAITING_APPROVAL"].includes(task.status);
}

function renderTask(task, messages) {
  const turn = element("article");
  for (const text of messages) turn.append(element("p", text, "user-message"));
  if (isActive(task)) watchTask(task.id, turn);
  else renderResult(turn, task);
  return turn;
}

function renderResult(turn, task) {
  turn.append(executionDetails(task));
  if (task.result) {
    const answer = element("div", "", "answer");
    // 只区分普通文本和代码块，模型返回的内容始终作为文本插入。
    const parts = task.result.split(/^```[^\n]*\n([\s\S]*?)^```[ \t]*$/gm);
    parts.forEach((part, index) => {
      if (index % 2) answer.append(element("pre", part.trimEnd()));
      else if (part.trim()) answer.append(element("p", part.trim()));
    });
    turn.append(answer);
  }
  if (task.error) turn.append(element("p", task.error, "error"));
  const meta = element("div", "", "task-meta");
  meta.append(element("span", statusNames[task.status], task.status),
              element("span", `${task.token_usage.toLocaleString()} Tokens`));
  turn.append(meta);
}

let active;

function stopWatching() {
  active?.controller.abort();
  active = null;
}

function showProgress(event, steps, status, calls) {
  switch (event.type) {
    case "model_started":
      status.textContent = `正在请求模型 · ${event.model}`;
      break;
    case "summary_started":
      status.textContent = "正在压缩上下文";
      break;
    case "assistant_message":
      steps.append(element("p", event.text));
      break;
    case "tool_started": {
      const tool = toolDetails(event.name, event.arguments);
      calls.set(event.call_id, tool);
      steps.append(tool);
      status.textContent = `正在执行 ${event.name}`;
      break;
    }
    case "tool_finished": {
      const tool = calls.get(event.call_id);
      const outcome = event.result.success === false ? "执行失败" : "执行完成";
      if (tool) {
        tool.querySelector("summary").append(` · ${outcome}`);
        tool.append(element("strong", "执行结果"), element("pre", JSON.stringify(event.result, null, 2)));
      }
      status.textContent = `${event.name} ${outcome}`;
      break;
    }
  }
}

function showApproval(approval, call) {
  approval.hidden = !call;
  if (!call) return;
  approval.querySelector("strong").textContent = `请求执行 ${call.name}`;
  const args = call.arguments;
  approval.querySelector("pre").textContent = typeof args === "string" ? args :
    Object.entries(args).map(([key, value]) =>
      `${key}: ${typeof value === "string" ? value : JSON.stringify(value)}`
    ).join("\n");
}

async function watchTask(taskId, turn) {
  stopWatching();
  const panel = document.querySelector("#live-task").content.firstElementChild.cloneNode(true);
  const steps = panel.querySelector(".steps");
  const status = panel.querySelector('[role="status"]');
  const approval = panel.querySelector(".approval");
  const cancel = panel.querySelector(".cancel-task");
  const message = panel.querySelector(".error");
  const controller = new AbortController();
  const { signal } = controller;
  const calls = new Map();
  const path = `/tasks/${taskId}`;
  active = { taskId, panel, controller };
  turn.append(panel);
  status.textContent = "正在获取任务状态";
  let pending;
  let revision = 0;
  let cancelling = false;

  async function syncTask() {
    // 操作响应和状态事件可能同时触发查询，只应用最新一次的结果。
    const version = ++revision;
    const task = await request(path);
    if (signal.aborted || version !== revision) return;
    if (!isActive(task)) {
      stopWatching();
      panel.remove();
      renderResult(turn, task);
    } else {
      pending = task.pending_call;
      showApproval(approval, pending);
      status.textContent = cancelling ? "正在取消…" : statusNames[task.status];
    }
    history.scrollTop = history.scrollHeight;
  }

  async function control(action, data) {
    const buttons = panel.querySelectorAll("button");
    buttons.forEach(button => button.disabled = true);
    message.textContent = "";
    try {
      const task = await request(`${path}/${action}`, "POST", data);
      if (signal.aborted) return;
      if (action === "cancel" && task.status === "RUNNING") {
        cancelling = true;
        status.textContent = "正在取消…";
      }
      await syncTask();
    } catch (err) {
      message.textContent = err.message;
    } finally {
      buttons.forEach(button => button.disabled = cancelling);
    }
  }

  approval.querySelector(".approve").onclick = () => control("approval", { call_id: pending.call_id, approved: true });
  approval.querySelector(".reject").onclick = () => control("approval", { call_id: pending.call_id, approved: false });
  cancel.onclick = () => control("cancel");

  async function onEvent(event) {
    if (event.type === "task_status_changed") return syncTask();
    if (cancelling) return;
    const atBottom = history.scrollHeight - history.scrollTop - history.clientHeight < 50;
    showProgress(event, steps, status, calls);
    if (pending) status.textContent = statusNames.WAITING_APPROVAL;
    if (atBottom) history.scrollTop = history.scrollHeight;
  }

  while (!signal.aborted) {
    try {
      await readEvents(taskId, signal, syncTask, onEvent);
    } catch (err) {
      if (err.status >= 400 && err.status < 500) {
        status.textContent = err.message;
        return;
      }
    }
    if (signal.aborted) return;
    status.textContent = "连接中断，正在重连…";
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}

async function loadHistory(sessionId) {
  const [messages, tasks] = await Promise.all([
    request(`/sessions/${sessionId}/messages?role=user`),
    request(`/sessions/${sessionId}/tasks`),
  ]);
  if (sessionId !== selectedId) return;
  const groups = Object.groupBy(messages, message => message.task_id);
  history.replaceChildren(...tasks.reverse().map(task => {
    const texts = (groups[task.id] || []).map(message => message.item.content);
    return renderTask(task, texts);
  }));
  if (!tasks.length) {
    const welcome = element("div", "", "empty");
    welcome.append(element("h1", "开始新对话"), element("p", "描述你希望 Agent 在这个仓库中完成的任务。"));
    history.append(welcome);
  }
  history.scrollTop = history.scrollHeight;
}

let selectedId;

export function openChat(sessionId, refreshUser) {
  stopWatching();
  selectedId = sessionId;
  changes.hidden = conversation.hidden = !sessionId;
  input.value = "";
  history.replaceChildren();
  if (!sessionId) return;

  send.disabled = true;
  loadHistory(sessionId).catch(err => {
    if (selectedId === sessionId) error.textContent = err.message;
  }).finally(() => {
    if (selectedId === sessionId) send.disabled = false;
  });
  composer.onsubmit = async event => {
    event.preventDefault();
    const content = input.value.trim();
    if (!content || send.disabled) return;
    send.disabled = true;
    error.textContent = "";
    try {
      const previous = active;
      const { task_id } = await request(`/sessions/${sessionId}/messages`, "POST", { content });
      if (selectedId !== sessionId) return;
      if (input.value.trim() === content) input.value = "";
      if (active?.taskId === task_id) {
        active.panel.before(element("p", content, "user-message"));
      } else {
        // 任务可能恰好在发送消息时结束，以服务端返回的任务 ID 为准。
        if (previous) {
          await loadHistory(sessionId);
        } else {
          history.querySelector(".empty")?.remove();
          history.append(renderTask({ id: task_id, status: "PENDING" }, [content]));
        }
        await refreshUser();
      }
      history.scrollTop = history.scrollHeight;
    } catch (err) {
      if (selectedId === sessionId) error.textContent = err.message;
    } finally {
      if (selectedId === sessionId) send.disabled = false;
    }
  };
}

input.onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    composer.requestSubmit();
  }
};

changes.onclick = async () => {
  const preview = patch.querySelector("pre");
  preview.textContent = "正在加载…";
  changes.disabled = true;
  patch.showModal();
  try {
    const blob = await request(`/sessions/${selectedId}/patch`);
    if (!blob) {
      preview.textContent = "当前会话还没有代码修改";
      return;
    }
    preview.textContent = await blob.text();
    if (patch.open) {
      download.href = URL.createObjectURL(blob);
      download.hidden = false;
    }
  } catch (err) {
    preview.textContent = err.message;
  } finally {
    changes.disabled = false;
  }
};

patch.onclose = () => {
  URL.revokeObjectURL(download.href);
  download.removeAttribute("href");
  download.hidden = true;
};
