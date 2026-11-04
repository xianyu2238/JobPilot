"""Local login helper and real-data search probe; never solves challenges."""

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings
from app.core.errors import AppError
from app.schemas.jobs import BossSearchInput
from app.services.boss_service import BossJobService, launch_options, state_path, search_url
from app.services.boss_parser import blocked_page, parse_job_cards
from app.services.boss_session import restore_session_storage, save_session


def login(settings, query, auto_save=False):
    if settings.boss_collector == "drission":
        return login_drission(settings, query, auto_save)
    from playwright.sync_api import sync_playwright, Error as BrowserError

    saved = state_path(settings)
    saved.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(**launch_options(settings, headless=False))
        try:
            options = {"locale": "zh-CN"}
            if saved.exists():
                options["storage_state"] = str(saved)
            context = browser.new_context(**options)
            restore_session_storage(context, saved)
            page = context.new_page()
            page.goto(search_url(query), wait_until="domcontentloaded")
            if auto_save:
                print("请在浏览器中手动完成搜索页验证；实际职位列表出现后会自动保存并关闭窗口。", flush=True)
                deadline = time.monotonic() + 240
                while time.monotonic() < deadline:
                    if page.is_closed():
                        raise AppError(409, "BOSS_LOGIN_NOT_READY", "窗口已关闭，未保存新的会话。")
                    try:
                        html = page.content()
                    except BrowserError as exc:
                        if "navigat" not in str(exc).lower():
                            raise
                        page.wait_for_timeout(500)
                        continue
                    if not blocked_page(page.url, html) and parse_job_cards(html):
                        break
                    page.wait_for_timeout(1000)
                else:
                    raise AppError(408, "BOSS_LOGIN_NOT_READY", "尚未出现可读取的搜索列表，未覆盖原会话。")
            else:
                input("请在浏览器中自行登录并完成搜索页验证，确认能查看招聘列表后，回到此终端按 Enter 保存会话（不要提前关闭浏览器）。")
            html = page.content()
            cards = parse_job_cards(html)
            if blocked_page(page.url, html) or not cards:
                raise AppError(409, "BOSS_LOGIN_NOT_READY", "当前页面仍未出现可读取的职位列表，未覆盖原会话。请在具体搜索页完成验证后再保存。")
            save_session(context, page, saved)
            print(json.dumps({"ok": True, "search_page_readable": True, "visible_jobs": len(cards)}, ensure_ascii=True))
        finally:
            browser.close()


def login_drission(settings, query, auto_save=False):
    from app.services.boss_drission import LIST_RESPONSE, open_page, wait_job_packet, parse_job_response

    with open_page(settings) as page:
        page.listen.start(LIST_RESPONSE)
        try:
            page.get(search_url(query), retry=0, timeout=20)
            if auto_save:
                print("请在专用招聘浏览器中登录或完成验证；取得实际职位响应后会自动保留配置并关闭窗口。", flush=True)
            else:
                input("请在专用浏览器中完成登录/验证并打开目标岗位列表，再回到终端按 Enter 验证。")
            deadline = time.monotonic() + (240 if auto_save else 20)
            while time.monotonic() < deadline:
                packet = wait_job_packet(page, deadline, allow_verification=auto_save)
                try:
                    jobs = parse_job_response(packet.response.body)
                    break
                except AppError as exc:
                    if not auto_save or exc.code != "BOSS_LOGIN_REQUIRED":
                        raise
            else:
                raise AppError(408, "BOSS_LOGIN_NOT_READY", "仍未取得实际职位响应，登录后的采集尚未通过验证。")
            print(json.dumps({"ok": True, "search_response_verified": True, "visible_jobs": len(jobs),
                              "session": "persistent_browser_profile"}, ensure_ascii=True))
        finally:
            page.listen.stop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["login", "search"])
    parser.add_argument("--keyword", default="Python 后端")
    parser.add_argument("--city", default="上海")
    parser.add_argument("--job-type", choices=["fulltime", "internship"], default="fulltime")
    parser.add_argument("--auto-save", action="store_true", help="登录时等待搜索列表出现后自动保存，不需要终端确认")
    args = parser.parse_args()
    settings = Settings()
    try:
        if args.action == "login":
            query = BossSearchInput(keyword=args.keyword, city=args.city, job_type=args.job_type)
            login(settings, query, args.auto_save)
        else:
            query = BossSearchInput(keyword=args.keyword, city=args.city, job_type=args.job_type)
            result = asyncio.run(BossJobService(settings).search(query))
            print(json.dumps(result.model_dump(mode="json"), ensure_ascii=True))
    except AppError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, ensure_ascii=True))
        raise SystemExit(1)
    except Exception:
        print(json.dumps({"ok": False, "code": "BOSS_BROWSER_ERROR", "message": "浏览器连接已中断或页面读取失败，未确认本次采集成功。可重新运行登录助手。"}, ensure_ascii=True))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
