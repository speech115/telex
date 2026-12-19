# Layer 233 clone fidelity unknowns audit

Primary-source resolution, local Telethon layer 233 wire experiments, and local `telex` seam checks for all ten unknown scopes originally separated in `docs/clone-fidelity.md`.

## Evidence baseline

- Installed Telethon: `1.46.0`, TL schema layer `233`.
- Official TDLib primary source: `tdlib/td` commit `ba53e6aefe05047ca11c476bfad519c5d580e7d5` (`td/generate/scheme/td_api.tl`, `td/generate/scheme/telegram_api.tl`, `td/telegram/*.cpp`).
- Official Telegram Desktop primary source: `telegramdesktop/tdesktop` commit `a963d09456f2ebe9990987e99c0821347fab9e33` (`Telegram/SourceFiles/**`).
- Local `telex` clone code: `src/telex/clone/` (`fidelity.py`, `replies.py`, `quotes.py`, `quote_fallback.py`, `send.py`, `sync.py`, `verify.py`).
- Automated offline verification: `tests/test_clone_unknowns.py`.

## Epistemic bar

An unknown scope is promoted to `proven` only when first-party Telegram client/TDLib source and local TL wire experiments directly answer its verification question.
When server-side rollout or acceptance behavior cannot be deduced from official client source without hitting Telegram live servers, the ceiling is narrowed if proven while `certainty` remains `unknown` (`unverified_live`) with an explicit remaining live test.

## Per-case outcome summary

| # | Scope | Outcome | Ceiling | telex | Certainty | Evidence | Priority | Remaining live test |
|---|---|---|---|---|---|---|---|---|
| 1 | `Channel.in_news` | Resolved | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | None (viewer-local subscription state) |
| 2 | `Channel.linked_community_id` | Narrowed, kept unknown | `conditional` | `not_implemented` | `unknown` | `unverified_live` | `-` | Compare only. No community creation or linking. |
| 3 | `ChannelFull.has_welcome_messages` | Resolved | `conditional` | `partial` | `proven` | `code+tl` | `-` | Optional parity check: `ephemeral.SendMessageRequest(welcome=True, receiver_id=InputUserEmpty())` on private megagroup vs broadcast |
| 4 | `ChannelFull.guard_bot_id` | Resolved | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | None for private creator-only clones (optional only for opt-in admin cloning) |
| 5 | `ChannelFull.share_theme` | Resolved | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | Optional confirmation: server rejects `SetShareThemeRequest` on username-less private channel |
| 6 | `MessageReplyHeader.reply_to_ephemeral` | Resolved | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | Optional confirmation: regular `SendMessageRequest` rejects `InputReplyToEphemeralMessage` |
| 7 | `MessageReplyHeader.quote_rich` | Resolved | `conditional` | `preserved` | `proven` | `code+tl` | `-` | Parity check: user-account `InputReplyToMessage.quote_rich` read-back on a cloned `RichMessage` |
| 8 | `MessageMedia.MessageMediaWidget` (+ 10 fields) | Resolved | `conditional` | `partial` | `proven` | `docs+tl` | `-` | Parity check: `ForwardMessagesRequest(drop_author=False)` vs `drop_author=True` on a bot widget into a private channel |
| 9 | `MessageEntity.MessageEntityTonAddress` | Narrowed, kept unknown | `native` | `preserved` | `unknown` | `unverified_live` | `-` | Required to promote: explicit outgoing `MessageEntityTonAddress` in `SendMessageRequest.entities` accepted/ignored vs rejected |
| 10 | `MessageAction.MessageActionChangeCommunity` | Resolved | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | None (service action cannot be forged; steady state tracked on `Channel.linked_community_id`) |

Totals: 8 of 10 scopes (18 of 20 matrix entries) promoted to `proven`; 2 of 10 scopes (2 of 20 matrix entries) narrowed with resolved ceilings (`conditional` and `native`) and kept `unknown` (`unverified_live`) pending live server probes.

