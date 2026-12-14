from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from telethon import utils
from telethon.errors import UserAlreadyParticipantError
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

from .config import AutomationConfig, normalize_peer
from .post_metadata import caption_excerpt, post_metrics
from .previews import capture_preview
from .publisher import MissingSourceError
from .selection import (
    MOSCOW,
    latest_posts,
    parse_start_date,
    post_from_messages,
    post_fingerprint,
    post_has_advertising_marker,
    post_media_kind,
    post_smart_score,
    posts_from_date,
    text_has_advertising_marker,
)
from .state import MigrationState, QueueItem, Slot


DEFAULT_SLOTS = (
    Slot("08:00", "any"),
    Slot("10:00", "any"),
    Slot("12:00", "any"),
    Slot("14:00", "video"),
    Slot("18:00", "any"),
    Slot("21:00", "any"),
)

SLOT_GRACE = timedelta(days=1)

HELP = """Управление Desiree:

/add_source ССЫЛКА [content|news] — добавить источник
/source_category ИСТОЧНИК content|news — изменить категорию
/del_source ИСТОЧНИК — удалить источник
/sources — список источников
/parse [КОЛИЧЕСТВО] [ИСТОЧНИК] — наполнить очередь
/parse_from ДАТА [КОЛИЧЕСТВО] — собрать с даты
/parse_period ДАТА ДАТА [КОЛИЧЕСТВО] — собрать за период
/parse_top ДНЕЙ КОЛИЧЕСТВО [ИСТОЧНИК] — самые активные
/fresh_days [ДНЕЙ] — показать/изменить окно свежести
/news_fresh_days [ДНЕЙ] — свежесть новостей (1–7)
/transfer КОЛИЧЕСТВО — собрать и опубликовать сейчас
/transfer_from ДАТА — собрать с даты и опубликовать
/queue — состояние очереди
/now [any|video|image|news] [ИСТОЧНИК] — публикация сейчас
/times [08:00,10:00,...] — показать/заменить расписание
/slot ЧЧ:ММ any|video|image|news [ИСТОЧНИК] — настроить слот
/unslot ЧЧ:ММ — удалить слот
/signature ТЕКСТ | URL — изменить единственную подпись MAX
/max_status — показать официальный chat_id MAX-канала
/max_probe — отправить тест напрямую в MAX, не затрагивая очередь
/retry ID — повторить ошибку после проверки канала
/status или /config — состояние
/cancel — остановить массовую команду
/help — эта справка

Можно просто прислать публичную ссылку t.me для добавления источника."""

_SOURCE_LINK_RE = re.compile(r"^(?:https?://)?t\.me/(?:joinchat/|\+)?[^\s/]+/?$", re.I)


def _entity_peer_id(entity) -> int:
    try:
        return int(utils.get_peer_id(entity))
    except (TypeError, ValueError):
        return int(entity.id)


def _valid_time(value: str) -> str:
    try:
        return datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError as exc:
        raise ValueError("Время указывается как ЧЧ:ММ, например 14:00.") from exc


