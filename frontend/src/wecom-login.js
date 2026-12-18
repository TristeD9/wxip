import { api } from "./api.js";
import { badge, h, notice, panel, spinner } from "./dom.js";
import { loginStatusText, loginStatusTone } from "./format.js";
import { icon } from "./icons.js";

const LOGIN = "/api/auth/wecom/login";

function action(attemptId, event) {
  return api(`${LOGIN}/action`, {
    method: "POST", body: { attempt_id: attemptId, ...event }, blob: event.action === "view",
  });
}

function verificationView(attemptId, ctx) {
  let closed = false;
  let imageUrl;
  let timer;
  let queue = Promise.resolve();
  const message = h("div", { class: "kpi-hint login-feedback", role: "status", text: "正在连接企业微信登录页…" });
  const image = h("img", {
    alt: "企业微信官方登录页", class: "wecom-screen", tabindex: "0", draggable: "false",
    onClick(event) {
      image.focus({ preventScroll: true });
      const rect = image.getBoundingClientRect();
      const x = (event.clientX - rect.left) / rect.width;
      const y = (event.clientY - rect.top) / rect.height;
      if (x >= 0 && x < 1 && y >= 0 && y < 1) send({ action: "click", x, y });
    },
    onKeydown(event) {
      if (event.ctrlKey || event.metaKey || event.altKey || event.repeat) return;
      if (/^([0-9]|Backspace|Delete|Enter)$/.test(event.key)) {
        event.preventDefault();
        send({ action: "key", key: event.key });
      }
    },
  });
  const viewport = h("div", { class: "login-view" }, image);
  let centered = false;
  image.addEventListener("load", () => {
    if (centered) return;
    viewport.scrollLeft = (viewport.scrollWidth - viewport.clientWidth) / 2;
    centered = true;
  });
  const keys = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "Backspace", "Enter"];
  const keypad = h("div", { class: "login-keys" }, keys.map((key) => h("button", {
    type: "button", class: "btn", text: ({ Backspace: "退格", Enter: "回车" })[key] || key,
    onClick() { image.focus({ preventScroll: true }); send({ action: "key", key }); },
  })));

  // 按次排队，避免网络延迟改变点击、数字和回车的顺序；不重试输入。
  function send(event) {
    if (!imageUrl || closed) return;
    queue = queue.then(async () => {
      if (!closed) await action(attemptId, event);
    }).catch(() => {
      if (!closed) ctx.toast("操作未确认，请核对验证窗口后再继续", "error");
    });
  }

  async function update() {
    try {
      const frame = await action(attemptId, { action: "view" });
      if (closed) return;
      if (imageUrl) URL.revokeObjectURL(imageUrl);
      imageUrl = URL.createObjectURL(frame);
      image.src = imageUrl;
      message.textContent = "";
    } catch (error) {
      if (closed) return;
      clearFrame();
      message.textContent = error.message;
    }
    if (!closed) timer = setTimeout(update, 550);
  }

  function clearFrame() {
    image.removeAttribute("src");
    if (imageUrl) URL.revokeObjectURL(imageUrl);
    imageUrl = null;
  }

  update();
  return {
    node: h("div", { class: "stack" },
      notice("企业微信官方页面 · 远程操作。画面和按键经过本服务，请使用 HTTPS 或可信加密隧道。", "warn"),
      message, viewport, keypad),
    close() {
      closed = true;
      clearTimeout(timer);
      clearFrame();
    },
  };
}

export function loginPanel(initial, ctx) {
  let state = initial;
  let view;
  let timer;
  let generation = 0;
  const status = badge("");
  const hint = h("div", { class: "kpi-hint", role: "status" });
  const body = h("div");
  const controls = h("div", { class: "toolbar" });
  const start = h("button", { class: "btn btn-primary", type: "button", onClick: startLogin },
    icon("qrcode"), "重新扫码登录");
  const cancel = h("button", { class: "btn", type: "button", onClick: cancelLogin }, "取消登录");
  const open = h("button", { class: "btn btn-primary", type: "button", onClick: showView }, "打开验证窗口");

  function stop() {
    generation++;
    clearTimeout(timer);
    view?.close();
    view = null;
    body.replaceChildren();
  }

  function showView() {
    if (view || !state.attempt_id) return;
    view = verificationView(state.attempt_id, ctx);
    body.replaceChildren(view.node);
    open.remove();
  }

  function render(next) {
    if (state.attempt_id !== next.attempt_id || !next.attempt_id) stop();
    state = next;
    status.className = `badge badge-${loginStatusTone(next)}`;
    status.textContent = loginStatusText(next);
    hint.textContent = next.message || "登录态只保存在本服务内。";
    if (!next.attempt_id) {
      controls.replaceChildren(start);
      return;
    }
    if (next.status === "waiting_verification") showView();
    if (!view && next.qr_png_base64 && !body.firstChild) {
      body.replaceChildren(h("div", { class: "qr-box" }, h("img", {
        alt: "企业微信登录二维码", src: `data:image/png;base64,${next.qr_png_base64}`,
      })));
    }
    if (!controls.contains(cancel)) controls.replaceChildren(...(view ? [cancel] : [open, cancel]));
    if (!view && !controls.contains(open)) controls.prepend(open);
    schedulePoll();
  }

  function schedulePoll() {
    const current = generation;
    timer = setTimeout(async () => {
      try {
        const next = await api(LOGIN);
        if (current !== generation) return;
        render(next);
        if (next.status === "logged_in") ctx.toast("企业微信管理后台登录成功");
      } catch (error) {
        if (current !== generation) return;
        hint.textContent = error.message;
        if (error.status === 401) { stop(); ctx.refresh(); }
        else schedulePoll();
      }
    }, 1200);
  }

  async function startLogin() {
    stop();
    const current = generation;
    start.disabled = true;
    body.replaceChildren(spinner());
    hint.textContent = "正在打开登录页…";
    try {
      const next = await api(LOGIN, { method: "POST" });
      if (current === generation) render(next);
    } catch (error) {
      if (current === generation) render({ status: "failed", message: error.message });
    } finally {
      start.disabled = false;
    }
  }

  async function cancelLogin() {
    stop();
    const current = generation;
    cancel.disabled = true;
    try {
      await action(state.attempt_id, { action: "cancel" });
      if (current === generation) render({ status: "idle", message: "已取消登录" });
    } catch (error) {
      if (current === generation) { hint.textContent = error.message; schedulePoll(); }
    } finally {
      cancel.disabled = false;
    }
  }

  render(initial);
  ctx.onCleanup?.(stop);
  return panel({
    title: "企业微信登录", actions: [status, controls],
    body: h("div", { class: "stack" }, hint, body),
  });
}