---

## Detailed per-case analysis

### 1. `Channel.in_news`

- **Original question:** Verify whether `Channel.in_news` is strictly server-curated or controlled by a channel setting added after layer 225.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`supergroup.is_hidden_from_chat_lists` L3569, `toggleChatIsHiddenFromChatLists` L15597-15602, `getNewsfeed` L13553-13562): defines the flag as `"True, if the channel isn't shown in chat lists because the current user joined it only for the newsfeed. This field is only applicable to channels"`.
  - `tdlib/td:td/telegram/DialogParticipantManager.cpp` (`EditChannelNewsQuery` L822-853, `join_channel` L2655): mutates per-viewer newsfeed membership via `channels.joinChannel#416cb50c(for_news=True)` and `channels.editChannelNews#d704f985(channel, news)` in post-233 `telegram_api.tl`.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_chat_participants.cpp` (`NewsCheckEligible` L43-48, `applyInNews` L861-879) and `data/data_session.cpp`: tracks `in_news` only when `channel->isBroadcast() && channel->haveLeft()`.
- **Local TL wire experiment:**
  - `types.Channel` (`0x7ad15240`) round-trips `in_news=True` (`flags2` bit 21) in 40 bytes on Telethon layer 233.
  - Telethon layer 233 exposes `channels.JoinChannelRequest#7f6a1e22(channel)` without `for_news` and has no `channels.EditChannelNewsRequest`.
- **Verdict:** **Resolved (`proven`, `viewer_state`, `not_applicable`, `-`).** Neither server-curated nor channel-wide metadata; purely per-viewer subscription state that cannot apply to a creator-owned private clone (`creator=True`, `left=False`).
- **Remaining live test:** None.

### 2. `Channel.linked_community_id`

- **Original question:** Test whether regular user accounts can create a private Community and link a cloned channel via `communities.CreateRequest` and `communities.TogglePeerLinkRequest`.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`createCommunity` L13436-13441, `addCommunityChat` L13463-13470): regular user accounts create communities and add owned basic groups, supergroups, channels, or owned bots; `is_hidden=True` makes a linked chat visible only to community administrators.
  - `tdlib/td:td/telegram/CommunityManager.cpp` (`CreateCommunityQuery` L243-277, `ToggleCommunityPeerLinkQuery` L354-390, `add_community_dialog` L2187-2199, `is_dialog_owner` L2201-2216): calls `communities.CreateRequest` and `communities.TogglePeerLinkRequest` without any bot check, enforcing creator ownership (`is_dialog_owner`) of the linked peer; non-admins of an existing community trigger `COMMUNITY_REQUEST_CREATED`.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_communities.cpp` (L50-115): confirms `communities.CreateRequest(title, about, peer, hidden)` and appConfig caps `community_peers_limit` / `community_bot_peers_limit` (default 100).
- **Local TL wire experiment:**
  - `types.Channel(..., linked_community_id=777)` (`0x7ad15240`), `functions.communities.CreateRequest` (`0xa63859ec`, 36 bytes), and `functions.communities.TogglePeerLinkRequest` (`0x736dcfea`, 48 bytes) round-trip cleanly on layer 233.
- **Verdict:** **Narrowed to `Ceiling.CONDITIONAL`, kept `unknown` (`unverified_live`, `not_implemented`, `-`).** Client code confirms regular user RPCs and ownership preconditions (and shows linking a clone into a third-party source community would leak the private clone or fail, while recreating a source community requires owning all sibling peers). However, client code does not reveal whether Telegram production servers currently accept `communities.CreateRequest(hidden=True)` for non-Premium user accounts on private single-member clone channels.
- **Scope** Compare the current peer in the full channel response. Never create or link a community for this audit. Server eligibility is untested.

### 3. `ChannelFull.has_welcome_messages`

- **Original question:** Verify whether `ephemeral.GetWelcomeMessagesRequest` and `ephemeral.SendMessageRequest(welcome=True)` are usable by regular user accounts on private megagroups or restricted to bots.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`chat.has_welcome_messages` L4518, `chatAdministratorRights.can_send_welcome_messages` L1214, `loadChatWelcomeMessages` / `addChatWelcomeMessage` / `editChatWelcomeMessage` / `deleteChatWelcomeMessage` / `deleteAllChatWelcomeMessages` L14533-14556): `has_welcome_messages` is visible only to administrators with `can_change_info`, and welcome message CRUD requires `can_send_welcome_messages`.
  - `tdlib/td:td/telegram/WelcomeMessageManager.cpp` (`GetWelcomeMessagesQuery` L46-79, `AddWelcomeMessageQuery` L81-127, `can_access_welcome_messages` L339-349, `get_current_state` L933-941): explicitly skips bots (`if (!is_authorized() || is_bot()) return;`), proving welcome messages are a regular user-account admin feature. Sends `ephemeral.SendMessageRequest(welcome=True, peer=input_peer, receiver_id=InputUserEmpty(), ...)`.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/data/components/welcome_messages.cpp` (L50-53, L272-321): sends `MTPephemeral_SendMessage` with `Flag::f_welcome | Flag::f_peer` and `MTP_inputUserEmpty()`, capped by `ephemeral_welcome_messages_max` (default 5).
