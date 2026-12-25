from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.accounts.middleware import AUTH_RATE_LIMIT


class AdminLoginRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_repeated_admin_logins_are_throttled(self):
        url = reverse("admin:login")
        data = {"username": "admin@example.com", "password": "wrong"}
        for _ in range(AUTH_RATE_LIMIT):
            self.assertEqual(self.client.post(url, data).status_code, 200)

        self.assertEqual(self.client.post(url, data).status_code, 429)
        self.assertEqual(self.client.get(url).status_code, 200)
