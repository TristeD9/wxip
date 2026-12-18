import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../src/api.js";
import { loginPanel } from "../src/wecom-login.js";

vi.mock("../src/api.js", () => ({ api: vi.fn() }));

const scan = { status: "waiting_scan", attempt_id: "first", qr_png_base64: "YWJj" };
const verify = { status: "waiting_verification", attempt_id: "first" };
let dispose;
let next;
const ctx = { onCleanup(fn) { dispose = fn; }, toast: vi.fn(), refresh: vi.fn() };

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:screen"), revokeObjectURL: vi.fn() });
  next = scan;
  api.mockReset().mockImplementation(async (path, options) => {
    if (options?.blob) return new Blob(["frame"]);
    return next;
  });
});

afterEach(() => {
  dispose();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("企业微信交互登录", () => {
  it("扫码后切换至验证窗口，成功后清空画面并停止请求", async () => {
    const node = loginPanel({ status: "idle" }, ctx);
    node.querySelector("button").click();
    await vi.advanceTimersByTimeAsync(0);
    expect(node.querySelector(".qr-box img")).toBeTruthy();
    next = verify;
    await vi.advanceTimersByTimeAsync(1200);
    expect(node.textContent).toContain("等待安全验证");
    expect(node.querySelector(".qr-box")).toBeNull();
    expect(node.querySelector(".wecom-screen").src).toBe("blob:screen");
    next = { status: "logged_in" };
    await vi.advanceTimersByTimeAsync(1200);
    expect(node.querySelector("img")).toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("识别不到验证时能手动打开，同一轮的数字按顺序传递且不发送组合键", async () => {
    const node = loginPanel(scan, ctx);
    node.querySelector(".btn-primary").click();
    await vi.advanceTimersByTimeAsync(0);
    const image = node.querySelector(".wecom-screen");
    image.dispatchEvent(new KeyboardEvent("keydown", { key: "4" }));
    image.dispatchEvent(new KeyboardEvent("keydown", { key: "8", ctrlKey: true }));
    node.querySelector(".login-keys button").click();
    await vi.advanceTimersByTimeAsync(0);
    const keys = api.mock.calls.map(([, options]) => options?.body).filter(item => item?.action === "key");
    expect(keys.map(item => item.key)).toEqual(["4", "1"]);
    expect(keys.every(item => item.attempt_id === "first")).toBe(true);
    node.querySelector(".toolbar button").click();
    await vi.advanceTimersByTimeAsync(0);
    expect(node.textContent).toContain("已取消登录");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("刷新后继续验证，切换页面时释放窗口", async () => {
    const node = loginPanel(verify, ctx);
    await vi.advanceTimersByTimeAsync(0);
    expect(node.querySelector(".wecom-screen")).toBeTruthy();
    dispose();
    expect(node.querySelector("img")).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });
});