- **Local TL wire experiment:**
  - `types.ChannelFull(..., has_welcome_messages=True)` (`0xc4c4dd40`), `functions.ephemeral.GetWelcomeMessagesRequest` (`0xdb9ac18d`, 32 bytes), `functions.ephemeral.SendMessageRequest(receiver_id=InputUserEmpty(), welcome=True, ...)` (`0xba8d5f35`, 48 bytes), and `types.ChatAdminRights(manage_welcome_messages=True)` (`0x5fb224d5`, 8 bytes) round-trip cleanly.
- **Verdict** Conditional creation-time support with management rights on both peers. The offline tests in `tests/test_clone_welcome_and_avatar.py` cover access checks and duplicate suppression. Live parity remains unverified.
- **Follow-up note for parent:** `ChatFull.has_welcome_messages` in `scripts/clone_fidelity.py` (outside our owned unknown entries) currently still carries `Ceiling.VIEWER_STATE` and an outdated note pointing to `ChannelFull.has_welcome_messages` as unknown; update it to `Ceiling.CONDITIONAL` when reconciling.
- **Remaining live test (optional parity check):** Confirm `ephemeral.GetWelcomeMessagesRequest` and `ephemeral.SendMessageRequest(welcome=True, receiver_id=InputUserEmpty())` succeed on a private megagroup and check whether broadcast channels accept them.

### 4. `ChannelFull.guard_bot_id`

- **Original question:** Verify server preconditions for `channels.ToggleJoinRequestRequest(guard_bot=...)` on layer 233.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`supergroupFullInfo.guard_bot_user_id` L3626, `chatJoinResultGuardBotApprovalRequired` L3418-3421, `getGuardBotWebAppUrl` L15017-15020, `toggleSupergroupJoinByRequest` L17353-17359): admin-only on source; requires an ordinary supergroup (not broadcast, gigagroup, or monoforum), `can_restrict_members` right, `join_by_request=True`, and a bot with `userTypeBot.is_guard == true` already promoted as admin with `can_invite_users` right.
  - `tdlib/td:td/telegram/ChatManager.cpp` (`ToggleChannelJoinRequestQuery` L679-722, `toggle_channel_join_request` L3495-3514): enforces ordinary supergroup + `can_restrict_members` and dispatches `channels.toggleJoinRequest(apply_to_invites, channel, enabled, guard_bot)`.
- **Local TL wire experiment:**
  - `types.ChannelFull(..., guard_bot_id=300)` (`0xc4c4dd40`), `functions.channels.ToggleJoinRequestRequest(..., guard_bot=InputUser)` (`0x0ecc2618`, 52 bytes), and `types.User(id=300, bot=True, bot_info_version=1, bot_guard=True)` (`0xb1b8cc83`, 24 bytes) round-trip cleanly.
