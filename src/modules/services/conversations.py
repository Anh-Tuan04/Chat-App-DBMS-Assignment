from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from modules.repositories.conversations import (
    Conversation,
    ConversationRef,
    ConversationRepository,
    GroupRole,
    LastMessage,
)
from modules.repositories.messages import Message, MessageRepository
from modules.repositories.relationships import RelationshipRepository
from modules.repositories.users import UserRepository
from modules.services.notifications import NotificationService

log = logging.getLogger(__name__)

_EPOCH = datetime.fromtimestamp(0, tz=timezone.utc)


def _format_utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class LastMessagePreview:
    message_id: int
    sender_id: int
    sender_name: str | None           
    content: str                    
    sent_at: datetime


@dataclass(frozen=True, slots=True)
class ConversationSummary:
    """Một phần tử của 200 Get Conversation List và body của 201 Create Conversation.

    """
    conversation_id: int
    conversation_type: str              
    receiver_id: int | None             
    display_name: str                   
    conversation_img_url: str | None    
    last_message: LastMessagePreview | None
    unread_count: int
    member_count: int | None = None     # chỉ có với group: số thành viên (COUNT trong get_many); None với direct


class ConversationService:
    MAX_CONVERSATIONS = 100         # không phân trang: lấy tối đa từng này hội thoại mới nhất
    WRITE_ATTEMPTS = 3              # số lần thử ghi vào danh sách (Cassandra) trước khi bỏ cuộc
    PREVIEW_MAX_LEN = 100
    UNREAD_CAP = 99
    MAX_GROUP_NAME_LEN = 100
    MAX_INITIAL_MEMBERS = 99        

    def __init__(
        self,
        conversations: ConversationRepository,
        users: UserRepository,
        messages: MessageRepository,
        relationships: RelationshipRepository,
        notifications: NotificationService
    ):
        self._conversations = conversations
        self._users = users
        self._messages = messages
        self._relationships = relationships
        self._notifications = notifications

    def get_for_member(
        self, conversation_id: int, actor_id: int
    ) -> tuple[Conversation | None, str | None]:
        """Return a conversation after checking the actor may access it."""
        try:
            conv = self._conversations.get(conversation_id)
            if conv is None:
                return None, "Conversation not found"
            is_member = (
                conv.has_direct_member(actor_id)
                if conv.is_direct
                else self._conversations.is_group_member(conversation_id, actor_id)
            )
            if not is_member:
                return None, "Not a member of this conversation"
            return conv, None
        except Exception:
            log.exception("get conversation membership failed: user=%s conv=%s", actor_id, conversation_id)
            return None, "Internal server error"

    def list_for_user(
        self, actor_id: int
    ) -> tuple[list[ConversationSummary] | None, str | None]:
        """List the actor's conversations, newest first, capped at MAX_CONVERSATIONS."""
        try:
            refs = self._conversations.list_refs(actor_id)
            if not refs:
                return [], None
            ref_by_id = {r.conversation_id: r for r in refs}
            ids = list(ref_by_id)

            previews = self._conversations.get_last_messages(ids)

            rows: list[tuple[datetime, int, LastMessage | None]] = []
            for cid in ids:
                p = previews.get(cid)
                if p is not None and p.message_id <= (ref_by_id[cid].cleared_until_message_id or 0):
                    continue                      # đã xoá phía mình và chưa có tin mới hơn mốc
                rows.append((p.sent_at if p else _EPOCH, cid, p))

            rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
            return self._summaries(actor_id, rows[: self.MAX_CONVERSATIONS], ref_by_id), None
        except Exception:
            log.exception("list conversations failed: user=%s", actor_id)
            return None, "Internal server error"

    def cleared_until(
        self, actor_id: int, conversation_id: int
    ) -> tuple[int | None, str | None]:
        """Return the actor's history-clear marker for a conversation, or 0."""
        try:
            ref = self._conversations.get_ref(actor_id, conversation_id)
            return ((ref.cleared_until_message_id or 0) if ref else 0), None
        except Exception:
            log.exception("get history-clear marker failed: user=%s conv=%s", actor_id, conversation_id)
            return None, "Internal server error"

    def get_summary(
        self, actor_id: int, conversation_id: int
    ) -> tuple[ConversationSummary | None, str | None]:
        """Return the summary of one conversation for the actor. For MessageService"""
        _, err = self.get_for_member(conversation_id, actor_id)
        if err:
            return None, err
        try:
            ref = self._conversations.get_ref(actor_id, conversation_id)
            if ref is None:
                return None, "Conversation is not in your list"
            p = self._conversations.get_last_messages([conversation_id]).get(conversation_id)
            items = self._summaries(
                actor_id,
                [(p.sent_at if p else _EPOCH, conversation_id, p)],
                {conversation_id: ref},
            )
            if not items:
                return None, "Conversation not found"
            return items[0], None
        except Exception:
            log.exception("get conversation summary failed: user=%s conv=%s", actor_id, conversation_id)
            return None, "Internal server error"

    def _summaries(
        self,
        actor_id: int,
        page: list[tuple[datetime, int, LastMessage | None]],
        ref_by_id: dict[int, ConversationRef],
    ) -> list[ConversationSummary]:
        """Build conversation summaries with names, avatars, status and unread counts."""
        convs = self._conversations.get_many([cid for _, cid, _ in page])
        user_ids: set[int] = set()
        for _, cid, p in page:
            conv = convs.get(cid)
            if conv is None:
                continue
            if conv.is_direct and conv.has_direct_member(actor_id):
                user_ids.add(conv.other_member(actor_id))
            if p is not None:
                user_ids.add(p.sender_id)
        users = self._users.get_many(user_ids) if user_ids else {}

        items: list[ConversationSummary] = []
        for _, cid, p in page:
            conv = convs.get(cid)
            if conv is None:                         # dòng còn trong danh sách nhưng MySQL đã xoá
                continue
            receiver_id: int | None = None
            if conv.is_direct:
                if not conv.has_direct_member(actor_id):   # dữ liệu lệch, bỏ qua thay vì lộ ra
                    continue
                receiver_id = conv.other_member(actor_id)
                other = users.get(receiver_id)
                name = other.display_name if other else "[deleted user]"
                avatar = other.avatar_url if other else None
            else:
                name, avatar = conv.name or "", None

            preview = None
            if p is not None:
                sender = users.get(p.sender_id)
                preview = LastMessagePreview(
                    message_id=p.message_id,
                    sender_id=p.sender_id,
                    sender_name=sender.display_name if sender else None,
                    content=p.content[: self.PREVIEW_MAX_LEN],
                    sent_at=p.sent_at,
                )
            items.append(
                ConversationSummary(
                    conversation_id=cid,
                    conversation_type=conv.type,
                    receiver_id=receiver_id,
                    display_name=name,
                    conversation_img_url=avatar,
                    last_message=preview,
                    unread_count=self._unread(actor_id, ref_by_id[cid], p),
                    member_count=None if conv.is_direct else conv.member_count,
                )
            )
        return items

    def _unread(self, actor_id: int, ref: ConversationRef, last: LastMessage | None) -> int:
        if last is None:
            return 0
        baseline = max(ref.last_read_message_id or 0, ref.cleared_until_message_id or 0)
        if last.message_id <= baseline:            
            return 0
        return self._messages.count_after(ref.conversation_id, baseline, actor_id, self.UNREAD_CAP)

    def record_new_message(
        self, conv: Conversation, msg: Message
    ) -> tuple[None, str | None]:
        """Update the preview for a new message and mark it read for its sender."""
        try:
            self._conversations.record_new_message(
                conv.conversation_id,
                LastMessage(msg.message_id, msg.sender_id, msg.content, msg.created_at),
            )
            self._conversations.mark_read(msg.sender_id, conv.conversation_id, msg.message_id)
            return None, None
        except Exception:
            log.exception("record new message preview failed: conv=%s msg=%s", conv.conversation_id, msg.message_id)
            return None, "Internal server error"

    def on_message_deleted(
        self, conversation_id: int, message_id: int
    ) -> tuple[None, str | None]:
        """Move the preview back when the last message of a conversation is deleted."""
        try:
            current = self._conversations.get_last_messages([conversation_id]).get(conversation_id)
            if current is None or current.message_id != message_id:
                return None, None                  # không phải tin cuối: preview không đổi
            latest = self._messages.get_latest(conversation_id)
            self._conversations.replace_last_message(
                conversation_id,
                message_id,
                LastMessage(latest.message_id, latest.sender_id, latest.content, latest.created_at) if latest else None,
            )
            return None, None
        except Exception:
            log.exception("update deleted message preview failed: conv=%s msg=%s", conversation_id, message_id)
            return None, "Internal server error"

    def on_message_edited(
        self, conversation_id: int, msg: Message
    ) -> tuple[None, str | None]:
        """Update the preview when the last message of a conversation is edited."""
        try:
            current = self._conversations.get_last_messages([conversation_id]).get(conversation_id)
            if current is None or current.message_id != msg.message_id:
                return None, None
            self._conversations.replace_last_message(
                conversation_id,
                msg.message_id,
                LastMessage(msg.message_id, msg.sender_id, msg.content, msg.created_at),
            )
            return None, None
        except Exception:
            log.exception("update edited message preview failed: conv=%s msg=%s", conversation_id, msg.message_id)
            return None, "Internal server error"

    def mark_read(
        self, actor_id: int, conversation_id: int, last_message_id: int
    ) -> tuple[bool | None, str | None]:
        """Mark a conversation as read up to a given message."""
        _, err = self.get_for_member(conversation_id, actor_id)
        if err:
            return None, err
        try:
            ref = self._conversations.get_ref(actor_id, conversation_id)
            if ref is None:
                return None, "Conversation is not in your list"
            last = self._conversations.get_last_messages([conversation_id]).get(conversation_id)
            if last is None:
                return None, "No message read"
            # Chặn giá trị lớn hơn tin thật: nếu không, mốc đọc vượt xa sẽ che mọi tin mới sau này.
            value = min(last_message_id, last.message_id)
            if value > (ref.last_read_message_id or 0):
                self._conversations.mark_read(actor_id, conversation_id, value)
            return True, None
        except Exception:
            log.exception("mark conversation read failed: user=%s conv=%s", actor_id, conversation_id)
            return None, "Internal server error"

    def delete_for_me(
        self, actor_id: int, conversation_id: int
    ) -> tuple[bool | None, str | None]:
        """Clear the conversation history for the actor only."""
        _, err = self.get_for_member(conversation_id, actor_id)
        if err:
            return None, err
        try:
            if self._conversations.get_ref(actor_id, conversation_id) is None:
                return None, "Conversation is not in your list"
            last = self._conversations.get_last_messages([conversation_id]).get(conversation_id)
            if last is None:
                return None, "No messages to delete"
            self._conversations.clear_history(actor_id, conversation_id, last.message_id)
            return True, None
        except Exception:
            log.exception("clear conversation history failed: user=%s conv=%s", actor_id, conversation_id)
            return None, "Internal server error"

    def leave_group(
        self, actor_id: int, conversation_id: int
    ) -> tuple[bool | None, str | None]:
        conv, err = self.get_for_member(conversation_id, actor_id)
        if err:
            return None, err
        if conv is None:
            return None, "Internal server error"
        if conv.is_direct:
            return None, "Cannot leave a direct conversation"
        try:
            # MySQL là nguồn đúng nên làm trước (owner rời thì repository tự chuyển quyền). Không có transaction giữa hai DB.
            self._conversations.remove_group_member(conversation_id, actor_id)
        except Exception:
            log.exception("remove group member failed: user=%s conv=%s", actor_id, conversation_id)
            return None, "Internal server error"
        try:
            self._retry(lambda: self._conversations.remove_from_list(actor_id, conversation_id))
        except Exception:
            # Chỉ còn một dòng thừa trong danh sách; get_for_member vẫn chặn truy cập.
            log.exception("remove from user list failed: user=%s conv=%s", actor_id, conversation_id)
        return True, None

    def create_direct(
        self, actor_id: int, other_id: int
    ) -> tuple[Conversation | None, str | None]:
        """Create a direct conversation and add it to both users' lists."""
        if other_id == actor_id:
            return None, "Cannot start a conversation with yourself"
        try:
            if (
                other_id not in self._users.get_many([other_id])
                or self._relationships.is_blocked_either_way(actor_id, other_id)
            ):
                return None, "User not found"

            existing = self._conversations.find_direct(actor_id, other_id)
            if existing is not None:
                self._ensure_listed(existing.conversation_id, "direct", (actor_id, other_id))
                return None, "Conversation already exists"
            conv = self._conversations.create_direct(actor_id, other_id)       # MySQL (khoá duy nhất cho cặp)
        except PermissionError:
            return None, "User not found"
        except FileExistsError:
            try:
                raced = self._conversations.find_direct(actor_id, other_id)
                if raced is not None:
                    self._ensure_listed(raced.conversation_id, "direct", (actor_id, other_id))
                return None, "Conversation already exists"
            except Exception:
                log.exception("resolve concurrent direct creation failed: user=%s other=%s", actor_id, other_id)
                return None, "Internal server error"
        except Exception:
            log.exception("create direct conversation failed: user=%s other=%s", actor_id, other_id)
            return None, "Internal server error"
        self._ensure_listed(conv.conversation_id, "direct", (actor_id, other_id))
        return conv, None

    def create_group(
        self, actor_id: int, name: str, member_ids: list[int]
    ) -> tuple[Conversation | None, str | None]:
        if not isinstance(name, str) or not isinstance(member_ids, list):
            return None, "Invalid group input"
        name = (name or "").strip()
        if not name or len(name) > self.MAX_GROUP_NAME_LEN:
            return None, f"Group name must be 1-{self.MAX_GROUP_NAME_LEN} characters"
        if any(not isinstance(member_id, int) for member_id in member_ids):
            return None, "Invalid group members"
        others = sorted({m for m in member_ids if m != actor_id})
        if len(others) > self.MAX_INITIAL_MEMBERS:
            return None, f"At most {self.MAX_INITIAL_MEMBERS} initial members"
        try:
            if others and len(self._users.get_many(others)) != len(others):
                return None, "Some users do not exist"

            conv = self._conversations.create_group(name, actor_id, others)     # MySQL, một transaction
            # Danh sách từng người (Cassandra), người tạo trước. Nhóm không có đường "409 rồi ghi bù" như direct, nên
            # mỗi dòng được thử lại WRITE_ATTEMPTS lần; hỏng hẳn thì chỉ log (người đó vẫn là thành viên, bấm vào được).
            self._ensure_listed(conv.conversation_id, "group", (actor_id, *others))
            for uid in others:
                self._notify_added(uid, conv.conversation_id)
            return conv, None
        except Exception:
            log.exception("create group failed: user=%s", actor_id)
            return None, "Internal server error"

    def add_member(
        self, actor_id: int, conversation_id: int, user_id: int
    ) -> tuple[None, str | None]:
        """Add a user to a group without showing them earlier messages."""
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return None, "Invalid user id"
        conv, err = self.get_for_member(conversation_id, actor_id)
        if err:
            return None, err
        if conv is None:
            return None, "Internal server error"
        if conv.is_direct:
            return None, "Cannot add members to a direct conversation"
        try:
            if not self._users.get_many([user_id]):
                return None, "User not found"
            self._conversations.add_group_member(conversation_id, user_id)
            last = self._conversations.get_last_messages([conversation_id]).get(conversation_id)
            try:
                self._retry(lambda: self._conversations.add_to_list(
                    user_id, conversation_id, "group",
                    cleared_until_message_id=last.message_id if last else None,
                ))
            except Exception:
                log.exception("add_to_list failed: user=%s conv=%s", user_id, conversation_id)
            self._notify_added(user_id, conversation_id)
            return None, None
        except FileExistsError:
            return None, "Already exists"
        except Exception:
            log.exception("add group member failed: user=%s conv=%s member=%s", actor_id, conversation_id, user_id)
            return None, "Internal server error"

    def list_members(
        self,
        actor_id: int,
        conversation_id: int,
        limit: int = 50,
        after_user_id: int | None = None,
    ) -> tuple[list[dict[str, object]] | None, str | None]:
        conv, err = self.get_for_member(conversation_id, actor_id)
        if err:
            return None, err
        if conv is None:
            return None, "Internal server error"
        if conv.is_direct:
            return None, "Not a group conversation"
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            return None, "Invalid limit"
        if after_user_id is not None and (
            isinstance(after_user_id, bool)
            or not isinstance(after_user_id, int)
            or after_user_id <= 0
        ):
            return None, "Invalid cursor"

        try:
            members = self._conversations.list_group_members(
                conversation_id, limit, after_user_id
            )
            users = self._users.get_many([member.user_id for member in members])
            return [
                {
                    "user_id": member.user_id,
                    "username": users[member.user_id].username
                    if member.user_id in users else None,
                    "display_name": (
                        users[member.user_id].display_name
                        or users[member.user_id].username
                    ) if member.user_id in users else None,
                    "avatar_url": users[member.user_id].avatar_url
                    if member.user_id in users else None,
                    "role": "owner" if member.role == "owner" else "member",
                    "joined_at": _format_utc_iso(member.joined_at),
                }
                for member in members
            ], None
        except Exception:
            log.exception(
                "list group members failed: user=%s conv=%s", actor_id, conversation_id
            )
            return None, "Internal server error"

    # def rename_group(
    #     self, actor_id: int, conversation_id: int, name: str
    # ) -> str | None:
    #     if not isinstance(name, str):
    #         return "Invalid group name"
    #     name = name.strip()
    #     if not name or len(name) > self.MAX_GROUP_NAME_LEN:
    #         return f"Group name must be 1-{self.MAX_GROUP_NAME_LEN} characters"
    #     conv, err = self.get_for_member(conversation_id, actor_id)
    #     if err:
    #         return err
    #     if conv is None:
    #         return "Internal server error"
    #     if conv.is_direct:
    #         return "Not a group conversation"

    #     try:
    #         if self._conversations.get_group_role(conversation_id, actor_id) != "owner":
    #             return "Only the group owner can rename the group"
    #         self._conversations.rename_group(conversation_id, name)
    #         return None
    #     except Exception:
    #         log.exception(
    #             "rename group failed: user=%s conv=%s", actor_id, conversation_id
    #         )
    #         return "Internal server error"

    # def set_member_role(
    #     self,
    #     actor_id: int,
    #     conversation_id: int,
    #     user_id: int,
    #     role: GroupRole,
    # ) -> str | None:
    #     if role != "member":
    #         return "Only the member role is supported"
    #     if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
    #         return "Invalid user id"
    #     conv, err = self.get_for_member(conversation_id, actor_id)
    #     if err:
    #         return err
    #     if conv is None:
    #         return "Internal server error"
    #     if conv.is_direct:
    #         return "Not a group conversation"
    #     if user_id == actor_id:
    #         return "Cannot change your own role"

    #     try:
    #         actor_role = self._conversations.get_group_role(conversation_id, actor_id)
    #         if actor_role != "owner":
    #             return "Only the group owner can change member roles"
    #         target_role = self._conversations.get_group_role(conversation_id, user_id)
    #         if target_role is None:
    #             return "Member not found"
    #         if target_role == "owner":
    #             return "Cannot change the group owner's role"
    #         self._conversations.set_group_role(conversation_id, user_id, "member")
    #         return None
    #     except Exception:
    #         log.exception(
    #             "set group member role failed: actor=%s conv=%s member=%s",
    #             actor_id,
    #             conversation_id,
    #             user_id,
    #         )
    #         return "Internal server error"

    def kick_member(
        self, actor_id: int, conversation_id: int, user_id: int
    ) -> str | None:
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return "Invalid user id"
        conv, err = self.get_for_member(conversation_id, actor_id)
        if err:
            return err
        if conv is None:
            return "Internal server error"
        if conv.is_direct:
            return "Not a group conversation"
        if actor_id == user_id:
            return "Use leave_group to leave the group"

        try:
            if self._conversations.get_group_role(conversation_id, actor_id) != "owner":
                return "Only the group owner can remove members"
            if self._conversations.get_group_role(conversation_id, user_id) is None:
                return "Member not found"
            self._conversations.remove_group_member(conversation_id, user_id)
        except Exception:
            log.exception(
                "kick group member failed: actor=%s conv=%s member=%s",
                actor_id,
                conversation_id,
                user_id,
            )
            return "Internal server error"

        try:
            self._retry(
                lambda: self._conversations.remove_from_list(user_id, conversation_id)
            )
        except Exception:
            log.exception(
                "remove kicked member from conversation list failed: user=%s conv=%s",
                user_id,
                conversation_id,
            )
        return None

    # ------------------------------------------------------------------ nội bộ
    def _retry(self, fn) -> None:
        for attempt in range(self.WRITE_ATTEMPTS):
            try:
                fn()
                return
            except Exception:
                if attempt == self.WRITE_ATTEMPTS - 1:
                    raise

    def _ensure_listed(self, conversation_id: int, conversation_type: str, user_ids) -> None:
        """Add a conversation to each user's list, logging any failure."""
        for uid in user_ids:
            try:
                self._retry(lambda: self._conversations.add_to_list(uid, conversation_id, conversation_type))
            except Exception:
                log.exception("add_to_list failed: user=%s conv=%s", uid, conversation_id)

    def _notify_added(self, user_id: int, conversation_id: int) -> None:
        try:
            _, error = self._notifications.notify_added_to_group(user_id, conversation_id)
            if error:
                log.error("notify_added_to_group failed: user=%s conv=%s error=%s", user_id, conversation_id, error)
        except Exception:
            log.exception("notify_added_to_group failed: user=%s conv=%s", user_id, conversation_id)
