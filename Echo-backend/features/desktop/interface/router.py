from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from shared.config import settings
from shared.interface.dependencies import CurrentUser, get_current_user
from shared.security import RateLimitExceeded, RateLimitRule, request_limiter

from features.desktop.domain.entities import DesktopNode, DesktopPairingError
from features.desktop.domain.rules import normalize_capabilities
from features.desktop.infrastructure.container import get_desktop_node_hub, get_desktop_service
from features.desktop.interface.schemas import (
    DesktopNodeListResponse,
    DesktopNodeResponse,
    PairDesktopNodeRequest,
    PairDesktopNodeResponse,
    SharedScreenshotRequest,
)
from features.desktop.public import (
    authenticate_desktop_node,
    enqueue_wechat_message,
    list_desktop_nodes,
    pair_desktop_node,
    persist_wechat_inbound_message,
    relay_wechat_message,
    revoke_desktop_node,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/desktop", tags=["desktop"])


def _client_fingerprint(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "").rsplit(",", 1)[-1].strip()
    host = forwarded or (request.client.host if request.client else "unknown")
    return hashlib.sha256(host.encode("utf-8")).hexdigest()[:24]


def _consume_pairing_limit(request: Request) -> None:
    try:
        request_limiter.consume(
            [
                RateLimitRule(
                    key=f"desktop-pair:{_client_fingerprint(request)}",
                    requests=8,
                    window_seconds=60,
                )
            ]
        )
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many desktop pairing attempts",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc


def _node_response(node, online: bool) -> DesktopNodeResponse:
    return DesktopNodeResponse(
        node_id=node.node_id,
        name=node.name,
        capabilities=list(node.capabilities),
        online=online,
        last_seen_at=node.last_seen_at,
        created_at=node.created_at,
    )


@router.post("/nodes/pair", response_model=PairDesktopNodeResponse)
def pair_node(payload: PairDesktopNodeRequest, request: Request):
    _consume_pairing_limit(request)
    try:
        paired = pair_desktop_node(
            code=payload.code,
            node_name=payload.name,
            fingerprint=payload.fingerprint,
            capabilities=tuple(payload.capabilities),
        )
    except DesktopPairingError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message) from exc
    return PairDesktopNodeResponse(
        node_id=paired.node.node_id,
        user_id=paired.node.user_id,
        name=paired.node.name,
        token=paired.token,
        capabilities=list(paired.node.capabilities),
    )


@router.get("/nodes", response_model=DesktopNodeListResponse)
def get_nodes(current_user: Annotated[CurrentUser, Depends(get_current_user)]):
    nodes = list_desktop_nodes(current_user.user_id)
    return DesktopNodeListResponse(
        items=[_node_response(item.node, item.online) for item in nodes]
    )


@router.delete("/nodes/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_node(
    node_id: str,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
):
    if not revoke_desktop_node(current_user.user_id, node_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="设备不存在")
    await get_desktop_node_hub().disconnect_node(node_id)


class _WebSocketChannel:
    def __init__(self, websocket: WebSocket, node: DesktopNode):
        self.websocket = websocket
        self.node = node
        self.node_id = node.node_id
        self.user_id = node.user_id
        self.capabilities = ()  # Require this connection to negotiate local confirmation.

    async def send(self, payload: dict) -> None:
        if payload.get("type") == "command" and (
            "local_confirmation_v1" not in self.capabilities
            or payload["action"] not in self.capabilities
        ):
            raise PermissionError("desktop client requires local confirmation support")
        await self.websocket.send_json(payload)

    async def close(self) -> None:
        await self.websocket.close(code=4403, reason="desktop node revoked")


@router.websocket("/nodes/ws")
async def desktop_node_ws(websocket: WebSocket):
    authorization = websocket.headers.get("authorization", "")
    token = authorization.removeprefix("Bearer ").strip()
    node = authenticate_desktop_node(token)
    if node is None:
        await websocket.close(code=4401, reason="invalid desktop node token")
        return

    channel = _WebSocketChannel(websocket, node)
    hub = get_desktop_node_hub()
    service = get_desktop_service()
    await websocket.accept()
    hub.register(node, channel)
    service.mark_online(node)
    try:
        await websocket.send_json(
            {
                "type": "hello_ack",
                "node_id": node.node_id,
                "server_time": datetime.now(UTC).isoformat(),
            }
        )
        while True:
            payload = await websocket.receive_json()
            if not isinstance(payload, dict):
                continue
            if payload.get("type") == "hello":
                capabilities = normalize_capabilities(
                    payload.get("capabilities") or ()
                )
                service.update_capabilities(node.node_id, capabilities)
                channel.capabilities = capabilities
                continue
            if payload.get("type") == "ping":
                # 应用层保活：节点空闲时靠它确认连接仍然可用
                await websocket.send_json({"type": "pong"})
                continue
            hub.handle_message(node, payload, channel)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.warning("Desktop node websocket failed node_id=%s", node.node_id, exc_info=True)
    finally:
        hub.unregister(node, channel)
        # 节点重连时旧连接的收尾不能把新连接标记成离线
        if not hub.is_online(node.user_id, node.node_id):
            try:
                service.mark_offline(node)
            except Exception:
                logger.warning("Failed to mark desktop node offline node_id=%s", node.node_id)