- **Verdict:** **Resolved (`proven`, `conditional`, `not_implemented`, `-`).** Preconditions are fully specified; intentionally not mirrored (`Priority.NONE`) because join-request gating is irrelevant and promoting a third-party bot violates the private creator-only clone invariant.
- **Remaining live test:** None for private clones (optional only if an opt-in multi-member admin clone mode is ever added).

### 5. `ChannelFull.share_theme`

- **Original question:** Test whether `messages.SetShareThemeRequest` works on unboosted user-owned private channels for `ShareThemeEmojiBackdrop` and whether `ShareThemeGift` requires gift ownership.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`profileShareTheme*` / `inputProfileShareTheme*` L4970-5010, `setProfileShareTheme` L17850-17854): explicitly requires `"The chat must have a username"` and `can_change_info`, and documents `inputProfileShareThemeUpgradedGift` as `"owned by the user or the chat, for which the theme is set"`.
  - `tdlib/td:td/telegram/ThemeManager.cpp` (`get_input_share_theme` L206-275, `SetShareThemeQuery` L277-305, `set_profile_share_theme` L1306-1316): sends `messages.setShareTheme` with `shareThemeDefault`, `shareThemeEmojiBackdrop` (0-6 emojis + optional backdrop), or `inputShareThemeGift`.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_share_themes.cpp` (`CanSave` L110-117, `Serialize` L55-80) and `data/data_channel.cpp` (`canEditEmoji` L824-826): `ShareThemes::CanSave(channel)` returns `!channel->username().isEmpty() && channel->canEditEmoji()`, and serializes `ShareThemeGift` as `MTP_inputShareThemeGift(InputSavedStarGiftId(...))`.
- **Local TL wire experiment:**
  - `types.ChannelFull(..., share_theme=ShareThemeEmojiBackdrop(...))` (`0xc4c4dd40`), `functions.messages.SetShareThemeRequest` (`0x698a9b1a`) for `ShareThemeDefault` (28 bytes), `ShareThemeEmojiBackdrop` (56 bytes), and `InputShareThemeGift` (60 bytes), plus `functions.messages.GetShareThemeBackdropsRequest` (`0xf4599ef2`, 8 bytes) round-trip cleanly.
- **Verdict:** **Resolved (`proven`, `conditional`, `not_implemented`, `-`).** Both questions are answered: `SetShareThemeRequest` requires a public channel username (incompatible with the private-clone `username=None` invariant), and `ShareThemeGift` requires owning that upgraded StarGift via `InputSavedStarGift`.
- **Remaining live test (optional confirmation):** Confirm Telegram rejects `messages.SetShareThemeRequest` on a username-less private channel and check whether public channels require any boost level for `ShareThemeEmojiBackdrop`.

### 6. `MessageReplyHeader.reply_to_ephemeral`

- **Original question:** Verify whether ephemeral messages ever appear in cloneable history and whether `InputReplyToEphemeralMessage` is bot-only or user-usable.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`inputMessageReplyToEphemeralMessage` L3962-3963, `sendEphemeralMessage` L14110-14141): `inputMessageReplyToEphemeralMessage` is documented `"for bots only"` in `td_api`; `sendEphemeralMessage` sends ephemeral bot-command exchanges that are stored only in local client DB.
  - `tdlib/td:td/telegram/MessagesManager.cpp` (`get_message_id_of_ephemeral_message_id` L4028-4039, `on_new_ephemeral_message` L4045-4097, `create_message_input_reply_to` L21213-21226) and `RepliedMessageInfo.cpp` (L74-83): ephemeral messages arrive only via `UpdateNewEphemeralMessage` (`EphemeralMessage#dd27bee9`), get client-local IDs, and never appear in server `messages.GetHistoryRequest` history.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/data/components/ephemeral_messages.cpp` (L37, L169-207, L628-704, L1012-1051): ephemeral messages are pruned locally after 2 days; user clients pass `InputReplyToEphemeralMessage` only inside `ephemeral.SendMessageRequest` targeting the originating bot, never on regular `messages.SendMessageRequest`.
