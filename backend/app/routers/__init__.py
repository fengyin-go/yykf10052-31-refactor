"""业务路由汇总：签名登记内核路由先注册，通用资源路由随后按模块 key 分派。"""
from __future__ import annotations

from app.routers import resource, signing

ROUTERS = [signing, resource]