@router.post("/shared-screenshot")
async def shared_screenshot(
    body: SharedScreenshotRequest,
    authorization: Annotated[str, Header()] = "",
) -> dict[str, str]:
    """一次性看图，不连接桌面控制、对话记忆或工具执行。"""
    from features.chat.public import InvalidInboundImageError, normalize_inbound_images
    from features.desktop.infrastructure.screenshot import explain_screenshot

    node = authenticate_desktop_node(authorization.removeprefix("Bearer ").strip())
    if not node or node.owner_type != "user":
        raise HTTPException(403, "需要已配对的个人电脑")
    try:
        request_limiter.consume([
            RateLimitRule(key=f"desktop-image:{node.user_id}", requests=8, window_seconds=60)
        ])
    except RateLimitExceeded as exc:
        raise HTTPException(429, "请稍后再试") from exc
    try:
        image, = normalize_inbound_images((body.image_base64,))
    except InvalidInboundImageError as exc:
        raise HTTPException(422, "无效的截图") from exc
    if image.mime_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(422, "不支持的图片格式")
    try:
        reply = await explain_screenshot(image.data_url, body.question)
    except Exception as exc:
        logger.warning("shared screenshot unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "暂时无法分析截图") from exc
    return {"reply": reply}


@router.post("/wechat/events", status_code=status.HTTP_202_ACCEPTED)
async def wechat_event(
    payload: dict,
    background: BackgroundTasks,
    authorization: Annotated[str, Header()] = "",
) -> dict:
    """微信桥推送的新消息事件：交给 Echo 回复后再发回微信。"""
    token = authorization.removeprefix("Bearer ").strip()
    node = authenticate_desktop_node(token)
    if node is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid node token")
    chat = str(payload.get("chat") or "").strip()
    content = str(payload.get("content") or "").strip()
    if not chat or not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="chat and content are required",
        )
    raw_local_id = payload.get("local_id")
    if raw_local_id is None or raw_local_id == "":
        local_id = 0
    elif isinstance(raw_local_id, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="local_id must be an integer",
        )
    else:
        try:
            local_id = int(raw_local_id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="local_id must be an integer",
            ) from exc
        if local_id < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="local_id must be non-negative",
            )
    raw_images = payload.get("images") or []
    if not isinstance(raw_images, (list, tuple)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="images must be a list",
        )
    source_created_at: datetime | None = None
    raw_created_at = payload.get("created_at")
    if raw_created_at not in (None, ""):
        if not isinstance(raw_created_at, str):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="created_at must be an ISO-8601 string",
            )
        try:
            source_created_at = datetime.fromisoformat(raw_created_at)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="created_at must be an ISO-8601 string",
            ) from exc
    if local_id == 0 and source_created_at is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="local_id or created_at is required for wechat events",
        )
    from features.chat.public import (
        InboundEventConflictError,
        InvalidInboundImageError,
        normalize_inbound_images,
    )

    try:
        normalized_images = normalize_inbound_images(
            tuple(str(item) for item in raw_images)
        )
    except InvalidInboundImageError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
                if exc.code == "image_too_large"
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=f"invalid image: {exc.code}",
        ) from exc
    clean_images = tuple(image.data_url for image in normalized_images)
    # 图片尚未接入队列，带图请求继续走同步图文处理链路。
    if settings.wechat_async_queue and not clean_images:
        try:
            await enqueue_wechat_message(
                user_id=node.user_id,
                chat=chat,
                content=content[:2000],
                local_id=local_id,
                images=clean_images,
                source_created_at=source_created_at,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("wechat enqueue failed local_id=%s", local_id, exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="chat queue unavailable, retry later",
            ) from exc
        return {"ok": True}
    # 202 代表已可靠接收：先在真实聊天记录中保存用户消息与图片附件，再异步生成回复。
    try:
        (
            inbound_message_id,
            inbound_conversation_id,
            inbound_created,
        ) = await persist_wechat_inbound_message(
            user_id=node.user_id,
            chat=chat,
            content=content[:2000],
            local_id=local_id,
            images=clean_images,
            source_created_at=source_created_at,
        )
    except InboundEventConflictError as exc:
        logger.warning("wechat inbound event conflict local_id=%s", local_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("wechat inbound persistence failed local_id=%s", local_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="chat persistence unavailable, retry later",
        ) from exc
    if inbound_created:
        background.add_task(
            relay_wechat_message,
            user_id=node.user_id,
            chat=chat,
            content=content[:2000],
            local_id=local_id,
            images=clean_images,
            source_created_at=source_created_at,
            use_async_queue=False,
            existing_user_message_id=inbound_message_id,
            conversation_id=inbound_conversation_id,
        )
    return {"ok": True}


@router.get("/wechat/messages/{stable_message_id}")
def get_wechat_message_detail(
    stable_message_id: str,
    channel: str = "wechat",
    authorization: Annotated[str, Header()] = "",
):
    """已配对桌面节点回查本账号获准的微信消息（含原图）。"""
    from features.chat.public import (
        ChatChannelForbiddenError,
        ChatValidationError,
        get_chat_message_detail_response,
    )

    token = authorization.removeprefix("Bearer ").strip()
    node = authenticate_desktop_node(token)
    if node is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid node token",
        )
    try:
        response = get_chat_message_detail_response(
            node.user_id,
            stable_message_id,
            channel=channel,
            allowed_channels=("wechat",),
        )
    except ChatChannelForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except ChatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    if response is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="message not found",
        )
    return response