- **Local TL wire experiment & seam check:**
  - `types.MessageReplyHeader(reply_to_ephemeral=True, reply_to_msg_id=5)` (`0xddb5ab75`, `flags` bit 13), `types.InputReplyToEphemeralMessage(id=5)` (`0x4119b95e`), and `types.EphemeralMessage` (`0xdd27bee9`) round-trip cleanly; `replies.target()` flattens `reply_to_ephemeral=True` and `verify.py:1019` records it as expected `reply_flattened`.
- **Verdict:** **Resolved (`proven`, `protocol_impossible`, `not_applicable`, `-`).** Ephemeral messages never appear in server history, and `InputReplyToEphemeralMessage` does not apply to regular history messages.
- **Remaining live test (optional confirmation):** Confirm `messages.SendMessageRequest(reply_to=InputReplyToEphemeralMessage(id=1))` is rejected on regular history.

### 7. `MessageReplyHeader.quote_rich`

- **Original question:** Verify live whether `InputReplyToMessage.quote_rich` is accepted by user accounts when quoting a `RichMessage` post.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`textQuote` L3895-3907, `inputTextQuote` L3908-3920): regular user clients quote `RichMessage` posts via `quote_rich` (up to 32 allowed inline `RichText` items, total length up to `message_reply_quote_length_max`), ignoring flat `quote_text` when `quote_rich` is non-empty.
  - `tdlib/td:td/telegram/MessageQuote.cpp` (L31-101, L147-178, L216-237): `update_input_reply_to_message` populates `input_reply_to_message->quote_rich_` and `quote_offset_` for user accounts (mutually exclusive with `quote_text_` / `quote_entities_`).
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/data/data_histories.cpp` (L91-111) and `history/history_item_components.cpp` (L494-510): TDesktop sends `Flag::f_quote_rich` from regular user accounts and explicitly documents `"WHY: the server rejects a flat copy of a rich quote, so the flat fields stay empty and replyTo() resends it only as richQuote."`
- **Local TL wire experiment & `telex` seam verification:**
  - `types.MessageReplyHeader(reply_to_msg_id=10, quote=True, quote_offset=7, quote_rich=[TextBold(TextPlain("excerpt"))])` and `types.InputReplyToMessage(reply_to_msg_id=10, quote_offset=7, quote_rich=[...])` round-trip cleanly in 40 bytes on layer 233.
  - `src/telex/clone/replies.py:51-67` accepts `quote_offset` with `quote_rich` when `quote_text is None`, and rejects ambiguous headers that combine `quote_rich` with `quote_text` or `quote_entities`.
  - `src/telex/clone/quotes.py:181,203,275`, `quote_fallback.py:131-143,185-215`, and `verify.py:1047-1064` forward `quote_rich`, render rich excerpts on unreachable foreign fallbacks, strip `quote_rich` on `QUOTE_*` errors, and verify read-back equality.
- **Verdict:** **Resolved (`proven`, `conditional`, `preserved`, `-`).** Regular user-account support is proven by both TDLib and TDesktop, and local `telex` paths match the TDLib/TDesktop mutual-exclusivity and fallback rules.
- **Remaining live test (parity check):** Send `InputReplyToMessage(reply_to_msg_id=dest_rich_id, quote_rich=[TextBold(TextPlain(...))], quote_offset=...)` from a user account to a cloned `RichMessage` post and verify read-back equality.

### 8. `MessageMedia.MessageMediaWidget` (and all 10 fields)

- **Original question:** Test whether a regular user account can forward `MessageMediaWidget` via `ForwardMessagesRequest` or send `InputMediaWidget` and `InputMediaWidgetId`, or if widgets are strictly bot-only.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`messageWidget` L6301-6313, `inputMessageWidget` L7338-7355, `inputMessageSharedWidget` L7350-7362, `editMessageWidgetData` L14206-14213, `answerWidgetQuery` L15073-15076): documents all 10 fields, marks `inputMessageWidget`, `inputMessageSharedWidget`, `editMessageWidgetData`, and `answerWidgetQuery` as `"for bots only"`, and states `public_data` `"will be available in copies and forwards of the message"`.
  - `tdlib/td:td/telegram/MessageContent.cpp`:
    - L5636-5680: `if (!is_bot) return Status::Error(400, "Only bots can send widget messages");` for both `InputMediaWidget` and `InputMediaWidgetId`.
    - L7053-7082 (`can_forward_message_content`): returns `false` when `is_copy=true` (`drop_author=True` / `ServerCopy`), returns `true` when `is_copy=false` (`ForwardMessagesRequest(drop_author=False)`).
    - L11080-11095 (`dup_message_content`): on `MessageContentDupType::Forward`, preserves `width`, `height`, `payload` (zlib-compressed HTML), `public_data`, `public_data_hash`, and `widget_id`, while clearing `chat_data` and setting `is_copy=true`, `can_query=false`, `background_query=false`.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/tgw/tgw_media.cpp` (L101-124, L187-240): independently confirms all 10 fields and `WidgetMedia::forceForwardedInfo() == true` (cannot drop forward author).
