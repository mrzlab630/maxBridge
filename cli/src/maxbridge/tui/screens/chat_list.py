"""Экран списка чатов — каналы и диалоги."""

import asyncio
import logging

from rich.markup import escape
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Input, Label, OptionList
from textual.widgets.option_list import Option

from maxbridge.auth.session import Session
from maxbridge.protocol.max_client import MaxClient
from maxbridge.tui.helpers import connect_and_login
from maxbridge.tui.screens.chat_view import (
    ChatViewScreen,
    _contact_names,
    _dialog_participant_ids,
    _parse_user_id,
    _resolve_user_names,
)
from maxbridge.tui.styles import CYBERPUNK_CSS
from maxbridge.utils.constants import Opcode
from maxbridge.utils.logger import redact_secrets

TEXT_PREVIEW_LEN = 40
logger = logging.getLogger("maxbridge.tui.chat_list")


async def _resolve_dialog_titles(
    client: MaxClient, chats: list[dict], login_payload: dict,
) -> dict[int, str]:
    """Resolve display titles for unnamed dialogs in a login chat list."""
    profile_contact = (login_payload.get("profile") or {}).get("contact") or {}
    my_id = _parse_user_id(profile_contact.get("id"))
    contact_names = _contact_names(login_payload.get("contacts") or [])
    dialog_participants = {
        chat_id: _dialog_participant_ids(chat)
        for chat in chats
        if (chat_id := chat.get("id") or chat.get("chatId"))
        and chat.get("type") == "DIALOG"
        and not (chat.get("title") or chat.get("name"))
    }
    peer_ids = {
        pid for participants in dialog_participants.values()
        for pid in participants if pid != my_id
    }
    await _resolve_user_names(client, peer_ids, contact_names)

    titles: dict[int, str] = {}
    for chat_id, participants in dialog_participants.items():
        peer_id = next((pid for pid in participants if pid != my_id), None)
        if peer_id is not None:
            titles[chat_id] = contact_names.get(peer_id, f"User {peer_id}")
        else:
            titles[chat_id] = "Избранное" if participants else "DM"
    return titles