class AutomationController:
    def __init__(
        self,
        client,
        state: MigrationState,
        publisher,
        config: AutomationConfig,
        ai_captions=None,
        *,
        join_delay: float = 1.5,
    ):
        self.client = client
        self.state = state
        self.publisher = publisher
        self.config = config
        self.ai_captions = ai_captions
        self.join_delay = join_delay
        self.timezone = MOSCOW
        self.account_id: int | None = None
        self._chat_sources: dict[int, str] = {}
        self._cancel = asyncio.Event()
        self._metadata_refresh_lock = asyncio.Lock()
        self._last_recorded_errors: dict[str, str] = {}

    def _fresh_days(self) -> int:
        return int(self.state.get_setting("fresh_days", str(self.config.fresh_days)))

    def _fresh_cutoff(self) -> datetime:
        return datetime.now(timezone.utc) - timedelta(days=self._fresh_days())

    def _news_fresh_days(self) -> int:
        try:
            return min(
                7,
                max(1, int(self.state.get_setting("news_fresh_days", "2") or 2)),
            )
        except (TypeError, ValueError):
            return 2

    def _news_fresh_cutoff(self) -> datetime:
        return datetime.now(timezone.utc) - timedelta(days=self._news_fresh_days())

    @staticmethod
    def _kind_filters(kind: str) -> tuple[str, str]:
        if kind == "news":
            return "any", "news"
        if kind not in {"any", "video", "image"}:
            raise ValueError("Тип публикации: any, video, image или news.")
        return kind, "content"

    def _record_error_once(
        self,
        setting_key: str,
        event_kind: str,
        exc: Exception,
        *,
        queue_item_id: str | None = None,
    ) -> None:
        message = f"{exc.__class__.__name__}: {exc}"[:1000]
        try:
            self.state.set_setting(setting_key, message)
            if self._last_recorded_errors.get(event_kind) != message:
                self.state.record_event(
                    event_kind,
                    queue_item_id=queue_item_id,
                    error=message,
                )
                self._last_recorded_errors[event_kind] = message
        except Exception:
            pass

    def _clear_error(self, setting_key: str, event_kind: str) -> None:
        self._last_recorded_errors.pop(event_kind, None)
        try:
            if self.state.get_setting(setting_key):
                self.state.set_setting(setting_key, "")
        except Exception:
            pass

    async def _safe_dialogs(self) -> list:
        try:
            return list(await self.client.get_dialogs() or ())
        except Exception:
            return []

    async def _sync_sources_and_destination(self) -> None:
        dialogs = await self._safe_dialogs()
        dialog_by_id: dict[int, object] = {}
        dialog_by_username: dict[str, object] = {}
        for dialog in dialogs:
            entity = getattr(dialog, "entity", dialog)
            if entity is None:
                continue
            dialog_by_id[_entity_peer_id(entity)] = entity
            username = getattr(entity, "username", None)
            if username:
                dialog_by_username[str(username).lower()] = entity

        try:
            dest = await self.client.get_entity(self.config.destination)
        except Exception:
            if isinstance(self.config.destination, int):
                dest = dialog_by_id.get(self.config.destination)
            else:
                dest = dialog_by_username.get(str(self.config.destination).lower())
        if dest is not None:
            dest_dialog = dialog_by_id.get(_entity_peer_id(dest), dest)
            is_public_dest = not str(self.config.destination).lstrip("-").isdigit() or bool(
                getattr(dest, "username", None)
            )
            if is_public_dest and bool(getattr(dest_dialog, "left", False)):
                try:
                    await self.client(JoinChannelRequest(dest))
                except UserAlreadyParticipantError:
                    pass
                except Exception:
                    pass

        if not self.state.sources():
            peer, _ = await self.add_source(str(self.config.initial_source))
            self.state.update_source_availability(peer, "available")
            return

        joined_now = 0
        for source in self.state.sources():
            try:
                entity = await self.client.get_entity(source.peer)
            except Exception:
                entity = None
                try:
                    entity = dialog_by_id.get(int(source.peer))
                except (TypeError, ValueError):
                    entity = dialog_by_username.get(source.peer.lower())
            if entity is None:
                self.state.update_source_availability(
                    source.peer,
                    "unavailable",
                    "Канал недоступен для текущего аккаунта",
                )
                continue

            peer_id = _entity_peer_id(entity)
            dialog_entity = dialog_by_id.get(peer_id)
            already_in = dialog_entity is not None and not bool(
                getattr(dialog_entity, "left", False)
            )
            is_public = not str(source.peer).lstrip("-").isdigit() or bool(
                getattr(entity, "username", None)
            )
            if is_public and (not already_in or bool(getattr(entity, "left", False))):
                if joined_now > 0 and self.join_delay > 0:
                    await asyncio.sleep(self.join_delay)
                try:
                    await self.client(JoinChannelRequest(entity))
                except UserAlreadyParticipantError:
                    pass
                except Exception as exc:
                    self.state.update_source_availability(
                        source.peer,
                        "unavailable",
                        f"{exc.__class__.__name__}: {exc}",
                    )
                    continue
                joined_now += 1

            self._chat_sources[peer_id] = source.peer
            self.state.update_source_availability(source.peer, "available")

    async def initialize(self) -> None:
        self.account_id = int((await self.client.get_me()).id)
        previous_account = self.state.get_setting("telegram_account_id")
        self.state.set_setting("telegram_account_id", str(self.account_id))
        if previous_account != str(self.account_id):
            self._clear_error("scheduler_last_error", "schedule_error")
            self._clear_error("worker_last_error", "refill_error")
        self.state.recover_interrupted()
        self._skip_existing_advertising_items()
        await self._sync_sources_and_destination()
        await self.import_target_history()
        if not self.state.slots():
            for slot in DEFAULT_SLOTS:
                self.state.set_slot(slot)
        if self.state.get_setting("signature_text") is None:
            self.state.set_setting("signature_text", self.config.signature_text)
        if self.state.get_setting("signature_url") is None:
            self.state.set_setting("signature_url", self.config.signature_url)

    def _skip_existing_advertising_items(self) -> int:
        skipped = 0
        for item in self.state.pool_items(limit=10_000):
            if (
                text_has_advertising_marker(item.caption_excerpt)
                and self.state.skip_item(item.id)
            ):
                skipped += 1
        return skipped

    async def _entity_from_dialogs(self, peer: str):
        """Restore private-channel entities that a StringSession does not cache."""
        try:
            peer_id = int(peer)
            dialogs = await self.client.get_dialogs()
        except (AttributeError, TypeError, ValueError):
            return None
        for dialog in dialogs:
            entity = getattr(dialog, "entity", dialog)
            if _entity_peer_id(entity) == peer_id:
                return entity
        return None

    async def import_target_history(self) -> int:
        posts = await latest_posts(
            self.client.iter_messages(
                self.config.destination,
                limit=self.config.target_scan_limit,
            ),
            self.config.target_scan_limit,
        )
        return self.state.mark_fingerprints(post_fingerprint(post) for post in posts)

    def is_authorized(self, event) -> bool:
        if not getattr(event, "is_private", False):
            return False
        outgoing = getattr(event, "out", None)
        if outgoing is None:
            outgoing = getattr(
                getattr(event, "message", None),
                "out",
                getattr(event, "outgoing", False),
            )
        if (
            outgoing
            and self.account_id is not None
            and int(getattr(event, "chat_id", 0) or 0) == self.account_id
        ):
            return True
        return int(getattr(event, "sender_id", 0) or 0) in self.config.owner_ids

    async def notify(self, text: str) -> None:
        recipients = {"me", *self.config.owner_ids}
        for recipient in recipients:
            try:
                await self.client.send_message(recipient, text)
            except Exception:
                pass

    async def add_source(
        self,
        raw: str,
        category: str = "content",
    ) -> tuple[str, bool]:
        if category not in {"content", "news"}:
            raise ValueError("Категория источника: content или news.")
        value = raw.strip()
        entity = None
        invite = re.search(r"(?:joinchat/|t\.me/\+)([^/?]+)", value, re.I)
        if invite:
            result = await self.client(ImportChatInviteRequest(invite.group(1)))
            entity = result.chats[0] if result.chats else None
        else:
            peer = normalize_peer(value)
            try:
                await self.client(JoinChannelRequest(peer))
            except UserAlreadyParticipantError:
                pass
            entity = await self.client.get_entity(peer)
        if entity is None:
            raise ValueError("Telegram не вернул добавленный канал.")
        peer = getattr(entity, "username", None) or str(_entity_peer_id(entity))
        title = getattr(entity, "title", None) or str(peer)
        added = self.state.add_source(str(peer), str(title), category)
        if not added:
            self.state.set_source_category(str(peer), category)
        self._chat_sources[_entity_peer_id(entity)] = str(peer)
        return str(peer), added

    async def set_source_category(self, raw: str, category: str) -> bool:
        peer = str(normalize_peer(raw))
        if category not in {"content", "news"}:
            raise ValueError("Категория источника: content или news.")
        return self.state.set_source_category(peer, category)

    async def remove_source(self, raw: str) -> bool:
        peer = str(normalize_peer(raw))
        removed = self.state.remove_source(peer)
        if removed:
            self._chat_sources = {
                chat_id: source
                for chat_id, source in self._chat_sources.items()
                if source != peer
            }
        return removed

    def _selected_sources(
        self,
        raw: str | None = None,
        category: str = "content",
    ) -> list[str]:
        available = [
            source.peer for source in self.state.sources()
            if source.category == category
        ]
        if raw is None:
            return available
        peer = str(normalize_peer(raw))
        if peer not in available:
            raise ValueError(
                "Такого источника в выбранной категории нет. "
                "Проверьте /sources или /source_category."
            )
        return [peer]

    def _source_category(self, peer: str) -> str:
        for source in self.state.sources():
            if source.peer == peer:
                return source.category
        return "content"

    async def _enqueue_posts(
        self,
        source: str,
        posts,
        limit: int | None = None,
        status: str = "candidate",
        content_category: str | None = None,
    ) -> int:
        added = 0
        for post in posts:
            if self._cancel.is_set():
                break
            if post_has_advertising_marker(post):
                continue
            item = self.state.enqueue(
                source,
                post.key,
                post.ids,
                post_media_kind(post),
                post_smart_score(post),
                post.published_at,
                fingerprint=post_fingerprint(post),
                status=status,
                content_category=(
                    content_category or self._source_category(source)
                ),
            )
            if item is not None:
                metrics = post_metrics(post)
                preview = await capture_preview(self.client, post.messages)
                self.state.update_post_metadata(
                    item.id,
                    caption_excerpt=caption_excerpt(post),
                    views_count=metrics.views,
                    reactions_count=metrics.reactions,
                    forwards_count=metrics.forwards,
                    metrics_known=metrics.known,
                    preview_mime=preview.mime_type if preview is not None else None,
                    preview_data=preview.data if preview is not None else None,
                    preview_checked_at=datetime.now(timezone.utc),
                )
                added += 1
                if limit is not None and added >= limit:
                    break
        return added

    async def parse_latest(
        self,
        count: int,
        source: str | None = None,
        *,
        required_kind: str = "any",
        scan_count: int | None = None,
    ) -> int:
        if count <= 0:
            raise ValueError("Количество должно быть больше нуля.")
        media_kind, content_category = self._kind_filters(required_kind)
        peers = self._selected_sources(source, content_category)
        read_count = scan_count or self.config.scan_limit
        ranked: dict[str, list] = {}
        cutoff = (
            self._news_fresh_cutoff()
            if content_category == "news"
            else self._fresh_cutoff()
        )
        for peer in peers:
            posts = await latest_posts(
                self.client.iter_messages(peer, limit=read_count),
                read_count,
            )
            posts = [
                post
                for post in posts
                if (
                    post.published_at
                    if post.published_at.tzinfo is not None
                    else post.published_at.replace(tzinfo=timezone.utc)
                )
                >= cutoff
            ]
            posts.sort(
                key=(
                    (lambda post: (post.published_at, post_smart_score(post)))
                    if content_category == "news"
                    else (lambda post: (post_smart_score(post), post.published_at))
                ),
                reverse=True,
            )
            if media_kind != "any":
                posts = [post for post in posts if post_media_kind(post) == media_kind]
            ranked[peer] = posts

        total = 0
        positions = {peer: 0 for peer in peers}
        while total < count and not self._cancel.is_set():
            progressed = False
            for peer in peers:
                posts = ranked.get(peer, [])
                while positions[peer] < len(posts) and total < count:
                    progressed = True
                    post = posts[positions[peer]]
                    positions[peer] += 1
                    added = await self._enqueue_posts(
                        peer,
                        [post],
                        1,
                        content_category=content_category,
                    )
                    if added:
                        total += added
                        break
            if not progressed:
                break
        self._rebalance_queue()
        return total

    async def parse_from(
        self,
        start: datetime,
        count: int,
        source: str | None = None,
        end: datetime | None = None,
        top: bool = False,
        required_kind: str = "any",
    ) -> int:
        total = 0
        media_kind, content_category = self._kind_filters(required_kind)
        for peer in self._selected_sources(source, content_category):
            posts = await posts_from_date(self.client.iter_messages(peer), start)
            if end is not None:
                posts = [post for post in posts if post.published_at < end]
            if media_kind != "any":
                posts = [
                    post for post in posts
                    if post_media_kind(post) == media_kind
                ]
            if top or content_category == "news":
                posts.sort(
                    key=(
                        (lambda post: (post.published_at, post_smart_score(post)))
                        if content_category == "news"
                        else (lambda post: (post_smart_score(post), post.published_at))
                    ),
                    reverse=True,
                )
            total += await self._enqueue_posts(
                peer,
                posts,
                count - total,
                content_category=content_category,
            )
            if total >= count or self._cancel.is_set():
                break
        self._rebalance_queue()
        return total

    async def refill(
        self,
        *,
        force: bool = False,
        required_kind: str = "any",
        source: str | None = None,
    ) -> int:
        _, content_category = self._kind_filters(required_kind)
        cutoff = (
            self._news_fresh_cutoff()
            if content_category == "news"
            else self._fresh_cutoff()
        )
        self.state.expire_pending_before(cutoff, content_category)
        await self._refresh_pending_scores(required_kind, source)
        self._rebalance_queue()
        pending = self.state.pending_count(content_category)
        if not force and pending >= self.config.queue_minimum:
            return 0
        wanted = self.config.scan_limit if force else self.config.queue_minimum - pending
        return await self.parse_latest(
            wanted,
            source,
            required_kind=required_kind,
            scan_count=self.config.scan_limit,
        )

    async def publish_next(
        self,
        kind: str = "any",
        source: str | None = None,
        *,
        refill: bool = True,
    ) -> QueueItem | None:
        _, content_category = self._kind_filters(kind)
        cutoff = (
            self._news_fresh_cutoff()
            if content_category == "news"
            else self._fresh_cutoff()
        )
        self.state.expire_pending_before(cutoff, content_category)
        source = str(normalize_peer(source)) if source is not None else None
        await self._refresh_pending_scores(kind, source)
        self._rebalance_queue()
        item = self._claim_smart(kind, source)
        if item is None and refill:
            await self.refill(force=True, required_kind=kind, source=source)
            await self._refresh_pending_scores(kind, source)
            self._rebalance_queue()
            item = self._claim_smart(kind, source)
        if item is None:
            return None
        await self.publisher.publish(item)
        self.state.set_setting("last_published_source", item.source)
        self._clear_error("scheduler_last_error", "schedule_error")
        self._clear_error("worker_last_error", "refill_error")
        self._rebalance_queue()
        return self.state.queue_item(item.id) or item

    async def publish_item(self, item_id: str) -> QueueItem:
        item = self.state.claim_item(item_id)
        if item is None:
            raise ValueError("Пост уже обработан или недоступен.")
        try:
            await self.publisher.publish(item)
        except Exception:
            self.state.release(item.id)
            raise
        self.state.set_setting("last_published_source", item.source)
        self._clear_error("scheduler_last_error", "schedule_error")
        self._clear_error("worker_last_error", "refill_error")
        return self.state.queue_item(item.id) or item

    def _claim_smart(
        self,
        kind: str = "any",
        source: str | None = None,
    ) -> QueueItem | None:
        media_kind, content_category = self._kind_filters(kind)
        candidates = self.state.pending_items(
            media_kind,
            source,
            content_category=content_category,
            limit=max(
                self.config.scan_limit,
                self.state.pending_count(content_category),
            ),
        )
        if content_category == "news":
            candidates.sort(
                key=lambda item: (item.published_at, item.score),
                reverse=True,
            )
            return self.state.claim_item(candidates[0].id) if candidates else None
        minimum_reactions = self._non_negative_setting("min_reactions")
        minimum_views = self._non_negative_setting("min_views")
        candidates = [
            item
            for item in candidates
            if item.reactions_count >= minimum_reactions
            and item.views_count >= minimum_views
        ]
        if not candidates:
            return None
        if source is None:
            previous_source = self.state.get_setting("last_published_source")
            rotated = [
                candidate
                for candidate in candidates
                if candidate.source != previous_source
            ]
            if rotated:
                candidates = rotated
        return self.state.claim_item(candidates[0].id)

    def _non_negative_setting(self, key: str) -> int:
        try:
            return max(0, int(self.state.get_setting(key, "0") or 0))
        except (TypeError, ValueError):
            return 0

    def _rebalance_queue(self) -> None:
        candidates = self.state.pool_items(
            limit=max(
                self.config.scan_limit * max(1, len(self.state.sources())),
                self.config.queue_minimum * 4,
            )
        )
        news_candidates = sorted(
            (
                item for item in candidates
                if item.content_category == "news"
            ),
            key=lambda item: (item.published_at, item.score),
            reverse=True,
        )
        content_candidates = [
            item for item in candidates
            if item.content_category == "content"
        ]
        minimum_reactions = self._non_negative_setting("min_reactions")
        minimum_views = self._non_negative_setting("min_views")
        content_candidates = [
            item
            for item in content_candidates
            if item.reactions_count >= minimum_reactions
            and item.views_count >= minimum_views
        ]
        by_source: dict[str, list[QueueItem]] = {}
        for item in content_candidates:
            by_source.setdefault(item.source, []).append(item)
        for items in by_source.values():
            items.sort(
                key=lambda item: (
                    item.score,
                    item.reactions_count,
                    item.views_count,
                    item.published_at,
                ),
                reverse=True,
            )
        source_order = [
            source.peer for source in self.state.sources()
            if source.peer in by_source
        ]
        source_order.extend(
            source for source in by_source
            if source not in source_order
        )
        selected: list[str] = [
            item.id for item in news_candidates[: self.config.queue_minimum]
        ]
        selected_content: list[str] = []
        while len(selected_content) < self.config.queue_minimum:
            progressed = False
            for source_name in source_order:
                items = by_source[source_name]
                if items and len(selected_content) < self.config.queue_minimum:
                    selected_content.append(items.pop(0).id)
                    progressed = True
            if not progressed:
                break
        self.state.rebalance_pending([*selected, *selected_content])

    async def _refresh_pending_scores(
        self,
        kind: str = "any",
        source: str | None = None,
    ) -> None:
        async with self._metadata_refresh_lock:
            await self._refresh_pending_scores_unlocked(kind, source)

    async def _refresh_pending_scores_unlocked(
        self,
        kind: str,
        source: str | None,
    ) -> None:
        media_kind, content_category = self._kind_filters(kind)
        score_items = self.state.pool_items(
            media_kind,
            source,
            content_category=content_category,
            limit=self.config.scan_limit * max(1, len(self.state.sources())),
        )
        preview_items = self.state.items_missing_previews(
            media_kind,
            source,
            content_category=content_category,
            limit=max(self.config.queue_minimum, self.config.scan_limit),
        )
        items = list(
            {item.id: item for item in [*score_items, *preview_items]}.values()
        )
        missing_preview_ids = {
            item.id for item in items if item.preview_data is None
        }
        by_source: dict[str, list[QueueItem]] = {}
        for item in items:
            by_source.setdefault(item.source, []).append(item)
        for peer, source_items in by_source.items():
            message_ids = list(
                dict.fromkeys(
                    message_id
                    for item in source_items
                    for message_id in item.message_ids
                )
            )
            try:
                messages = await self.client.get_messages(peer, ids=message_ids)
            except Exception:
                checked_at = datetime.now(timezone.utc)
                for item in source_items:
                    if item.id in missing_preview_ids:
                        self.state.update_post_metadata(
                            item.id,
                            preview_checked_at=checked_at,
                        )
                continue
            messages_by_id = {
                int(message.id): message
                for message in messages or ()
                if message is not None
            }
            for item in source_items:
                post = post_from_messages(
                    tuple(
                        messages_by_id[message_id]
                        for message_id in item.message_ids
                        if message_id in messages_by_id
                    )
                )
                if post is not None:
                    metrics = post_metrics(post)
                    preview = (
                        await capture_preview(self.client, post.messages)
                        if item.preview_data is None
                        else None
                    )
                    preview_checked_at = (
                        datetime.now(timezone.utc)
                        if item.preview_data is None
                        else None
                    )
                    self.state.update_post_metadata(
                        item.id,
                        score=post_smart_score(post),
                        caption_excerpt=caption_excerpt(post),
                        views_count=metrics.views,
                        reactions_count=metrics.reactions,
                        forwards_count=metrics.forwards,
                        metrics_known=metrics.known,
                        preview_mime=(
                            preview.mime_type if preview is not None else None
                        ),
                        preview_data=(
                            preview.data if preview is not None else None
                        ),
                        preview_checked_at=preview_checked_at,
                    )
                elif item.id in missing_preview_ids:
                    self.state.update_post_metadata(
                        item.id,
                        preview_checked_at=datetime.now(timezone.utc),
                    )

    async def handle_new_post(self, messages, *, chat_id: int | None = None) -> bool:
        if not messages:
            return False
        resolved_chat = chat_id
        if resolved_chat is None:
            resolved_chat = getattr(messages[0], "chat_id", None)
        source = self._chat_sources.get(int(resolved_chat or 0))
        if source is None:
            return False
        post = post_from_messages(tuple(messages))
        if post is None:
            return False
        return await self._enqueue_posts(source, [post], status="candidate") == 1

    async def run_due(self, now: datetime | None = None) -> bool:
        current = now or datetime.now(self.timezone)
        current_time = current.strftime("%H:%M")
        due = []
        for slot in self.state.slots():
            if slot.time > current_time:
                continue
            scheduled = datetime.combine(
                current.date(),
                datetime.strptime(slot.time, "%H:%M").time(),
                tzinfo=current.tzinfo,
            )
            if current - scheduled <= SLOT_GRACE:
                due.append(slot)
        if not due:
            return False
        slot = max(due, key=lambda value: value.time)
        run_time = slot.time
        # Do not consume the slot during a known disconnect. The next tick
        # will try again, without ever replaying a claimed delivery.
        if hasattr(self.client, "is_connected") and not self.client.is_connected():
            return False
        if not self.state.claim_slot(current.date(), run_time):
            return False
        for attempt in range(3):
            try:
                item = await self.publish_next(slot.kind, slot.source)
                break
            except MissingSourceError as exc:
                self.state.record_event(
                    "schedule_source_missing",
                    queue_item_id=exc.item_id,
                    result={"slot": run_time, "kind": slot.kind, "source": slot.source},
                )
                if attempt == 2:
                    raise
        if item is None:
            self.state.record_event(
                "schedule_empty",
                result={"slot": run_time, "kind": slot.kind, "source": slot.source},
            )
            await self.notify(f"Слот {run_time}: подходящего поста нет.")
            return False
        self.state.record_event(
            "schedule_published",
            queue_item_id=item.id,
            result={
                "slot": run_time,
                "kind": slot.kind,
                "source": item.source,
                "max_mid": item.max_mid,
            },
        )
        return True

    async def scheduler(self, sleep=asyncio.sleep) -> None:
        while True:
            try:
                self.state.set_setting(
                    "scheduler_heartbeat_at",
                    datetime.now(timezone.utc).isoformat(),
                )
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_error_once("scheduler_last_error", "schedule_error", exc)
                await self.notify(f"Ошибка публикации по расписанию: {exc}")
            await sleep(20)

    async def refill_loop(self) -> None:
        while True:
            try:
                await self.refill()
                if any(source.category == "news" for source in self.state.sources()):
                    await self.refill(required_kind="news")
            except Exception as exc:
                self._record_error_once("worker_last_error", "refill_error", exc)
                await self.notify(f"Ошибка пополнения очереди: {exc}")
            else:
                self._clear_error("worker_last_error", "refill_error")
            await asyncio.sleep(self.config.refill_interval)

    async def _respond_queue(self, event) -> None:
        counts = self.state.queue_counts()
        text = ", ".join(f"{key}: {value}" for key, value in sorted(counts.items()))
        await event.respond("Очередь: " + (text or "пуста"))

    async def _parse_command(self, event, command: str, arguments: list[str]) -> None:
        self._cancel.clear()
        if command in {"parse", "transfer", "forward"}:
            count = int(arguments[0]) if arguments else 50
            source = arguments[1] if len(arguments) > 1 else None
            added = await self.parse_latest(count, source)
            published = 0
            if command in {"transfer", "forward"}:
                for _ in range(count):
                    if self._cancel.is_set() or await self.publish_next(refill=False) is None:
                        break
                    published += 1
            await event.respond(f"Добавлено: {added}. Опубликовано: {published}.")
            return
        if command in {"parse_from", "transfer_from", "forward_from"}:
            if not arguments:
                raise ValueError("Укажите дату после команды.")
            start = parse_start_date(arguments[0])
            count = int(arguments[1]) if len(arguments) > 1 else self.config.scan_limit
            added = await self.parse_from(start, count)
            published = 0
            if command != "parse_from":
                for _ in range(count):
                    if self._cancel.is_set() or await self.publish_next(refill=False) is None:
                        break
                    published += 1
            await event.respond(f"Добавлено: {added}. Опубликовано: {published}.")
            return
        if command == "parse_period":
            if len(arguments) < 2:
                raise ValueError("Нужны начальная и конечная даты.")
            start = parse_start_date(arguments[0])
            end = parse_start_date(arguments[1]) + timedelta(days=1)
            count = int(arguments[2]) if len(arguments) > 2 else self.config.scan_limit
            added = await self.parse_from(start, count, end=end)
            await event.respond(f"Добавлено: {added}.")
            return
        if command == "parse_top":
            if len(arguments) < 2:
                raise ValueError("Формат: /parse_top ДНЕЙ КОЛИЧЕСТВО [ИСТОЧНИК].")
            days, count = int(arguments[0]), int(arguments[1])
            source = arguments[2] if len(arguments) > 2 else None
            start = datetime.now(timezone.utc) - timedelta(days=days)
            added = await self.parse_from(start, count, source=source, top=True)
            await event.respond(f"Добавлено активных постов: {added}.")

    async def _fresh_days_command(self, event, arguments: list[str]) -> None:
        if not arguments:
            await event.respond(f"Окно свежести: {self._fresh_days()} дней.")
            return
        if len(arguments) != 1:
            raise ValueError("Свежесть указывается одним числом от 1 до 90 дней.")
        days = int(arguments[0])
        if not 1 <= days <= 90:
            raise ValueError("Свежесть указывается одним числом от 1 до 90 дней.")
        self.state.set_setting("fresh_days", str(days))
        expired = self.state.expire_pending_before(self._fresh_cutoff())
        await event.respond(
            f"Окно свежести: {days} дней. Устаревших в очереди: {expired}."
        )

    async def _news_fresh_days_command(self, event, arguments: list[str]) -> None:
        if not arguments:
            await event.respond(
                f"Свежесть новостей: {self._news_fresh_days()} дней."
            )
            return
        if len(arguments) != 1:
            raise ValueError("Свежесть новостей: одно число от 1 до 7 дней.")
        days = int(arguments[0])
        if not 1 <= days <= 7:
            raise ValueError("Свежесть новостей: одно число от 1 до 7 дней.")
        self.state.set_setting("news_fresh_days", str(days))
        expired = self.state.expire_pending_before(
            self._news_fresh_cutoff(),
            "news",
        )
        await event.respond(
            f"Свежесть новостей: {days} дней. "
            f"Устаревших новостей в очереди: {expired}."
        )

    async def handle_command(self, event, raw_text: str) -> bool:
        if not self.is_authorized(event):
            return False
        text = raw_text.strip()
        if _SOURCE_LINK_RE.fullmatch(text):
            peer, added = await self.add_source(text)
            await event.respond(
                f"Источник {peer} добавлен." if added else f"Источник {peer} уже есть."
            )
            return True
        if not text.startswith("/"):
            return False
        command, _, tail = text[1:].partition(" ")
        command = command.lower()
        arguments = tail.split() if tail else []
        try:
            if command in {"help", "start"}:
                await event.respond(HELP)
            elif command in {"status", "config"}:
                counts = self.state.queue_counts()
                storage = "Neon" if self.config.database_url else "локальный SQLite"
                await event.respond(
                    f"Desiree: автоматизация включена. Хранилище: {storage}. "
                    f"Источников: {len(self.state.sources())}. Очередь: {counts}."
                )
            elif command == "cancel":
                self._cancel.set()
                await event.respond("Останавливаю после текущей операции.")
            elif command == "sources":
                rows = [
                    f"• {source.title} — {source.peer} — "
                    f"{'новости' if source.category == 'news' else 'обычный'}"
                    for source in self.state.sources()
                ]
                await event.respond("Источники:\n" + ("\n".join(rows) or "нет"))
            elif command == "add_source":
                if not arguments or len(arguments) > 2:
                    raise ValueError(
                        "Формат: /add_source ССЫЛКА [content|news]."
                    )
                category = arguments[1].lower() if len(arguments) == 2 else "content"
                peer, added = await self.add_source(arguments[0], category)
                await event.respond(
                    f"Источник {peer} добавлен." if added else f"Источник {peer} уже есть."
                )
            elif command == "source_category":
                if len(arguments) != 2:
                    raise ValueError(
                        "Формат: /source_category ИСТОЧНИК content|news."
                    )
                changed = await self.set_source_category(
                    arguments[0],
                    arguments[1].lower(),
                )
                await event.respond(
                    "Категория источника обновлена."
                    if changed
                    else "Источник не найден."
                )
            elif command == "del_source":
                if not tail:
                    raise ValueError("Укажите источник для удаления.")
                removed = await self.remove_source(tail)
                await event.respond("Источник удалён." if removed else "Источник не найден.")
            elif command in {
                "parse", "parse_from", "parse_period", "parse_top",
                "transfer", "transfer_from", "forward", "forward_from",
            }:
                await self._parse_command(event, command, arguments)
            elif command == "fresh_days":
                await self._fresh_days_command(event, arguments)
            elif command == "news_fresh_days":
                await self._news_fresh_days_command(event, arguments)
            elif command == "queue":
                await self._respond_queue(event)
            elif command == "now":
                kind = arguments[0].lower() if arguments else "any"
                if kind not in {"any", "video", "image", "news"}:
                    raise ValueError(
                        "Тип публикации: any, video, image или news."
                    )
                source = arguments[1] if len(arguments) > 1 else None
                item = await self.publish_next(kind, source)
                await event.respond(
                    f"Опубликовано: {item.id}." if item else "Подходящего поста нет."
                )
            elif command == "times":
                if not tail:
                    await event.respond(
                        "Расписание: "
                        + ", ".join(
                            f"{slot.time} {slot.kind}"
                            + (f" {slot.source}" if slot.source else "")
                            for slot in self.state.slots()
                        )
                    )
                else:
                    times = [_valid_time(value.strip()) for value in tail.split(",")]
                    for slot in self.state.slots():
                        self.state.remove_slot(slot.time)
                    for run_time in sorted(set(times)):
                        self.state.set_slot(Slot(run_time))
                    await event.respond("Расписание обновлено.")
            elif command == "slot":
                if len(arguments) < 2:
                    raise ValueError(
                        "Формат: /slot ЧЧ:ММ "
                        "any|video|image|news [ИСТОЧНИК]."
                    )
                run_time, kind = _valid_time(arguments[0]), arguments[1].lower()
                if kind not in {"any", "video", "image", "news"}:
                    raise ValueError("Тип слота: any, video, image или news.")
                source = str(normalize_peer(arguments[2])) if len(arguments) > 2 else None
                category = "news" if kind == "news" else "content"
                if source and source not in self._selected_sources(category=category):
                    raise ValueError(
                        "Источник не относится к категории выбранного слота."
                    )
                self.state.set_slot(Slot(run_time, kind, source))
                await event.respond(f"Слот {run_time}: {kind}" + (f", {source}" if source else ""))
            elif command == "unslot":
                if not arguments:
                    raise ValueError("Укажите время слота.")
                removed = self.state.remove_slot(_valid_time(arguments[0]))
                await event.respond("Слот удалён." if removed else "Слот не найден.")
            elif command == "signature":
                if not tail:
                    await event.respond(
                        f"Подпись: {self.state.get_setting('signature_text')} | "
                        f"{self.state.get_setting('signature_url')}"
                    )
                else:
                    parts = [part.strip() for part in tail.rsplit("|", 1)]
                    if len(parts) != 2 or not all(parts):
                        raise ValueError("Формат: /signature ТЕКСТ | https://ссылка")
                    parsed = urlparse(parts[1])
                    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                        raise ValueError("Подпись должна содержать http(s)-ссылку.")
                    self.state.set_setting("signature_text", parts[0])
                    self.state.set_setting("signature_url", parts[1])
                    await event.respond("Подпись MAX обновлена.")
            elif command == "max_status":
                bot_error = ""
                try:
                    bot = await self.publisher.max_client.bot_info()
                except RuntimeError as exc:
                    bot = {"user_id": 0, "name": "не определён", "username": ""}
                    bot_error = str(exc)
                channels_error = ""
                try:
                    channels = await self.publisher.max_client.discover_channels()
                except RuntimeError as exc:
                    channels = []
                    channels_error = str(exc)
                if channels:
                    username = (
                        f" (@{bot['username']}, ID {bot['user_id']})"
                        if bot["username"]
                        else f" (ID {bot['user_id']})"
                    )
                    await event.respond(
                        f"MAX-бот Render: {bot['name']}{username}"
                        + (f"\nMAX API бота: {bot_error}" if bot_error else "")
                        + "\n"
                        "MAX-каналы:\n"
                        + "\n".join(
                            f"• {channel['title']} — {channel['chat_id']}\n"
                            f"  админ: {'да' if channel['is_admin'] else 'нет'}, "
                            f"публикация: {'да' if channel['can_write'] else 'нет'}"
                            + (
                                f"\n  MAX API: {channel['membership_error']}"
                                if channel.get("membership_error")
                                else ""
                            )
                            for channel in channels
                        )
                    )
                else:
                    await event.respond(
                        "MAX не вернул bot_added для активного канала. "
                        "Удалите и снова добавьте бота администратором."
                        + (f"\nMAX API: {channels_error}" if channels_error else "")
                    )
            elif command == "max_probe":
                mid = await self.publisher.max_client.send(
                    "Проверка связи Desiree",
                    [],
                )
                await event.respond(f"MAX отвечает. Тест опубликован: {mid}")
            elif command == "retry":
                if not arguments:
                    raise ValueError("Укажите ID элемента очереди.")
                await event.respond(
                    "Возвращено в очередь." if self.state.retry(arguments[0])
                    else "Элемент с ошибкой не найден."
                )
            else:
                return False
        except (ValueError, RuntimeError) as exc:
            await event.respond(f"Ошибка: {exc}")
        return True