- **Local TL wire experiment & `telex` seam findings:**
  - `types.MessageMediaWidget` (`0x2238f214`, all 10 fields with zlib-compressed HTML `payload`, 68 bytes), `types.InputMediaWidget` (`0x44f6c04e`, 48 bytes), and `types.InputMediaWidgetId` (`0x7c855cb5`, 24 bytes) round-trip cleanly on layer 233.
  - The clone attempts a native forward with attribution for eligible widgets. The readback checks dimensions, payload, public data, its hash and widget ID. Chat state and query permissions can reset. A refused forward falls back to a marked snapshot without private data.
- **Verdict** Conditional support with offline verification. See `tests/test_clone_interactive_forward.py`. Real server parity is pending.
- **Remaining live test (parity check):** Forward a bot `MessageMediaWidget` post with `ForwardMessagesRequest(drop_author=False)` vs `drop_author=True` into a private channel from a regular user account, and confirm `SendMediaRequest(InputMediaWidget/InputMediaWidgetId)` returns a bot-only error.

### 9. `MessageEntity.MessageEntityTonAddress`

- **Original question:** Verify whether Telegram accepts explicit outgoing `MessageEntityTonAddress` in `SendMessageRequest.entities` or strips or rejects it and auto-parses from text.
- **Primary-source evidence:**
  - `tdlib/td:td/telegram/MessageEntity.cpp` (`match_ton_addresses` L644-671, `get_continuous_entities_mask` L1544-1553, `get_user_entities_mask` L1560-1564, `get_input_message_entities` L4827-4884) and `td_api.tl` (L974, L6854-6855): proves `MessageEntityTonAddress` is an auto-parsed non-user entity (same family as `Mention`, `Hashtag`, `BotCommand`, `Url`, `Email`, `Phone`, `Cashtag`, `BankCard`) that TDLib strips before sending (`!is_user_entity`) and matches from text via `TonWalletManager::check_ton_address`.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_text_entities.cpp` (L230-232, L300-315, L343-345): `EntitiesToMTP(..., ConvertOption::SkipLocal)` likewise strips `EntityType::TonAddress` on outgoing sends.
- **Local TL wire experiment & `telex` seam findings:**
  - `types.MessageEntityTonAddress(offset=4, length=48)` (`0xfdabbfcd`, 12 bytes) and `functions.messages.SendMessageRequest(..., entities=[MessageEntityTonAddress(...)])` (112 bytes) round-trip cleanly on layer 233.
  - The sender currently passes the entity through. Verification checks both missing and extra TON spans and their UTF-16 offsets, including text following emoji.
- **Verdict:** **Narrowed to `Ceiling.NATIVE`, kept `unknown` (`unverified_live`, `preserved`, `-`).** Because neither TDLib nor TDesktop ever sends explicit `MessageEntityTonAddress` on outgoing requests, client source proves `Ceiling.NATIVE` (via text auto-parsing) but cannot prove whether Telegram's live servers silently ignore vs reject the explicit outgoing entity that `telex` currently transmits.
- **Remaining live check** One message in Saved Messages after synchronization and cooldown, containing both an explicitly marked neutral example and an unmarked control. Delete only the test message. This cannot establish behavior in every peer type.

### 10. `MessageAction.MessageActionChangeCommunity`

- **Original question:** Verify whether `MessageActionChangeCommunity` signals a user-mirrorable community link change on layer 233.
- **Primary-source evidence:**
  - `tdlib/td:td/generate/scheme/td_api.tl` (`messageChatAddedToCommunity` L6421-6422, `messageChatRemovedFromCommunity` L6424-6425): `community_id` present means the chat was added to that community; absent means removed.
  - `tdlib/td:td/telegram/MessageContent.cpp` (`can_forward_message_content` L7080, L6037, L12061-12068, L12940-12948): non-forwardable, server-generated lifecycle service message.
  - `telegramdesktop/tdesktop:Telegram/SourceFiles/history/history_item.cpp`: renders as a system service notice.
- **Local TL wire experiment:**
  - `types.MessageActionChangeCommunity(community_id=777)` (`0x5d20bae8`, 16 bytes) and `types.MessageActionChangeCommunity(community_id=None)` (8 bytes) round-trip cleanly on layer 233.
- **Verdict:** **Resolved (`proven`, `protocol_impossible`, `not_applicable`, `-`).** Server-generated service message that cannot be forged natively; steady-state community membership is tracked canonically on `Channel.linked_community_id` (matching `MessageActionSetChatTheme`, `MessageActionNoForwardsToggle`, and sibling lifecycle actions).
- **Remaining live test** None. Compare the current community link only.

---

## Remaining live test checklist

Live checks require explicit authorization. The approved scope is narrower than all possible parity experiments.

### Gate promotion of the 2 remaining `unknown` scopes

1. `Channel.linked_community_id` is comparison-only. Eligibility for creation is outside the approved scope.
2. `MessageEntity.MessageEntityTonAddress` is limited to the single Saved Messages check above.

### Parity checks for promoted scopes (optional server confirmation)

3. **`ChannelFull.has_welcome_messages`:** Call `ephemeral.GetWelcomeMessagesRequest(peer=dest, hash=0)` and `ephemeral.SendMessageRequest(peer=dest, receiver_id=InputUserEmpty(), message="Welcome", welcome=True, random_id=...)` on a private test megagroup and a private broadcast channel; confirm acceptance and read-back.
4. **`MessageReplyHeader.quote_rich`:** Reply to a cloned `RichMessage` post with `InputReplyToMessage(reply_to_msg_id=dest_rich_id, quote_rich=[TextBold(TextPlain("..."))], quote_offset=...)` and verify echoed `MessageReplyHeader.quote_rich`.
5. **`MessageMedia.MessageMediaWidget`:** Forward a real unprotected bot widget message into a private test channel with `ForwardMessagesRequest(drop_author=False)` (expect `MessageMediaWidget` with `is_copy=True`, `can_query=False`, `background_query=False`, `chat_data=None`) vs `drop_author=True` (expect refusal), and confirm `SendMediaRequest(InputMediaWidget(...))` returns a bot-only error.
6. **`ChannelFull.share_theme` & `MessageReplyHeader.reply_to_ephemeral` (sanity only):** Confirm `messages.SetShareThemeRequest` fails on a username-less private channel and `messages.SendMessageRequest(reply_to=InputReplyToEphemeralMessage(id=1))` fails on regular history.
