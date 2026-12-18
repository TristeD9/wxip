"""交互登录时的来源限制、状态转换与会话隔离。"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from pydantic import ValidationError

from app.wecom.admin_browser import LOGIN_WAIT_SECONDS, WeComAdminError, WeComAdminSession
from app.wecom.login_view import LoginAction, admin_ready, admin_url, allowed_view, official_login_url

FRAME = "https://work.weixin.qq.com/wework_admin/frame"


def session_for(tmp_path):
    return WeComAdminSession(state_path=tmp_path / "state.json", headless=True, channel="",
                             timeout_ms=5000, apps_url_provider=lambda: FRAME)


@pytest.mark.parametrize("url", ["http://work.weixin.qq.com/", "https://work.weixin.qq.com.example.org/",
                                 "https://example.org/?to=https://work.weixin.qq.com/wework_admin/frame"])
def test_disallow_external_origin(url):
    assert not admin_url(url)
    assert not official_login_url(url)


@pytest.mark.parametrize("event", [{"action": "click", "x": 1}, {"action": "key", "key": "Control+L"},
                                   {"action": "view", "url": FRAME}, {"action": "navigate"}])
def test_invalid_actions(event):
    with pytest.raises(ValidationError):
        LoginAction(attempt_id="test", **event)


async def test_login_expiry_and_stale_actions(tmp_path):
    session = session_for(tmp_path)
    session._context = SimpleNamespace(close=AsyncMock())
    session._set_state("waiting_verification", attempt_id="new",
                       expires_at=datetime.now(timezone.utc) + timedelta(seconds=10))
    with pytest.raises(WeComAdminError, match="已结束"):
        await session.login_action(LoginAction(attempt_id="old", action="cancel"))
    with pytest.raises(WeComAdminError, match="已暂停"):
        await session.ensure_logged_in()
    session._set_state("waiting_scan", attempt_id="new", expires_at=datetime.now(timezone.utc))
    await session._wait_for_login()
    assert session.login_state().status == "failed"
    assert not session.login_pending()
    assert session._context is None


async def test_browser_login_with_verification_if_chromium_installed(tmp_path, monkeypatch):
    """拦截全部网络请求，用本地模拟的跨域扫码、短信验证和后台页驱动真实 Chromium。"""
    session = session_for(tmp_path)
    async with async_playwright() as playwright:
        session._playwright = playwright
        try:
            session._browser = await playwright.chromium.launch(headless=True)
        except PlaywrightError as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("本机未安装 Chromium Headless Shell")
            raise
        ensure = session._ensure_browser

        async def route(request_route):
            url = request_route.request.url
            if "loginpage_wx" in url:
                html = '<iframe src="https://open.work.weixin.qq.com/login_qrcode"></iframe>'
            elif "login_qrcode" in url:
                html = '<canvas width="210" height="210"></canvas>'
            else:
                html = '<nav>应用管理</nav><div id="verify">安全验证<input inputmode="numeric"></div>'
            await request_route.fulfill(content_type="text/html; charset=utf-8", body=html)

        async def prepare(**kwargs):
            await ensure(**kwargs)
            await session._context.route("**/*", route)

        monkeypatch.setattr(session, "_ensure_browser", prepare)
        try:
            state = await session.start_login()
            assert state.status == "waiting_scan" and state.qr_png_base64
            assert 178 < (state.expires_at - state.updated_at).total_seconds() <= LOGIN_WAIT_SECONDS
            page = session._login_page
            await page.frames[1].set_content('<label>短信验证码<input inputmode="numeric"></label>')
            for _ in range(40):
                if session.login_state().status == "waiting_verification":
                    break
                await asyncio.sleep(0.1)
            assert session.login_state().status == "waiting_verification"
            assert not session.login_state().qr_png_base64

            async def send(action, **kwargs):
                return await session.login_action(LoginAction(attempt_id=state.attempt_id, action=action, **kwargs))

            assert (await send("view")).startswith(b"\xff\xd8")
            field = page.frames[1].locator("input")
            box = await field.bounding_box()
            await send("click", x=(box["x"] + 5) / 1440, y=(box["y"] + 5) / 900)
            await send("key", key="3")
            assert await field.input_value() == "3"
            await page.goto(FRAME)
            assert not await admin_ready(page)
            assert await allowed_view(page)
            assert not session._state_path.exists()
            await page.locator("#verify").evaluate("element => element.remove()")
            assert not await allowed_view(page)
            await asyncio.wait_for(session._login_task, timeout=6)
            assert session.login_state().status == "logged_in"
            assert session._state_path.exists()
            with pytest.raises(WeComAdminError):
                await send("view")
            new_state = await session.start_login()
            await session.login_action(LoginAction(attempt_id=new_state.attempt_id, action="cancel"))
            assert not session.login_pending()
            assert session._context is None
        finally:
            await session.close()
