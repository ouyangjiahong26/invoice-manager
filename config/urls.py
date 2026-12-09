from django.contrib import admin
from django.urls import include, path

from core import oidc as core_oidc
from config import health
from core import views as core_views

urlpatterns = [
    path("admin/", admin.site.urls),
    # 本机健康检查：桌面壳与本地 Web 服务的启动方探测服务就绪，不要求登录
    path("healthz/", health.healthz, name="healthz"),
    path("oidc/start/", core_oidc.oidc_start, name="oidc_start"),
    path("oidc/callback/", core_oidc.oidc_callback, name="oidc_callback"),
    # 统一登录故障时的管理员应急入口，普通账号会被拒绝；session-check 供边缘 nginx 使用
    path("accounts/login/", core_views.LoginView.as_view(), name="login"),
    path("accounts/logout/", core_views.LogoutView.as_view(), name="logout"),
    path("accounts/session-check/", core_views.session_check, name="session-check"),
    path("", include("core.urls")),
]
