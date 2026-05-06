"""Quick smoke test: launch browser, navigate to SF Rec, screenshot, close."""
import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        print("Navigating to SF Rec & Park...")
        await page.goto("https://anc.apm.activecommunities.com/sfrecpark/signin")
        print(f"Page title: {await page.title()}")
        await page.screenshot(path="verify_screenshot.png")
        print("Screenshot saved to verify_screenshot.png")
        await page.wait_for_timeout(3000)  # give you 3 seconds to see it
        await browser.close()

asyncio.run(main())
