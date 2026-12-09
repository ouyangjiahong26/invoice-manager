"""本机健康检查端点：桌面壳与本地 Web 服务的启动方用它探测服务是否就绪。"""

from django.contrib.auth.decorators import login_not_required
from django.http import HttpRequest, HttpResponse


@login_not_required
def healthz(request: HttpRequest) -> HttpResponse:
    return HttpResponse("ok")
