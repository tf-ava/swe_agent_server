import { request } from "./api.js";

const form = document.querySelector("form");
const password = form.elements.password;
const submit = form.querySelector('[type="submit"]');
const toggle = document.querySelector("#toggle");
const error = document.querySelector("#error");
let register = false;

if (sessionStorage.getItem("token")) location.replace("/workspace.html");

toggle.onclick = () => {
  register = !register;
  error.textContent = "";
  document.querySelector("h1").textContent = register ? "创建账号" : "欢迎回来";
  document.querySelector("#subtitle").textContent = register ? "注册后即可添加 GitHub 仓库" : "登录以继续你的编程任务";
  submit.querySelector("span").textContent = register ? "注册并登录" : "登录";
  document.querySelector("#question").textContent = register ? "已有账号？" : "还没有账号？";
  toggle.textContent = register ? "去登录" : "立即注册";
  password.autocomplete = register ? "new-password" : "current-password";
  password.placeholder = register ? "至少 8 个字符" : "请输入密码";
  password.minLength = register ? 8 : 1;
};

form.onsubmit = async (event) => {
  event.preventDefault();
  error.textContent = "";
  const credentials = { username: form.elements.username.value.trim(), password: password.value };
  if (!credentials.username) {
    error.textContent = "请输入用户名";
    return;
  }
  submit.disabled = toggle.disabled = true;
  try {
    if (register) await request("/auth/register", "POST", credentials);
    const { access_token } = await request("/auth/login", "POST", credentials);
    sessionStorage.setItem("token", access_token);
    location.replace("/workspace.html");
  } catch (err) {
    error.textContent = err.message;
  } finally {
    submit.disabled = toggle.disabled = false;
  }
};
