"""用 Playwright 驱动企业微信管理后台：扫码登录、发现应用、重放可信 IP 请求。"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.async_api import Browser, BrowserContext, Page, Playwright, Response
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from app.models import RequestTemplate, WeComApp, WeComLoginState
from app.wecom.curl_template import filter_replay_headers
from app.wecom.login_view import (
    QR_FRAME_SELECTOR, LoginAction, admin_ready, admin_url, interact, needs_verification,
    official_login_url,
)
from app.wecom.parsing import describe_wecom_error, extract_self_built_apps

logger = logging.getLogger(__name__)

LOGIN_URL = "https://work.weixin.qq.com/wework_admin/loginpage_wx?from=myhome"
LOGIN_WAIT_SECONDS = 180
NETWORK_IDLE_TIMEOUT_MS = 8_000

_QR_FRAME_ELEMENT_SELECTORS = ("img", "canvas")
_QR_PAGE_ELEMENT_SELECTORS = (
    "img.ww_login_qrcode",
    ".login_qrcode img",
    "[class*='qrcode'] img",
    "img[src^='data:image']",
)
_QR_PAGE_CONTAINER_SELECTORS = (".ww_wechatQrCode", "#wx_reg")
_RECORDED_RESOURCE_TYPES = {"xhr", "fetch", "document"}
_MAX_RECORDED_BODY_CHARS = 200_000
_DEBUG_FILE_NAME = "wecom_discover_debug.json"
# 会话失效时后台返回的是登录页网页，用这些特征把它和正常 JSON 响应区分开
_LOGIN_PAGE_MARKERS = ("loginpage_wx", "login_qrcode", "ww_login_qrcode", "扫码登录")


class WeComAdminError(RuntimeError):
    """企业微信管理后台自动化失败。"""


class WeComAdminSession:
    """持有唯一的浏览器上下文，供登录、发现应用与请求重放共用。"""

    def __init__(
        self,
        *,
        state_path: Path,
        headless: bool,
        channel: str,
        timeout_ms: int,
        apps_url_provider: Callable[[], str],
    ) -> None:
        self._state_path = state_path
        self._headless = headless
        self._channel = channel
        self._timeout_ms = timeout_ms
        self._apps_url_provider = apps_url_provider
        self._operation_lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._login_task: asyncio.Task | None = None
        self._login_page: Page | None = None
        self._login_state = WeComLoginState(status="idle", updated_at=datetime.now(timezone.utc))

    def login_state(self) -> WeComLoginState:
        """返回当前登录状态快照。"""
        return self._login_state

    def login_pending(self) -> bool:
        """登录过程中不可另开后台页或重放写请求。"""
        return self._login_state.attempt_id is not None

    async def start_login(self) -> WeComLoginState:
        """打开管理后台登录页并抓取二维码，随后在后台等待扫码结果。"""
        async with self._operation_lock:
            await self._discard_previous_login_page()
            self._set_state("waiting_scan", attempt_id=secrets.token_hex(16), message="正在打开登录页")
            try:
                # 重新扫码使用独立的新上下文，旧后台标签页和失效 Cookie 不能参与本次判断。
                await self._ensure_browser(fresh=True)
                page = await self._require_context().new_page()
                self._login_page = page
                await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=self._timeout_ms)
                qr = None
                if not admin_url(page.url) and not await needs_verification(page):
                    qr = await self._capture_qr(page)
                self._set_state(
                    "waiting_scan" if qr else "waiting_verification",
                    attempt_id=self._login_state.attempt_id, qr_png_base64=qr,
                    expires_at=datetime.now(timezone.utc) + timedelta(seconds=LOGIN_WAIT_SECONDS),
                    message="请使用企业微信扫码" if qr else "请在官方登录页完成验证",
                )
                self._login_task = asyncio.create_task(self._wait_for_login())
            except (PlaywrightError, WeComAdminError, OSError) as error:
                await self._end_login("打开企业微信登录页失败，请重试")
                raise WeComAdminError(self._login_state.message) from error
            return self._login_state

    async def login_action(self, event: LoginAction) -> bytes | None:
        """只允许操作未过期的本轮登录，结束后拒绝所有迟到的按键与截图请求。"""
        async with self._operation_lock:
            state = self._login_state
            if (state.attempt_id != event.attempt_id or not state.expires_at
                    or datetime.now(timezone.utc) >= state.expires_at):
                raise WeComAdminError("本次登录已结束，请刷新登录状态")
            if event.action == "cancel":
                await self._discard_previous_login_page()
                self._set_state("idle", message="已取消登录")
                return None
            page = self._current_login_page()
            if not page:
                raise WeComAdminError("登录窗口已关闭")
            try:
                return await interact(page, event)
            except ValueError as error:
                raise WeComAdminError(str(error)) from None
            except PlaywrightError:
                raise WeComAdminError("验证页面正在切换，请稍后重试") from None

    async def ensure_logged_in(self) -> None:
        """确认管理后台登录态仍有效，失效时抛出可读异常。"""
        async with self._operation_lock:
            await self._ensure_logged_in_locked(verify_session=True)

    async def discover_apps(self) -> list[WeComApp]:
        """打开应用管理页，从后台自身的 XHR 响应中提取自建应用清单。"""
        if self._operation_lock.locked():
            raise WeComAdminError("上一次自动发现还在进行中，请稍候再试")
        async with self._operation_lock:
            await self._ensure_logged_in_locked()
            for payload in await self._capture_app_list_payloads():
                apps = extract_self_built_apps(payload)
                if apps:
                    return apps

            raise WeComAdminError(
                "未能在应用管理页捕获到自建应用列表（详情见 data/wecom_discover_debug.json），"
                "或在页面中手工粘贴应用清单"
            )

    async def _capture_app_list_payloads(self) -> list[object]:
        """打开应用管理页，返回后台应用列表响应的 JSON 载荷（调用方需已持有操作锁）。"""
        context = self._require_context()
        page = self._authenticated_page()
        created_page = page is None
        if page is None:
            page = await context.new_page()
        recorder = _ResponseRecorder()
        context.on("response", recorder.handle_response)
        try:
            for candidate_url in self._candidate_apps_urls():
                if page.url == candidate_url:
                    # 已经在目标地址时 goto 不会产生网络请求，必须强制刷新
                    await page.reload(wait_until="domcontentloaded", timeout=self._timeout_ms)
                else:
                    await page.goto(
                        candidate_url, wait_until="domcontentloaded", timeout=self._timeout_ms
                    )
                await _wait_for_network_idle(page)
                await recorder.drain()
                if recorder.payloads():
                    break
            if not self._is_admin_frame(page.url):
                raise WeComAdminError("企业微信管理后台登录态已失效，请重新扫码登录后再试")
            # 成功也留一份记录，便于核对抓到的到底是哪些应用与响应结构
            await self._dump_discovery_debug(page, recorder)
            return recorder.payloads()
        finally:
            context.remove_listener("response", recorder.handle_response)
            await recorder.drain()
            if created_page:
                await page.close()

    def _candidate_apps_urls(self) -> list[str]:
        configured = self._apps_url_provider()
        frame_root = "https://work.weixin.qq.com/wework_admin/frame"
        # 新版后台用 #/apps 形式的路由，旧的 #apps 会被重定向回首页
        candidates = [configured, f"{frame_root}#/apps", frame_root]
        return list(dict.fromkeys(candidates))

    async def _dump_discovery_debug(self, page: Page, recorder: _ResponseRecorder) -> None:
        """把发现失败时的页面与响应摘要写盘，便于按真实结构适配。"""
        try:
            body_text = await page.inner_text("body")
        except PlaywrightError:
            body_text = ""
        try:
            page_title = await page.title()
        except PlaywrightError:
            page_title = ""
        payload = {
            "page_url": page.url,
            "page_title": page_title,
            "body_text_head": body_text[:1500],
            "responses": [
                {key: value for key, value in record.items() if key != "payload"}
                for record in recorder.records
            ],
        }
        try:
            self._state_path.parent.joinpath(_DEBUG_FILE_NAME).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as error:
            logger.warning("写入自动发现调试文件失败：%s", error)

    async def replay_request(
        self, template: RequestTemplate, *, agent_id: str, app_id: str, ip: str
    ) -> str:
        """用管理后台的登录态重放录制好的请求。"""
        async with self._operation_lock:
            await self._ensure_logged_in_locked()
            context = self._require_context()
            rendered = template.render(agent_id=agent_id, app_id=app_id, ip=ip)
            headers = filter_replay_headers(rendered.headers)
            if rendered.body is not None and not _has_header(headers, "content-type"):
                headers["Content-Type"] = "application/json"
            try:
                response = await context.request.fetch(
                    rendered.url,
                    method=rendered.method,
                    headers=headers,
                    data=rendered.body,
                    timeout=self._timeout_ms,
                )
            except PlaywrightError as error:
                raise WeComAdminError(f"重放可信 IP 请求失败：{error}") from error
            text = await response.text()
            if response.status >= 400:
                raise WeComAdminError(
                    f"企业微信返回 HTTP {response.status}：{text[:200]}"
                )
            # 登录态失效时后台会把登录页网页当成接口响应返回，HTTP 状态同样是 200
            if _looks_like_login_page(text):
                self._set_state("failed", message="企业微信登录态已失效，请重新扫码")
                raise WeComAdminError("企业微信返回了登录页，登录态已失效，请重新扫码登录")
            if _looks_like_html(text):
                raise WeComAdminError("企业微信返回的是网页而不是接口 JSON，请重新录制请求模板")
            # 后台拒绝写入时同样是 200，只把原因写在响应体里，必须解析出来
            error_detail = describe_wecom_error(text)
            if error_detail is not None:
                raise WeComAdminError(f"企业微信拒绝了本次请求：{error_detail}")
            return text

    async def _ensure_logged_in_locked(self, *, verify_session: bool = False) -> None:
        """在已持有操作锁的情况下确认登录态，必要时用已保存的登录态恢复。

        ``verify_session`` 为真时，即使进程内状态已是「已登录」也重新访问一次后台，
        否则企业微信侧会话过期后，内存里的陈旧状态会一直骗过后面的请求。
        """
        if self.login_pending():
            raise WeComAdminError("请先完成企业微信扫码和安全验证，同步已暂停")
        if self._login_state.status == "logged_in" and not verify_session:
            return
        await self._ensure_browser()
        context = self._require_context()
        page = self._authenticated_page()
        created_page = page is None
        if page is None:
            page = await context.new_page()
        try:
            await page.goto(
                self._apps_url_provider(), wait_until="domcontentloaded", timeout=self._timeout_ms
            )
            # 登录态失效时后台会跳回登录页，等网络安静下来再判断，避免误判成已登录
            await _wait_for_network_idle(page)
            if not await admin_ready(page):
                self._set_state("failed", message="企业微信登录态已失效，请重新扫码")
                raise WeComAdminError("企业微信登录态已失效，请重新扫码登录")
            await self._mark_logged_in()
        finally:
            if created_page:
                await page.close()

    def _authenticated_page(self) -> Page | None:
        """返回当前已登录管理后台的标签页，优先使用扫码时那个页面。"""
        pages = self._context.pages if self._context is not None else []
        return select_authenticated_page(self._login_page, pages)

    async def close(self) -> None:
        """关闭浏览器与 Playwright，进程退出时调用。"""
        if self._login_task is not None:
            self._login_task.cancel()
            try:
                await self._login_task
            except (asyncio.CancelledError, PlaywrightError):
                pass
            self._login_task = None
        if self._context is not None:
            await self._context.close()
            self._context = None
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    async def _ensure_browser(self, *, fresh: bool = False) -> None:
        if self._context is not None:
            return
        try:
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            launch_options: dict[str, object] = {
                "headless": self._headless,
                "args": ["--no-sandbox", "--disable-dev-shm-usage"],
            }
            if self._channel:
                # 本机没有 Playwright 自带 Chromium 时，直接复用系统 Chrome / Edge
                launch_options["channel"] = self._channel
            if self._browser is None:
                self._browser = await self._playwright.chromium.launch(**launch_options)
        except (PlaywrightError, OSError) as error:
            raise WeComAdminError(
                "Chromium 启动失败，非 Docker 部署请先执行 playwright install chromium。"
                f"原始错误：{error}"
            ) from error
        storage_state = str(self._state_path) if not fresh and self._state_path.exists() else None
        self._context = await self._browser.new_context(
            storage_state=storage_state, locale="zh-CN", viewport={"width": 1440, "height": 900}
        )
        self._context.set_default_timeout(self._timeout_ms)

    def _current_login_page(self) -> Page | None:
        # 某些安全验证会另开窗口，关闭后回到原扫码页。
        pages = self._require_context().pages
        return next((p for p in reversed(pages) if not p.is_closed()), None)

    async def _wait_for_login(self) -> None:
        ready_page = None
        while True:
            async with self._operation_lock:
                state = self._login_state
                if not state.expires_at or datetime.now(timezone.utc) >= state.expires_at:
                    await self._end_login("登录超时，请重新扫码")
                    return
                page = self._current_login_page()
                if page is None:
                    await self._end_login("登录窗口已关闭，请重新扫码")
                    return
                try:
                    if await admin_ready(page):
                        # 后台外壳有时先于安全验证弹窗加载，连续两轮确认。
                        if ready_page is page:
                            self._login_page = page
                            await self._mark_logged_in()
                            return
                        ready_page = page
                    else:
                        ready_page = None
                        if (state.status == "waiting_scan" and official_login_url(page.url)
                                and await needs_verification(page)):
                            self._set_state("waiting_verification", attempt_id=state.attempt_id,
                                            expires_at=state.expires_at, message="请在官方登录页完成安全验证")
                except PlaywrightError:
                    # 导航期间旧 frame 可能已被销毁，下一轮重新识别，不能据此认定成功。
                    ready_page = None
                except OSError:
                    await self._end_login("无法保存登录状态，请检查数据目录权限")
                    return
            await asyncio.sleep(1)

    async def _mark_logged_in(self) -> None:
        context = self._context
        if context is not None:
            await context.storage_state(path=str(self._state_path))
        self._set_state("logged_in", message="已登录企业微信管理后台")

    async def _capture_qr(self, page: Page) -> str | None:
        """二维码位于 login_qrcode 跨域 iframe 里，先取 iframe 内的图片再退回容器截图。"""
        qr_frame = page.frame_locator(QR_FRAME_SELECTOR)
        captured = await _screenshot_first_visible(qr_frame.locator(", ".join(_QR_FRAME_ELEMENT_SELECTORS)))
        if captured:
            return captured
        selectors = _QR_PAGE_ELEMENT_SELECTORS + _QR_PAGE_CONTAINER_SELECTORS
        return await _screenshot_first_visible(page.locator(", ".join(selectors)))

    def _set_state(self, status: str, **updates: object) -> None:
        payload = {
            "status": status,
            "updated_at": datetime.now(timezone.utc),
            "message": "",
        }
        payload.update(updates)
        self._login_state = WeComLoginState.model_validate(payload)

    def _require_context(self) -> BrowserContext:
        if self._context is None:
            raise WeComAdminError("浏览器会话尚未初始化，请先执行扫码登录")
        return self._context

    async def _discard_previous_login_page(self) -> None:
        """重复点击扫码时取消上一轮等待并关掉旧二维码，避免页面堆积。"""
        if self._login_task is not None and not self._login_task.done():
            self._login_task.cancel()
            await asyncio.gather(self._login_task, return_exceptions=True)
        self._login_task = None
        await self._end_login("登录已结束")

    async def _end_login(self, message: str) -> None:
        self._set_state("failed", message=message)
        self._login_page = None
        if self._context is not None:
            context, self._context = self._context, None
            await context.close()

    @staticmethod
    def _is_admin_frame(url: str) -> bool:
        return admin_url(url)


class _ResponseRecorder:
    """收集后台页面的响应，用于发现应用列表，失败时也能留档排查。"""

    def __init__(self) -> None:
        self.records: list[dict[str, object]] = []
        self._tasks: set[asyncio.Task] = set()

    def handle_response(self, response: Response) -> None:
        if response.request.resource_type not in _RECORDED_RESOURCE_TYPES:
            return
        if response.status != 200:
            return
        self._tasks.add(asyncio.create_task(self._capture(response)))

    async def drain(self) -> None:
        if not self._tasks:
            return
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def payloads(self) -> list[object]:
        """返回已经解析成 JSON 的响应载荷（只含带应用编号的那些响应）。"""
        return [
            record["payload"] for record in self.records if record.get("payload") is not None
        ]

    async def _capture(self, response: Response) -> None:
        try:
            body = await response.text()
        except PlaywrightError:
            return
        body = body[:_MAX_RECORDED_BODY_CHARS]
        lowered = body.lower()
        payload: object | None = None
        if "agentid" in lowered or "app_id" in lowered:
            try:
                payload = json.loads(body)
            except ValueError:
                payload = None
        self.records.append(
            {
                "url": response.url,
                "resource_type": response.request.resource_type,
                "content_type": (response.headers or {}).get("content-type", ""),
                "length": len(body),
                "has_agentid": "agentid" in lowered,
                "has_app_id": "app_id" in lowered,
                "matched_keys": [
                    key
                    for key in ("agentid", "agent_id", "app_id", "appId", "agentId")
                    if key.lower() in lowered
                ],
                "preview": body[:300],
                "payload_preview": body[:2000] if "app_id" in lowered else "",
                "app_entry_samples": _sample_app_entries(payload),
                "payload": payload,
            }
        )


def _sample_app_entries(payload: object, limit: int = 3) -> list[dict[str, str]]:
    """从响应里挑出前几条疑似应用条目，只保留字段名与短值，便于排障。"""
    samples: list[dict[str, str]] = []
    for entry in _iter_mapping_dicts(payload):
        if not any(str(key).lower() in {"app_id", "appid", "agentid", "agent_id"} for key in entry):
            continue
        samples.append(
            {
                str(key): (
                    str(value)[:60]
                    if isinstance(value, (str, int, float, bool)) or value is None
                    else f"<{type(value).__name__}>"
                )
                for key, value in list(entry.items())[:20]
            }
        )
        if len(samples) >= limit:
            break
    return samples


def _iter_mapping_dicts(payload: object):
    if isinstance(payload, dict):
        yield payload
        for value in payload.values():
            yield from _iter_mapping_dicts(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _iter_mapping_dicts(item)


async def _screenshot_first_visible(locator) -> str | None:
    """截图第一个可见元素，找不到或截图失败时返回 None 交给下一个策略。"""
    target = locator.first
    try:
        await target.wait_for(state="visible", timeout=5_000)
        png_bytes = await target.screenshot()
    except (PlaywrightTimeoutError, PlaywrightError) as error:
        logger.debug("二维码候选元素不可用：%s", error)
        return None
    return base64.b64encode(png_bytes).decode("ascii")


async def _wait_for_network_idle(page: Page) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        logger.debug("等待应用管理页网络空闲超时，继续解析已捕获的响应")


def _has_header(headers: dict[str, str], name: str) -> bool:
    return any(key.lower() == name.lower() for key in headers)


def _looks_like_html(body: str) -> bool:
    """接口本应返回 JSON，返回网页基本意味着请求没落到真接口上。"""
    return body.lstrip().startswith("<")


def _looks_like_login_page(body: str) -> bool:
    """按特征判断响应体是不是企业微信登录页。"""
    lowered = body.lower()
    return any(marker in lowered for marker in _LOGIN_PAGE_MARKERS)


def select_authenticated_page(login_page: Page | None, pages: list[Page]) -> Page | None:
    """在候选标签页里挑出真正登录了管理后台的那个。"""
    if login_page is not None and not login_page.is_closed():
        if WeComAdminSession._is_admin_frame(login_page.url):
            return login_page
    for candidate in pages:
        if candidate.is_closed():
            continue
        if WeComAdminSession._is_admin_frame(candidate.url):
            return candidate
    return None
