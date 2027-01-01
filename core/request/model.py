import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar, Optional

from astrbot.api import logger

from ..utils import clean_group_name


class BaseRequest(ABC):
    """
    申请基类
    - 统一 display / parse / raw 构造
    - 调用方不需要区分好友 / 群
    """

    _HEADER: ClassVar[str]
    _FIELD_MAP: ClassVar[dict[str, str]]

    def to_display_text(self) -> str:
        lines = [self._HEADER]
        for cn, field in self._FIELD_MAP.items():
            lines.append(f"{cn}：{getattr(self, field)}")
        return "\n".join(lines)

    @classmethod
    def from_display_text(cls, text: str) -> Optional["BaseRequest"]:
        for sub in cls.__subclasses__():
            req = sub._from_display_text(text)
            if req:
                return req
        return None

    @classmethod
    def _from_display_text(cls, text: str) -> Optional["BaseRequest"]:
        if cls._HEADER not in text:
            return None

        kwargs = {}
        for line in text.splitlines():
            if "：" not in line:
                continue
            key, _, val = line.partition("：")
            field = cls._FIELD_MAP.get(key.strip())
            if field:
                kwargs[field] = val.strip()

        required = set(cls._FIELD_MAP.values()) - {"comment"}
        if not required <= kwargs.keys():
            return None

        kwargs.setdefault("comment", "无")
        return cls(**kwargs)  # type: ignore

    @classmethod
    async def from_raw(
        cls, client, raw, group_name_provider=None
    ) -> Optional["BaseRequest"]:
        if not isinstance(raw, dict):
            return None

        for sub in cls.__subclasses__():
            req = await sub._from_raw(
                client, raw, group_name_provider=group_name_provider
            )
            if req:
                return req
        return None

    @classmethod
    @abstractmethod
    async def _from_raw(
        cls, client, raw: dict, group_name_provider=None
    ) -> Optional["BaseRequest"]:
        raise NotImplementedError

    @property
    @abstractmethod
    def requester_id(self) -> str:
        """发起申请的人 ID"""
        raise NotImplementedError



@dataclass
class FriendRequest(BaseRequest):
    nickname: str
    user_id: str
    flag: str
    comment: str

    _HEADER = "【好友申请】同意/拒绝/拉黑："
    _FIELD_MAP = {
        "昵称": "nickname",
        "QQ号": "user_id",
        "flag": "flag",
        "验证信息": "comment",
    }

    @property
    def requester_id(self) -> str:
        return self.user_id

    @classmethod
    async def _from_raw(
        cls, client, raw: dict, group_name_provider=None
    ) -> Optional["FriendRequest"]:
        if not (
            raw.get("post_type") == "request" and raw.get("request_type") == "friend"
        ):
            return None

        user_id = raw.get("user_id", 0)
        info = {}
        try:
            info = (
                await asyncio.wait_for(
                    client.get_stranger_info(user_id=int(user_id)), timeout=3
                )
                or {}
            )
        except Exception as e:
            logger.warning(f"获取好友信息失败: {e}")

        return cls(
            nickname=info.get("nickname") or "未知昵称",
            user_id=str(user_id),
            flag=raw.get("flag", ""),
            comment=raw.get("comment") or "无",
        )


@dataclass
class GroupRequest(BaseRequest):
    inviter_nickname: str
    inviter_id: str
    group_name: str
    group_id: str
    flag: str
    comment: str

    _HEADER = "【群邀请】同意/拒绝/拉黑："
    _FIELD_MAP = {
        "邀请人昵称": "inviter_nickname",
        "邀请人QQ": "inviter_id",
        "群名称": "group_name",
        "群号": "group_id",
        "flag": "flag",
        "验证信息": "comment",
    }

    @property
    def requester_id(self) -> str:
        return self.inviter_id

    @classmethod
    async def _from_raw(
        cls, client, raw: dict, group_name_provider=None
    ) -> Optional["GroupRequest"]:
        if not (
            raw.get("post_type") == "request"
            and raw.get("request_type") == "group"
            and raw.get("sub_type") == "invite"
        ):
            return None

        inviter_id = raw.get("user_id", 0)
        group_id = raw.get("group_id", 0)

        inviter_info = {}
        try:
            inviter_info = (
                await asyncio.wait_for(
                    client.get_stranger_info(user_id=int(inviter_id)), timeout=3
                )
                or {}
            )
        except Exception as e:
            logger.warning(f"获取邀请人信息失败: {e}")

        group_name = ""
        for kwargs in ({"group_id": group_id}, {"group_id": group_id, "no_cache": True}):
            try:
                group_info = (
                    await asyncio.wait_for(
                        client.get_group_info(**kwargs), timeout=3
                    )
                    or {}
                )
                group_name = clean_group_name(group_info.get("group_name"))
            except Exception as e:
                logger.warning(f"获取群信息失败: {e}")
            if group_name:
                break

        if not group_name and group_name_provider:
            group_name = clean_group_name(await group_name_provider(str(group_id)))

        return cls(
            inviter_nickname=inviter_info.get("nickname") or "未知昵称",
            inviter_id=str(inviter_id),
            group_name=group_name or f"未加入群({group_id})",
            group_id=str(group_id),
            flag=raw.get("flag", ""),
            comment=raw.get("comment") or "无",
        )
