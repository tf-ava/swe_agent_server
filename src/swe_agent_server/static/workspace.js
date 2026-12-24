import { logout, request } from "./api.js";
import { openChat } from "./chat.js";

const projects = document.querySelector("#projects");
const empty = document.querySelector(".empty");
const error = document.querySelector("#error");
const dialog = document.querySelector("#create-dialog");
const form = dialog.querySelector("form");
const url = form.querySelector("#url");
const nameInput = form.querySelector("#name");
const menu = document.querySelector("#menu");
let currentProject;
let currentSession;

function setMenu(open) {
  document.body.classList.toggle("menu-open", open);
  menu.setAttribute("aria-expanded", open);
}

menu.onclick = () => setMenu(!document.body.classList.contains("menu-open"));
document.querySelector("#logout").onclick = logout;
document.querySelector("#add-project").onclick = () => openForm();
document.querySelector("#close").onclick = () => dialog.close();

function select(project, session) {
  currentProject = project;
  currentSession = session;
  error.textContent = "";
  document.querySelector("#project-name").textContent = project?.name || "工作区";
  document.querySelector("#session-name").textContent = session?.name || "";
  for (const row of projects.querySelectorAll("[data-session]")) {
    row.classList.toggle("active", row.dataset.session === String(session?.id));
  }

  empty.hidden = Boolean(session);
  openChat(session?.id, loadUser);
  if (session) {
    setMenu(false);
    return;
  }

  const action = empty.querySelector("button");
  if (project) {
    empty.querySelector("h1").textContent = project.name;
    empty.querySelector("p").textContent = "选择已有会话，或新建会话开始工作。";
    action.querySelector("span").textContent = "新建会话";
    action.onclick = () => openForm(project);
  } else {
    empty.querySelector("h1").textContent = projects.childElementCount ? "选择项目" : "添加你的第一个项目";
    empty.querySelector("p").textContent = projects.childElementCount
      ? "从项目列表选择仓库，或添加新项目。" : "添加公开的 GitHub 仓库，在独立的会话中处理编程任务。";
    action.querySelector("span").textContent = "添加项目";
    action.onclick = () => openForm();
  }
}

function sessionRow(project, session) {
  const row = document.querySelector("#session-row").content.firstElementChild.cloneNode(true);
  row.dataset.session = session.id;
  row.classList.toggle("active", session.id === currentSession?.id);
  row.querySelector("span").textContent = session.name;
  row.querySelector(".select").title = session.name;
  row.querySelector(".select").onclick = () => select(project, session);
  row.querySelector(".delete").onclick = async () => {
    if (!confirm(`删除会话“${session.name}”？对话记录和代码修改将一并删除。`)) return;
    try {
      await request(`/sessions/${session.id}`, "DELETE");
      row.remove();
      if (currentSession?.id === session.id) select(project);
    } catch (err) {
      error.textContent = err.message;
    }
  };
  return row;
}

async function expandProject(row, project) {
  const list = await request(`/projects/${project.id}/sessions`);
  const sessions = row.querySelector(".sessions");
  sessions.replaceChildren(...list.map(session => sessionRow(project, session)));
  sessions.hidden = false;
  row.querySelector(".select").setAttribute("aria-expanded", true);
}

function projectRow(project) {
  const row = document.querySelector("#project-row").content.firstElementChild.cloneNode(true);
  row.dataset.project = project.id;
  row.querySelector("span").textContent = project.name;
  const button = row.querySelector(".select");
  const sessions = row.querySelector(".sessions");
  button.title = project.repo_url;
  button.onclick = async () => {
    if (!sessions.hidden) {
      sessions.hidden = true;
      button.setAttribute("aria-expanded", false);
      return;
    }
    button.disabled = true;
    try {
      await expandProject(row, project);
      if (!currentSession || currentProject.id !== project.id) select(project);
    } catch (err) {
      error.textContent = err.message;
    } finally {
      button.disabled = false;
    }
  };
  row.querySelector(".add-session").onclick = () => openForm(project);
  row.querySelector(".delete").onclick = async () => {
    if (!confirm(`删除项目“${project.name}”？项目下的所有会话和代码修改将一并删除。`)) return;
    try {
      await request(`/projects/${project.id}`, "DELETE");
      row.remove();
      if (currentProject?.id === project.id || !projects.childElementCount) select();
    } catch (err) {
      error.textContent = err.message;
    }
  };
  return row;
}

function openForm(project) {
  form.reset();
  const submit = form.querySelector('[type="submit"]');
  const message = form.querySelector(".error");
  message.textContent = "";
  form.querySelector("h2").textContent = project ? `新建会话 · ${project.name}` : "添加项目";
  form.querySelector("#repo").hidden = url.disabled = Boolean(project);
  form.querySelector('[for="name"]').textContent = project ? "会话名称" : "项目名称（可选）";
  nameInput.placeholder = project ? "例如，修复登录问题" : "默认使用仓库名";
  nameInput.required = Boolean(project);
  submit.textContent = project ? "创建" : "添加";
  form.onsubmit = async event => {
    event.preventDefault();
    const name = nameInput.value.trim();
    if (project && !name) {
      message.textContent = "请输入会话名称";
      return;
    }
    submit.disabled = true;
    try {
      if (project) {
        const row = projects.querySelector(`[data-project="${project.id}"]`);
        const list = row.querySelector(".sessions");
        if (list.hidden) await expandProject(row, project);
        const session = await request(`/projects/${project.id}/sessions`, "POST", { name });
        list.prepend(sessionRow(project, session));
        select(project, session);
      } else {
        const created = await request("/projects", "POST", { repo_url: url.value.trim(), name: name || null });
        projects.prepend(projectRow(created));
        select(created);
        setMenu(false);
      }
      dialog.close();
    } catch (err) {
      message.textContent = err.message;
    } finally {
      submit.disabled = false;
    }
  };
  dialog.showModal();
}

async function loadUser() {
  const user = await request("/users/me");
  document.querySelector("#username").textContent = user.username;
  document.querySelector("#avatar").textContent = user.username[0].toUpperCase();
  document.querySelector("#remaining").textContent = `${user.daily_tasks_remaining} / ${user.daily_task_limit}`;
  const quota = document.querySelector("#quota");
  quota.max = user.daily_task_limit;
  quota.value = user.daily_tasks_remaining;
}

async function init() {
  if (!sessionStorage.getItem("token")) return logout();
  try {
    await loadUser();
    const list = await request("/projects");
    projects.replaceChildren(...list.map(projectRow));
    select();
  } catch (err) {
    error.textContent = err.message;
  }
}

init();
