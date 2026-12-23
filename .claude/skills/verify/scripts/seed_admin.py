# Opt-in admin operator, run inside `manage.py shell` by `verify.sh seed-admin`. The account exists only
# in this throwaway instance, which listens on 127.0.0.1. Each run resets its password.
from django.contrib.auth import get_user_model

USERNAME, PASSWORD = "verify-admin", "verify-only"

operator, _ = get_user_model().objects.get_or_create(username=USERNAME)
operator.is_staff = operator.is_superuser = operator.is_active = True
operator.set_password(PASSWORD)
operator.save()

print(f"verify-seed-admin: log in at /admin/ as {USERNAME}, password {PASSWORD}")
