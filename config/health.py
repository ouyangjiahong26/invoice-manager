"""本机健康检查端点：桌面壳与本地 Web 服务的启动方用它探测服务是否就绪。"""

from django.http import HttpRequest, HttpResponse


def healthz(request: HttpRequest) -> HttpResponse:
    return HttpResponse("ok")


# LoginRequiredMiddleware 默认要求全部视图登录，健康检查必须免登录可达
healthz.login_required = False