class ChatListScreen(Screen):
    CSS = CYBERPUNK_CSS + """
    #join-row { height: 3; padding: 0 1; }
    #join-input { width: 1fr; }
    #join-btn { width: auto; min-width: 20; }
    """

    BINDINGS = [
        Binding("escape", "go_back", "Назад"),
        Binding("enter", "open_selected", "Открыть"),
    ]

    def __init__(self, session: Session, aid: str) -> None:
        super().__init__()
        self._session = session
        self._aid = aid
        self._chat_ids: list[int] = []
        self._unread: dict[int, int] = {}
        self._titles: dict[int, str] = {}
        self._types: dict[int, str] = {}
        self._last_texts: dict[int, str] = {}
        self._client = None
        self._disconnect_task: asyncio.Task[None] | None = None

    def compose(self) -> ComposeResult:
        yield Label(Text(f"  📋 КАНАЛЫ И ЧАТЫ [{self._aid}]"), classes="screen-title")
        with Horizontal(id="join-row"):
            yield Input(
                placeholder="📥 Ссылка: https://max.ru/join/...",
                id="join-input")
            yield OptionList(
                Option("[green]📥 Подписаться[/green]", id="join"),
                id="join-btn")
        yield OptionList(id="chat-list-view")
        yield Label("[dim]↑↓ Навигация  Enter=Открыть  ESC=Назад[/dim]",
                    classes="hint")

    def on_mount(self) -> None:
        self._load_chats()

    def action_go_back(self) -> None:
        self._disconnect()
        self.app.pop_screen()

    def action_open_selected(self) -> None:
        ol = self.query_one("#chat-list-view", OptionList)
        if ol.highlighted is not None and ol.highlighted < len(self._chat_ids):
            cid = self._chat_ids[ol.highlighted]
            self._disconnect()
            self.app.push_screen(
                ChatViewScreen(self._session, cid, self._aid))

    @on(OptionList.OptionSelected, "#chat-list-view")
    def _on_select(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if idx < len(self._chat_ids):
            cid = self._chat_ids[idx]
            self._disconnect()
            self.app.push_screen(
                ChatViewScreen(self._session, cid, self._aid))

    @on(Input.Submitted, "#join-input")
    def _on_join_input(self, event: Input.Submitted) -> None:
        link = event.value.strip()
        if link:
            self._do_join(link)

    @on(OptionList.OptionSelected, "#join-btn")
    def _on_join_btn(self, event: OptionList.OptionSelected) -> None:
        link = self.query_one("#join-input", Input).value.strip()
        if link:
            self._do_join(link)
        else:
            self.notify("📥 Вставьте ссылку в поле", severity="warning")

    @work(thread=False)
    async def _do_join(self, link: str) -> None:
        if not self._client:
            self.notify("❌ Нет подключения", severity="error")
            return
        hash_part = link
        if "/join/" in link:
            hash_part = link.split("/join/")[-1].strip("/")
        elif "max.ru/" in link:
            hash_part = link.split("max.ru/")[-1].strip("/")
        try:
            resp = await self._client.invoke_method(
                opcode=Opcode.RESOLVE_BY_LINK,
                payload={"link": f"join/{hash_part}"}, timeout=10)
            payload = resp.get("payload") or {}
            if payload.get("error"):
                message = redact_secrets(payload.get("localizedMessage") or payload["error"])
                self.notify(
                    f"❌ {escape(message)}",
                    severity="error")
                return
            resp2 = await self._client.invoke_method(
                opcode=Opcode.JOIN_CHANNEL,
                payload={"link": f"join/{hash_part}"}, timeout=10)
            p2 = resp2.get("payload") or {}
            if p2.get("error"):
                message = redact_secrets(p2.get("localizedMessage") or p2["error"])
                self.notify(
                    f"❌ {escape(message)}",
                    severity="error")
            else:
                self.notify("✅ Подписка оформлена!", severity="information")
                self.query_one("#join-input", Input).value = ""
                self._disconnect()
                self._chat_ids.clear()
                self._load_chats()
        except Exception as e:
            logger.exception("Failed to join a MAX chat for account '%s'", self._aid)
            self.notify(f"❌ {escape(redact_secrets(e))}", severity="error")

    def _disconnect(self) -> None:
        if self._client:
            self._disconnect_task = asyncio.create_task(self._client.disconnect())
            self._client = None

    async def on_unmount(self) -> None:
        self._disconnect()
        if self._disconnect_task:
            await self._disconnect_task

    def _render_list(self) -> None:
        ol = self.query_one("#chat-list-view", OptionList)
        highlighted = ol.highlighted
        ol.clear_options()
        for cid in self._chat_ids:
            ctype = escape(f"{self._types.get(cid, '?'):8}")
            title = self._titles.get(cid) or str(cid)
            last_text = self._last_texts.get(cid, "")
            new = self._unread.get(cid, 0)
            badge = f" [bold red]({escape(str(new))})[/bold red]" if new else ""
            prompt = Text.from_markup(
                f"[magenta]{ctype}[/magenta] "
                f"[cyan]{escape(title)}[/cyan]{badge}\n"
                f"         [dim]{escape(last_text)}[/dim]",
            )
            ol.add_option(Option(prompt, id=str(cid)))
        if highlighted is not None and highlighted < len(self._chat_ids):
            ol.highlighted = highlighted

    @work(thread=False)
    async def _load_chats(self) -> None:
        ol = self.query_one("#chat-list-view", OptionList)
        ol.clear_options()
        ol.add_option(Option("[dim]⏳ Загрузка...[/dim]", id="loading"))
        try:
            if self._disconnect_task:
                await asyncio.shield(self._disconnect_task)
                self._disconnect_task = None
            self._client, login_resp = await connect_and_login(
                self._session, config=getattr(self.app, "_config", None),
            )
            lp = login_resp.get("payload") or {}

            chats_data = lp.get("chats") or []
            chats_data.sort(
                key=lambda c: c.get("lastEventTime", 0), reverse=True)
            dialog_titles = await _resolve_dialog_titles(self._client, chats_data, lp)

            self._chat_ids.clear()
            for chat in chats_data:
                cid = chat.get("id") or chat.get("chatId", 0)
                if not cid:
                    continue
                ctype = chat.get("type", "?")
                title = chat.get("title") or chat.get("name") or dialog_titles.get(cid, "")
                last_msg = chat.get("lastMessage", {})
                last_text = (last_msg.get("text", "") or "")[:TEXT_PREVIEW_LEN]
                self._chat_ids.append(cid)
                self._unread[cid] = chat.get("newMessages", 0)
                self._titles[cid] = title
                self._types[cid] = ctype
                self._last_texts[cid] = last_text

            self._render_list()
            if not self._chat_ids:
                ol.clear_options()
                ol.add_option(Option("[dim]💤 Чатов не найдено[/dim]"))

            # Live обновление счётчиков
            async def on_msg(cli, pkt):
                p = pkt.get("payload") or {}
                if pkt.get("opcode") == 128:
                    cid = p.get("chatId")
                    if cid and cid in self._unread:
                        unread = p.get("unread")
                        self._unread[cid] = (
                            unread if isinstance(unread, int)
                            else self._unread.get(cid, 0) + 1)
                        text = (p.get("message", {}).get("text", "") or "")
                        if text:
                            self._last_texts[cid] = text[:TEXT_PREVIEW_LEN]
                        self._render_list()

            if self._client:
                self._client.set_packet_callback(on_msg)
        except Exception as e:
            logger.exception("Failed to load MAX chats for account '%s'", self._aid)
            ol.clear_options()
            ol.add_option(
                Option(Text.from_markup(f"[red]❌ Ошибка: {escape(redact_secrets(e))}[/red]"))
            )
