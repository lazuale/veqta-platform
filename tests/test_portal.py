from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class PortalTests(TestCase):
    def test_login_page_uses_local_styles_and_labels(self):
        response = self.client.get(reverse("login"))
        self.assertContains(response, "portal/vendor/bootstrap/5.3.9/bootstrap.min.css")
        self.assertContains(response, 'for="id_username"')
        self.assertContains(response, 'for="id_password"')

    def test_password_change_is_native_and_preserves_session(self):
        user = get_user_model().objects.create_user(
            username="employee", password="original-password-42"
        )
        self.client.force_login(user)
        account_link = f'href="{reverse("account")}"'
        page = self.client.get(reverse("password_change"))
        self.assertContains(page, f"{account_link}>Учётная запись</a>")
        self.assertContains(page, f"{account_link}>Отмена</a>")
        response = self.client.post(
            reverse("password_change"),
            {
                "old_password": "original-password-42",
                "new_password1": "replacement-password-73",
                "new_password2": "replacement-password-73",
            },
        )
        self.assertRedirects(response, reverse("password_done"))
        self.assertContains(
            self.client.get(reverse("password_done")),
            f"{account_link}>Вернуться к учётной записи</a>",
        )
        user.refresh_from_db()
        self.assertTrue(user.check_password("replacement-password-73"))
        self.assertContains(self.client.get(reverse("home")), user.username)
