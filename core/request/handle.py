import asyncio
import json
import re
from urllib.parse import parse_qs, urlparse

from aiocqhttp import CQHttp

from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ..config import PluginConfig
from ..forward import ForwardTool
from ..utils import clean_group_name, get_reply_text
from .decision import RequestDecision
from .model import BaseRequest, FriendRequest, GroupRequest

_DESC_NAME_RE = re.compile(r"邀请你加入群聊[“\"]([^”\"]+)[”\"]")
_GROUP_NAME_CACHE_LIMIT = 2000


class RequestHandle:
    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.group_name_cache: dict[str, str] = {}

    def _remember_group_name(self, group_id: str, group_name: str) -> None:
        self.group_name_cache.pop(group_id, None)
        self.group_name_cache[group_id] = group_name
        while len(self.group_name_cache) > _GROUP_NAME_CACHE_LIMIT:
            self.group_name_cache.pop(next(iter(self.group_name_cache)))

    async def remember_invite_card(self, event: AiocqhttpMessageEvent) -> None:
        """从私聊邀请卡片中提取并缓存群名"""
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            return
        messages = raw.get("message")
        if not isinstance(messages, list):
            return
        for seg in messages:
            if not isinstance(seg, dict) or seg.get("type") != "json":
                continue
            seg_data = seg.get("data")
            if not isinstance(seg_data, dict):
                continue
            card_str = seg_data.get("data")
            if not isinstance(card_str, str):
                continue
            try:
                card = json.loads(card_str)
            except (ValueError, TypeError):
                continue
            if not isinstance(card, dict) or card.get("bizsrc") != "qun.invite":
                continue
            meta = card.get("meta")
            news = meta.get("news") if isinstance(meta, dict) else None
            if not isinstance(news, dict):
                continue
            jump_url = news.get("jumpUrl")
            if not isinstance(jump_url, str):
                continue
            try:
                parsed = urlparse(jump_url)
            except ValueError:
                continue
            if (
                parsed.scheme != "mqqapi"
                or parsed.netloc != "group"
                or parsed.path != "/invite_join"
            ):
                continue
            params = parse_qs(parsed.query)
            group_id = (params.get("groupcode") or [""])[0]
            if not group_id.isdigit():
                continue
            group_name = clean_group_name((params.get("groupname") or [""])[0])
            if not group_name:
                desc = news.get("desc")
                if isinstance(desc, str):
                    match = _DESC_NAME_RE.search(desc)
                    if match:
                        group_name = clean_group_name(match.group(1))
            if group_name:
                self._remember_group_name(group_id, group_name)

    async def resolve_group_name(self, group_id: str) -> str | None:
        """等待邀请卡片缓存补齐群名"""
        key = str(group_id)
        for _ in range(10):
            cached = self.group_name_cache.get(key)
            if cached:
                return cached
            await asyncio.sleep(0.05)
        return self.group_name_cache.get(key)

    async def handle_cmd(
        self,
        event: AiocqhttpMessageEvent,
        approve: bool,
        extra: str = "",
        block: bool = False,
    ):
        """处理好友申请或群邀请"""
        sender_id = event.get_sender_id()
        if not self.cfg.is_manage_user(sender_id):
            yield event.plain_result("你没权限")
            return
        text = get_reply_text(event)
        req = BaseRequest.from_display_text(text)
        if not req:
            yield event.plain_result("无法解析申请信息，请确保引用的是正确的申请消息")
            return
        async for msg in self._handle_req(
            event,
            req,
            approve=approve,
            extra=extra,
            block=block,
        ):
            yield msg

    async def handle_raw(self, event: AiocqhttpMessageEvent):
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict) or raw.get("post_type") != "request":
            return
        req = await BaseRequest.from_raw(
            event.bot, raw, group_name_provider=self.resolve_group_name
        )
        if not req:
            return
        async for msg in self._handle_req(event, req):
            yield msg

    async def _handle_req(
        self,
        event: AiocqhttpMessageEvent,
        req: BaseRequest,
        approve: bool | None = None,
        extra: str = "",
        block: bool = False,
    ):
        decision = RequestDecision(event.bot, req, self.cfg)
        result = await decision.decide(approve=approve, extra=extra, block=block)

        if result.approve is not None:
            await self._do_approve(event.bot, req, result.approve)

        if result.event_reply:
            yield event.plain_result(result.event_reply)

        if result.user_reply:
            await self._send_user_reply(event, req, result.user_reply)

        if result.admin_reply and approve is None:
            await ForwardTool.send_admin(event, self.cfg, result.admin_reply)

        if result.block_group is False and isinstance(req, GroupRequest):
            self.cfg.remove_black_group(req.group_id)
        elif result.block_group and isinstance(req, GroupRequest):
            self.cfg.add_black_group(req.group_id)

        if result.block_user is False and isinstance(req, FriendRequest):
            self.cfg.remove_block_user(req.user_id)
        elif result.block_user and isinstance(req, FriendRequest):
            self.cfg.add_block_user(req.user_id)

    async def _do_approve(self, client: CQHttp, req: BaseRequest, approve: bool):
        try:
            if isinstance(req, FriendRequest):
                await client.set_friend_add_request(flag=req.flag, approve=approve)
            if isinstance(req, GroupRequest):
                await client.set_group_add_request(
                    flag=req.flag, sub_type="invite", approve=approve
                )
        except Exception as e:
            logger.error(f"审批失败: {e}")

    async def _send_user_reply(
        self,
        event: AiocqhttpMessageEvent,
        req: BaseRequest,
        text: str,
    ):
        async def _try(coro):
            try:
                await coro
                return True
            except Exception as e:
                logger.warning(f"消息发送失败: {e}")
                return False

        if isinstance(req, FriendRequest):
            if await _try(
                event.bot.send_private_msg(user_id=int(req.user_id), message=text)
            ):
                return
            await _try(event.send(event.plain_result(text)))

        elif isinstance(req, GroupRequest):
            if await _try(
                event.bot.send_private_msg(user_id=int(req.inviter_id), message=text)
            ):
                return
            await _try(event.send(event.plain_result(text)))
