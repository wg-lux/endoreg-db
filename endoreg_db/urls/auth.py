from django.urls import path

from endoreg_db.views import (
    csrf_token_view,
    keycloak_callback,
    keycloak_login,
    public_home,
)

urlpatterns = [
    # Authentication endpoints
    path("endoreg_db/", public_home, name="public_home"),
    path("login/", keycloak_login, name="keycloak_login"),
    path("login/callback/", keycloak_callback, name="keycloak_callback"),
    path("conf/", csrf_token_view, name="csrf_token"),
]
