"""
OSS-generated base handler for the commerce module.
DO NOT EDIT — regenerated on framework upgrades.
Put app-specific customizations in handler.py (the workspace subclass).
"""
from __future__ import annotations

from typing import Any

from .service import CommerceService


class CommerceBaseHandler:
    def __init__(self, service: CommerceService | None = None) -> None:
        self._service = service or CommerceService()

    async def list_products(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.list_products(ctx, **kwargs)

    async def get_product(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.get_product(ctx, **kwargs)

    async def create_product(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.create_product(ctx, **kwargs)

    async def update_product(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.update_product(ctx, **kwargs)

    async def archive_product(self, ctx, *, product_id: str) -> dict[str, Any]:
        return await self._service.archive_product(ctx, product_id=product_id)

    async def adjust_inventory(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.adjust_inventory(ctx, **kwargs)

    async def get_cart(self, ctx) -> dict[str, Any]:
        return await self._service.get_cart(ctx)

    async def add_cart_item(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.add_cart_item(ctx, **kwargs)

    async def update_cart_item(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.update_cart_item(ctx, **kwargs)

    async def remove_cart_item(self, ctx, *, product_id: str) -> dict[str, Any]:
        return await self._service.remove_cart_item(ctx, product_id=product_id)

    async def clear_cart(self, ctx) -> dict[str, Any]:
        return await self._service.clear_cart(ctx)

    async def start_checkout(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.start_checkout(ctx, **kwargs)

    async def record_checkout_result(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.record_checkout_result(ctx, **kwargs)

    async def list_orders(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.list_orders(ctx, **kwargs)

    async def get_order(self, ctx, *, order_id: str) -> dict[str, Any]:
        return await self._service.get_order(ctx, order_id=order_id)

    async def get_order_summary(self, ctx, *, order_id: str) -> dict[str, Any]:
        return await self._service.get_order_summary(ctx, order_id=order_id)

    async def update_order_status(self, ctx, **kwargs: Any) -> dict[str, Any]:
        return await self._service.update_order_status(ctx, **kwargs)
