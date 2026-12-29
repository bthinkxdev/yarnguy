"""Tests for the storefront unique-visitor counter."""

from __future__ import annotations

from django.test import TestCase

from reports.models import SiteVisitor

CHROME_PHONE = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
INSTAGRAM_IN_APP_BROWSER = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36 Instagram 458.0.0.58.163 Android "
    "(34/14; 420dpi; 1080x2340; samsung; SM-S918B; dm3q; qcom; en_IN; 725392870)"
)
INSTAGRAM_APP_FETCH = "Instagram 458.0.0.58.163 Android (34/14; 420dpi; 1080x2340; samsung; SM-S918B)"
FACEBOOK_IN_APP_BROWSER = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36 [FB_IAB/FB4A;FBAV/470.0.0.0.0;]"
)

#every one of these is something that fetched the storefront without being a customer
BOT_USER_AGENTS = {
    "facebook link preview": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "meta crawler posing as chrome": (
        "Mozilla/5.0 (Linux; Android 5.0) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Mobile Safari/537.36 (compatible; meta-webindexer/1.1 crawler)"
    ),
    "meta external agent": "meta-externalagent/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler)",
    "bing": "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
    "googlebot": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "whatsapp preview": "WhatsApp/2.23.20.0 A",
    "curl": "curl/8.4.0",
    "python": "python-httpx/0.27.0",
    "headless chrome": "Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/120.0.0.0 Safari/537.36",
    "no user agent": "",
}


class SiteVisitorCounterTests(TestCase):
    def visit(self, user_agent: str, path: str = "/"):
        kwargs = {"HTTP_USER_AGENT": user_agent} if user_agent else {}
        return self.client.get(path, **kwargs)

    def test_a_real_browser_is_counted_once_a_day(self):
        self.visit(CHROME_PHONE)
        self.visit(CHROME_PHONE, "/shop/")
        self.assertEqual(SiteVisitor.objects.count(), 1)

    def test_the_instagram_and_facebook_in_app_browsers_are_counted(self):
        for user_agent in (INSTAGRAM_IN_APP_BROWSER, FACEBOOK_IN_APP_BROWSER):
            with self.subTest(user_agent=user_agent[-40:]):
                SiteVisitor.objects.all().delete()
                self.client.cookies.clear()
                self.visit(user_agent)
                self.assertEqual(SiteVisitor.objects.count(), 1)

    def test_the_instagram_app_own_request_is_counted(self):
        self.visit(INSTAGRAM_APP_FETCH)
        self.assertEqual(SiteVisitor.objects.count(), 1)

    def test_bots_are_not_counted(self):
        for name, user_agent in BOT_USER_AGENTS.items():
            with self.subTest(bot=name):
                response = self.visit(user_agent)
                self.assertEqual(response.status_code, 200)
                self.client.cookies.clear()
        self.assertEqual(SiteVisitor.objects.count(), 0)

    def test_a_bot_does_not_hide_the_next_real_visit(self):
        self.visit(BOT_USER_AGENTS["curl"])
        self.visit(CHROME_PHONE)
        self.assertEqual(SiteVisitor.objects.count(), 1)
