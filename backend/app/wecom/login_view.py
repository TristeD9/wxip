"""仅在本轮登录期间向管理员提供企业微信页面的受限远程视图。"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from playwright.async_api import Page
from pydantic import BaseModel, ConfigDict, Field

LOGIN_HOSTS = {"work.weixin.qq.com", "open.work.weixin.qq.com", "open.weixin.qq.com"}
QR_FRAME_SELECTOR = "iframe[src*='login_qrcode']"
VERIFY_TEXT = re.compile(r"短信验证|安全验证|身份验证|手机验证|验证码|发送短信|二次验证|verification code", re.I)
VERIFY_INPUT = (
    'input[autocomplete="one-time-code"]:visible, input[placeholder*="验证码"]:visible,'
    'input[name*="sms" i]:visible, input[inputmode="numeric"]:visible'
)


class LoginAction(BaseModel):
    """只接受相对坐标、单个数字或有限的编辑键，不接受脚本、URL 或任意文本。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    attempt_id: str = Field(min_length=1, max_length=64)
    action: Literal["view", "click", "key", "cancel"]
    x: float | None = Field(default=None, ge=0, lt=1)
    y: float | None = Field(default=None, ge=0, lt=1)
    key: str | None = Field(default=None, pattern=r"^([0-9]|Backspace|Enter|Tab|Delete)$", repr=False)


def official_login_url(url: str) -> bool:
    """只接受已知的企业微信 HTTPS 来源。"""
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc in LOGIN_HOSTS


def admin_url(url: str) -> bool:
    """登录重定向参数中的 frame 地址不代表已进入后台。"""
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc == "work.weixin.qq.com"
            and parts.path.rstrip("/") == "/wework_admin/frame")


async def needs_verification(page: Page) -> bool:
    """检查主页面及可见的跨域登录框，不读取输入值。"""
    for frame in page.frames:
        if frame != page.main_frame:
            if not await (await frame.frame_element()).is_visible():
                continue
        if await frame.locator(VERIFY_INPUT).count():
            return True
        if await frame.get_by_text(VERIFY_TEXT).filter(visible=True).count():
            return True
    return False


async def admin_ready(page: Page) -> bool:
    """后台导航可见且没有登录或验证提示，才能复用会话。"""
    if not admin_url(page.url) or await page.locator(QR_FRAME_SELECTOR + ":visible").count():
        return False
    navigation = page.get_by_text(re.compile(r"^(应用管理|我的企业|通讯录|管理工具|退出登录)$"))
    return bool(await navigation.filter(visible=True).count()) and not await needs_verification(page)


async def allowed_view(page: Page) -> bool:
    """不向交互窗口转发已登录后台或跳转至外站的页面。"""
    if page.is_closed() or not official_login_url(page.url):
        return False
    if admin_url(page.url) and not await needs_verification(page):
        return False
    for frame in page.frames:
        if frame == page.main_frame or frame.url in ("about:blank", "about:srcdoc"):
            continue
        if not official_login_url(frame.url) and await (await frame.frame_element()).is_visible():
            return False
    return True


async def interact(page: Page, event: LoginAction) -> bytes | None:
    """将单次操作交给当前登录页；画面只在请求期间驻留内存。"""
    if not await allowed_view(page):
        raise ValueError("当前页面不可交互，请等待登录结果或重新扫码")
    if event.action == "view":
        url = page.url
        image = await page.screenshot(
            type="jpeg", quality=78, timeout=2500,
            style="input, textarea { -webkit-text-security: disc !important; }",
        )
        if url != page.url or not await allowed_view(page):
            raise ValueError("登录页面正在切换")
        return image
    if event.action == "click" and event.x is not None and event.y is not None:
        size = page.viewport_size
        if size:
            await page.mouse.click(event.x * size["width"], event.y * size["height"])
            return None
    if event.action == "key" and event.key:
        await page.keyboard.press(event.key)
        return None
    raise ValueError("不支持的验证操作")
