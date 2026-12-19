# Telegram clone fidelity ceiling and TL schema audit

Generated offline from the installed Telethon TL schema and cross-checked against `src/telex/clone/` and `core.telegram.org`.
Regenerate this document with `uv run --frozen python scripts/clone_fidelity.py --write`.
Verify zero drift with `uv run --frozen python scripts/clone_fidelity.py --check`.

## Scope and schema baseline

This audit defines the theoretical fidelity ceiling for cloning Telegram channels, supergroups, forums, basic groups, and dialogs into user-owned private channels, forum megagroups, and linked discussion groups using MTProto.
Every claim carries an explicit epistemic label (`proven`, `inferred`, or `unknown`) with a verifiable code, TL, or documentation reference.

| Metric | Value |
|---|---|
| Telethon version | `1.46.0` |
| TL schema layer | `233` |
| `Channel` fields (`0x7ad15240`) | `53` |
| `ChannelFull` fields (`0xc4c4dd40`) | `69` |
| `Chat` fields (`0x41cbf256`) | `15` |
| `ChatFull` fields (`0x2633421b`) | `21` |
| `ForumTopic` fields (`0xfcdad815`) | `22` |
| `Message` TL fields (`0x7600b9d3`) | `49` |
| `MessageService` TL fields (`0x7a800e0a`) | `16` |
| `MessageReplyHeader` and `MessageReplyStoryHeader` fields (`0xddb5ab75`, `0x0e5af939`) | `15` and `2` |
| `MessageMedia` constructors and fields | `20` constructors, `94` fields |
| `DocumentAttribute` constructors (`TypeDocumentAttribute`) | `8` |
| `MessageEntity` constructors (`TypeMessageEntity`) | `26` |
| `ReplyMarkup` constructors (`TypeReplyMarkup`) | `4` |
| `InlineButtonType` and `ButtonType` constructors | `12` inline, `7` reply |
| `MessageAction` constructors (`TypeMessageAction`) | `72` |
| Classified entries by certainty | `470` total (`423` proven, `45` inferred, `2` unknown) |
| Actionable deficits (deduplicated P0, P1, P2) | `2` (`0` P0, `1` P1, `1` P2, `2` proven, `0` inferred) |
| Separated unknowns (deduplicated scopes) | `2` |

## Classification taxonomy

Each field and constructor carries five orthogonal labels.

- Ceiling values: `native` (settable by a regular user account on a clone destination), `conditional` (requires unprotected forward, Premium, channel boosts, peer reachability, or an unlocked item), `snapshot_only` (native recreation cannot preserve votes, payments, or expired state, so text or media snapshot is the ceiling), `protocol_impossible` (server-generated or bot-only in MTProto), `viewer_state` (session-local or per-viewer state with no archive meaning), `unknown` (unverified on layer 233).
- Current `telex` values: `preserved`, `partial`, `snapshot`, `dropped_reported`, `not_implemented`, `not_applicable`.
- Certainty values: `proven` (verified against `src/telex/clone/` or `core.telegram.org` primary docs and Telethon layer 233), `inferred` (deduced from Telethon layer 233 TL signatures or code without explicit `core.telegram.org` confirmation), `unknown` (missing official documentation or live Telegram verification).
- Evidence values: `code+tl`, `docs+tl`, `tl_only`, `unverified_live`.
- Priority values: `P0` (user-visible content loss or send failure on common posts with a direct MTProto fix), `P1` (material fidelity gap on common channel, forum, reply, or media shapes), `P2` (niche, boost-gated, service-log, or reporting-completeness gap), `-` (at ceiling, protocol-impossible, viewer-local, mirror field tracked canonically elsewhere, or blocked on unknown verification).

## Prioritized deficits

These items sit below the Telegram MTProto ceiling in current `src/telex/clone/` code.
Each gap appears once at its canonical actionable level with its certainty and verifiable proof.

| Priority | Scope | Ceiling | telex | Certainty | MTProto mechanism | Proof | Deficit |
|---|---|---|---|---|---|---|---|
| `P1` | `Message.rich_message` | `conditional` | `partial` | `proven` | messages.ForwardMessagesRequest, messages.SendMessageRequest, messages.EditMessageRequest | tests/test_clone_rich_layout.py, tests/test_clone_rich_album.py | Forward eligible posts and albums. Verify the group, item order and each member before advancing. Use InputRichMessage for mapped replies, discussion anchors and reachable unprotected foreign parents. Read back blocks, attachments, parent, thread and quote. Protected content and albums requiring a remapped reply fail closed. |
| `P2` | `MessageReplyHeader.reply_media` | `conditional` | `partial` | `proven` | server-populated foreign reply media preview | tests/test_clone_preview_delivery.py | Forward eligible detached photo and document previews with readback. A changed preview blocks progress. Threaded replies that require a different parent cannot attach an arbitrary preview. Report the loss and leave embedded bytes unchecked. |

## Separated unknowns

These layer 233 fields and constructors lack explicit `core.telegram.org` user-account documentation or live verification.
Do not classify them as actionable deficits until the listed verification question is answered.

| Scope | Ceiling | telex | Evidence | MTProto hint | Proof | Verification question |
|---|---|---|---|---|---|---|
| `Channel.linked_community_id` | `conditional` | `not_implemented` | `unverified_live` | communities.TogglePeerLinkRequest, communities.CreateRequest | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/CommunityManager.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_communities.cpp, telethon.tl.functions.communities.TogglePeerLinkRequest | Is community creation available for a private single-member clone? Out of scope. Only compare the current linked community ID. |
| `MessageEntity.MessageEntityTonAddress` | `native` | `preserved` | `unverified_live` | server auto-parsed from text (TDLib and TDesktop strip outgoing entity) | tdlib/td:td/telegram/MessageEntity.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_text_entities.cpp, telethon.tl.types.MessageEntityTonAddress, src/telex/clone/fidelity.py:ENTITY_POLICY | Verify live whether Telegram servers silently ignore or reject an explicit outgoing MessageEntityTonAddress in SendMessageRequest.entities (TDLib and TDesktop both strip it before send and rely on text auto-parsing). |

## Cross-cutting lifecycle notes

- Internal link rewriting (`src/telex/clone/links.py:sync`) runs only when `--posts-first` is set on a broadcast clone (`src/telex/clone/sync.py:_sync_presentation`). Default syncs, forum topic links, and discussion comments are not rewritten.
- The snapshot policy describes the fallback. Eligible single interactive messages first use native forwarding with readback. No vote, payment or story view is triggered by the fallback.
- RichMessage replies use InputRichMessage and require readback. A partial source, unsupported layout or failed check stops copying.

## Channel fields

All `53` TL fields of `telethon.tl.types.Channel` (`0x7ad15240`).

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-assigned peer id | src/telex/clone/state.py | core.telegram.org/constructor/channel, src/telex/clone/state.py | Destination channel gets a new server id mapped in CloneState. |
| `title` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.EditTitleRequest | src/telex/commands/clone.py, src/telex/clone/cdc.py | src/telex/commands/clone.py:_shape_destination, src/telex/clone/cdc.py:sync_profile_drift | Copied with the intentional [Clone] safety prefix and synced on drift for posts leg. Discussion group title drift is tracked on MessageActionChatEditTitle. |
| `photo` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.EditPhotoRequest | src/telex/clone/init_peers.py, src/telex/clone/cdc.py | src/telex/clone/init_peers.py:copy_profile, src/telex/clone/cdc.py:sync_profile_drift | Static avatar copied on init and re-synced on photo_id drift. Animated video avatars, avatar deletion, and discussion drift are tracked under ChannelFull.chat_photo. |
| `date` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-assigned creation timestamp | src/telex/commands/clone.py | core.telegram.org/method/channels.createChannel | Telegram sets channel creation date to the destination creation time. |
| `creator` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-managed ownership flag | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel, src/telex/clone/init_peers.py:is_private_owned_broadcast | Destination must always have creator=True for the cloning account. |
| `left` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer membership flag | src/telex/clone/resolve.py | core.telegram.org/constructor/channel | Per-viewer membership state on the source peer. |
| `broadcast` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.CreateChannelRequest | src/telex/commands/clone.py | src/telex/commands/clone.py:_destination, core.telegram.org/method/channels.createChannel | Broadcast sources map to private broadcast destinations. |
| `verified` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | Telegram-assigned verification badge | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel | Cannot be set by users. |
| `megagroup` | `native` | `partial` | `proven` | `code+tl` | `-` | channels.CreateChannelRequest | src/telex/commands/clone.py, src/telex/clone/discussion.py | src/telex/commands/clone.py:_destination, src/telex/clone/topics.py:create_request | Forums and linked discussion groups are created as megagroups. Plain megagroup sources intentionally archive into private broadcast channels. |
| `restricted` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-enforced moderation flag | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel | Set only by Telegram moderation. |
| `signatures` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleSignaturesRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.toggleSignatures | Intentionally not mirrored because enabling signatures stamps the cloning account name onto every cloned post instead of original source admins, falsifying attribution. |
| `min` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | TL min-constructor transport flag | src/telex/clone/resolve.py | core.telegram.org/constructor/channel | Transport optimization flag with no channel semantics. |
| `scam` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | Telegram-assigned anti-fraud badge | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel | Set only by Telegram moderation. |
| `has_link` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.SetDiscussionGroupRequest | src/telex/clone/init_peers.py, src/telex/clone/discussion.py | src/telex/clone/discussion.py:ensure_linked | Set automatically when init_discussion links a cloned discussion megagroup. |
| `has_geo` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.CreateChannelRequest, channels.EditLocationRequest | src/telex/commands/clone.py | core.telegram.org/api/nearby, core.telegram.org/method/channels.editLocation | Intentionally not mirrored. channels.EditLocationRequest fails with MEGAGROUP_GEO_REQUIRED on normal supergroups, and creating a geogroup makes it discoverable via contacts.getLocated, breaking the private-clone invariant. |
| `slowmode_enabled` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleSlowModeRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.toggleSlowMode | Boolean mirror of ChannelFull.slowmode_seconds. Tracked canonically on ChannelFull.slowmode_seconds. |
| `call_active` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | ephemeral live call state | src/telex/clone/sync.py | core.telegram.org/constructor/channel | Live group call presence is ephemeral and not archive state. |
| `call_not_empty` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | ephemeral live call state | src/telex/clone/sync.py | core.telegram.org/constructor/channel | Live group call participant presence is ephemeral. |
| `fake` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | Telegram-assigned impersonation badge | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel | Set only by Telegram moderation. |
| `gigagroup` | `conditional` | `not_applicable` | `proven` | `docs+tl` | `-` | channels.ConvertToGigagroupRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.convertToGigagroup | Requires a supergroup near the 200k member threshold, impossible on a private single-member clone. |
| `noforwards` | `native` | `dropped_reported` | `proven` | `code+tl` | `-` | messages.ToggleNoForwardsRequest | src/telex/clone/verify.py | tests/test_clone_appearance.py | Compare in verify only. No restrictions, purchases or paid features are applied by this policy. |
| `join_to_send` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleJoinToSendRequest | src/telex/clone/discussion.py | core.telegram.org/method/channels.toggleJoinToSend | Discussion join policy is irrelevant on a private creator-only clone. |
| `join_request` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleJoinRequestRequest | src/telex/clone/discussion.py | core.telegram.org/method/channels.toggleJoinRequest | Join-request gating is irrelevant on a private creator-only clone. |
| `forum` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.ToggleForumRequest | src/telex/clone/topics.py | core.telegram.org/method/channels.toggleForum, src/telex/clone/topics.py:ensure_forum | Enabled on forum destinations via topics.ensure_forum. |
| `stories_hidden` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | stories.TogglePeerStoriesHiddenRequest | src/telex/clone/init_peers.py | core.telegram.org/api/stories | Per-viewer UI setting hiding a peer's stories. |
| `stories_hidden_min` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | TL min-constructor flag | src/telex/clone/init_peers.py | telethon.tl.types.Channel.stories_hidden_min | Min-constructor transport flag for stories_hidden. |
| `stories_unavailable` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-computed story availability | src/telex/clone/init_peers.py | telethon.tl.types.Channel.stories_unavailable | Derived by Telegram from active channel stories and boosts. |
| `signature_profiles` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleSignaturesRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.toggleSignatures | Intentionally not mirrored because profiles_enabled links the cloning user profile on every copied post instead of original source admins. |
| `autotranslation` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | channels.ToggleAutotranslationRequest | src/telex/clone/verify.py | tests/test_clone_appearance.py | Compare in verify only. No restrictions, purchases or paid features are applied by this policy. |
| `broadcast_messages_allowed` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.UpdatePaidMessagesPriceRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.updatePaidMessagesPrice | Enables a linked monoforum (channel direct messages). Intentionally unset on a creator-only private archive clone. |
| `monoforum` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | system-managed monoforum flag | src/telex/clone/discussion.py | core.telegram.org/method/channels.updatePaidMessagesPrice, src/telex/clone/discussion.py:linked_chat_id | Created automatically by Telegram when channel direct messages are enabled. |
| `forum_tabs` | `native` | `partial` | `proven` | `code+tl` | `-` | channels.ToggleForumRequest | src/telex/clone/topics.py | core.telegram.org/method/channels.toggleForum, src/telex/clone/topics.py:ensure_forum | New forum destinations request source.forum_tabs. |
| `in_news` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | per-viewer newsfeed subscription flag (TDLib channels.editChannelNews post-233) | src/telex/commands/clone.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/DialogParticipantManager.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_chat_participants.cpp, telethon.tl.types.Channel.in_news | Per-viewer newsfeed subscription state (TDLib is_hidden_from_chat_lists) active only on broadcast channels the viewer joined solely for the newsfeed (left=True). Not channel metadata and inapplicable to a creator-owned private clone. Layer 233 exposes Channel.in_news without a local Telethon mutator. |
| `forum_sidebar` | `native` | `partial` | `inferred` | `code+tl` | `-` | channels.ToggleForumRequest | src/telex/clone/topics.py | telethon.tl.functions.channels.ToggleForumRequest, src/telex/clone/topics.py:ensure_forum | New forum destinations request source.forum_sidebar. Inferred native from layer 233 ToggleForumRequest(sidebar=...) because core.telegram.org (layer 225) does not yet document sidebar. |
| `access_hash` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | session-scoped peer auth hash | src/telex/clone/resolve.py | core.telegram.org/constructor/channel | Unique per session and peer. |
| `username` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | channels.UpdateUsernameRequest | src/telex/clone/init_peers.py | src/telex/clone/init_peers.py:is_private_owned_broadcast | Globally unique handle cannot be duplicated. Private clone invariant requires username=None. |
| `restriction_reason` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-enforced restriction metadata | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel | Assigned only by Telegram compliance systems. |
| `admin_rights` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer admin permissions on source | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel | The cloning account is always full creator on the destination. |
| `banned_rights` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer restrictions on source | src/telex/clone/init_peers.py | core.telegram.org/constructor/channel | Per-viewer restriction state. |
| `default_banned_rights` | `native` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.EditChatDefaultBannedRightsRequest | src/telex/clone/verify.py | tests/test_clone_appearance.py | Compare in verify only. No restrictions, purchases or paid features are applied by this policy. |
| `participants_count` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-computed member count | src/telex/clone/roster.py | core.telegram.org/constructor/channel, src/telex/clone/roster.py:collect | Cannot be spoofed on Telegram. Accessible member lists are archived to the participants JSONL sidecar. |
| `usernames` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | channels.ToggleUsernameRequest | src/telex/clone/init_peers.py | src/telex/clone/init_peers.py:is_private_owned_broadcast | Collectible handles are globally unique and forbidden on private clone destinations. |
| `stories_max_id` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed active story id | src/telex/clone/snapshot.py | core.telegram.org/api/stories | Channel story posting requires boosts and expires. Message story links are tracked under MessageMediaStory. |
| `color` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | channels.UpdateColorRequest | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | Creation only. Copy supported values without payment. Refusals are warnings. Verify compares later drift without changing settings. |
| `profile_color` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | channels.UpdateColorRequest | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | Creation only. Copy supported values without payment. Refusals are warnings. Verify compares later drift without changing settings. |
| `emoji_status` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | channels.UpdateEmojiStatusRequest | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | Creation only. Copy supported values without payment. Refusals are warnings. Verify compares later drift without changing settings. |
| `level` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed boost level | src/telex/commands/clone.py | core.telegram.org/api/boost | Determined solely by active Premium boosts applied to the channel. |
| `subscription_until_date` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | viewer paid subscription expiry | src/telex/clone/resolve.py | telethon.tl.types.Channel.subscription_until_date | Per-viewer Stars subscription expiry. |
| `bot_verification_icon` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | third-party bot verification icon | src/telex/clone/init_peers.py | core.telegram.org/constructor/channelFull | Assigned only by an authorized third-party verification bot. |
| `send_paid_messages_stars` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.UpdatePaidMessagesPriceRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.updatePaidMessagesPrice | Monetization setting intentionally left unset on a private archive clone. |
| `linked_monoforum_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | system-assigned monoforum peer id | src/telex/clone/discussion.py | src/telex/clone/discussion.py:linked_chat_id | Explicitly ignored by discussion.linked_chat_id so monoforums are never confused with comment groups. |
| `linked_community_id` | `conditional` | `not_implemented` | `unknown` | `unverified_live` | `-` | communities.TogglePeerLinkRequest, communities.CreateRequest | src/telex/commands/clone.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/CommunityManager.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_communities.cpp, telethon.tl.functions.communities.TogglePeerLinkRequest | TDLib and TDesktop confirm regular user accounts call communities.CreateRequest and communities.TogglePeerLinkRequest on owned chats (hidden=True restricts visibility to community admins, capped by community_peers_limit). Linking a private clone into a third-party source community requires community admin rights or sends a request to source admins, and recreating a source community requires owning all sibling peers. Verify compares the link only. Live server rollout and private-channel eligibility remain unverified. |
| `pinned_msg_id` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.UpdatePinnedMessageRequest | src/telex/clone/pin.py, src/telex/clone/sync.py | src/telex/clone/pin.py:sync_phase, src/telex/clone/sync.py:_sync_presentation | Summary pointer for pinned messages. Canonical multi-pin, default-sync, unpin, forum, and discussion pin gaps are tracked on Message.pinned. |

## ChannelFull fields

All `69` TL fields of `telethon.tl.types.ChannelFull` (`0xc4c4dd40`).

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-assigned peer id | src/telex/clone/state.py | core.telegram.org/constructor/channelFull, src/telex/clone/state.py | Destination channel gets a new server id mapped in CloneState. |
| `about` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.EditChatAboutRequest | src/telex/clone/verify.py | tests/test_clone_appearance.py | Verification reports drift and service events. No additional changes to existing clone appearance. No avatar deletion or discussion group renaming. |
| `read_inbox_max_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer read watermark | src/telex/clone/sync.py | core.telegram.org/constructor/channelFull | Per-viewer read state. |
| `read_outbox_max_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer outbox read watermark | src/telex/clone/sync.py | core.telegram.org/constructor/channelFull | Per-viewer read state. |
| `unread_count` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer unread message count | src/telex/clone/sync.py | core.telegram.org/constructor/channelFull | Per-viewer unread counter. |
| `chat_photo` | `native` | `partial` | `proven` | `code+tl` | `-` | channels.EditPhotoRequest, InputChatUploadedPhoto, InputChatPhotoEmpty | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | On creation use the current video variant and start timestamp when available. Missing video falls back to a still with a warning. Avatar bytes are not certified. |
| `notify_settings` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | account.UpdateNotifySettingsRequest | src/telex/clone/ergonomics.py | src/telex/clone/ergonomics.py:_mute_peer | Viewer notification preference. Clones deliberately mute destinations in ergonomics.apply. |
| `bot_info` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-derived bot member list | src/telex/clone/init_peers.py | core.telegram.org/constructor/channelFull | Populated only by bots actually present as members of the group. |
| `pts` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | updates.GetChannelDifferenceRequest | src/telex/clone/cdc.py | src/telex/clone/cdc.py:collect_channel_difference | Source update sequence cursor tracked in CloneState.source_pts for CDC, never copied to destination. |
| `can_view_participants` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | viewer capability flag | src/telex/clone/roster.py | core.telegram.org/constructor/channelFull, src/telex/clone/roster.py:collect | Server capability bit indicating whether source roster can be read. |
| `can_set_username` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer admin capability flag | src/telex/clone/init_peers.py | core.telegram.org/constructor/channelFull | Viewer permission bit. |
| `can_set_stickers` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server capability flag | src/telex/commands/clone.py | core.telegram.org/method/channels.setStickers | Requires supergroup member threshold (>= 100 members). |
| `hidden_prehistory` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.TogglePreHistoryHiddenRequest | src/telex/clone/discussion.py | src/telex/clone/discussion.py:ensure_linked | Discussion destinations explicitly set hidden_prehistory=False so linked history is always readable. |
| `can_set_location` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer capability flag | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Server permission bit. |
| `has_scheduled` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | admin-only scheduled queue flag | src/telex/clone/sync.py | core.telegram.org/constructor/channelFull | Pending scheduled posts are visible only to source admins and are not part of delivered history. |
| `can_view_stats` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer stats capability flag | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Server permission bit. |
| `blocked` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer block flag | src/telex/clone/resolve.py | core.telegram.org/constructor/channelFull | Viewer-specific state. |
| `can_delete_channel` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer ownership capability flag | src/telex/clone/init_peers.py | core.telegram.org/constructor/channelFull | Server permission bit. |
| `antispam` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleAntiSpamRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.toggleAntiSpam | Requires a large supergroup member threshold and has no function on a private single-member clone. |
| `participants_hidden` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleParticipantsHiddenRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.toggleParticipantsHidden | Requires supergroup member threshold (>= 100 members) and is irrelevant on a private clone. |
| `translations_disabled` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.TogglePeerTranslationsRequest | src/telex/commands/clone.py | core.telegram.org/api/translation, core.telegram.org/method/messages.togglePeerTranslations | Per-viewer UI preference dismissing the real-time chat translation popup for the current account, not a channel-wide setting. Channel autotranslation is tracked on Channel.autotranslation. |
| `stories_pinned_available` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed story capability | src/telex/commands/clone.py | core.telegram.org/api/stories | Derived from channel boost level and active pinned stories. |
| `view_forum_as_messages` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | channels.ToggleViewForumAsMessagesRequest | src/telex/clone/topics.py | core.telegram.org/method/channels.toggleViewForumAsMessages, core.telegram.org/api/forum | Per-viewer local client preference synced across the current account's sessions, not a channel-wide forum default. Channel-wide forum layout is controlled by Channel.forum_tabs and Channel.forum_sidebar. |
| `restricted_sponsored` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | channels.RestrictSponsoredMessagesRequest | src/telex/clone/verify.py | tests/test_clone_appearance.py | Compare in verify only. No restrictions, purchases or paid features are applied by this policy. |
| `can_view_revenue` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer monetization permission | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Owner revenue capability bit. |
| `paid_media_allowed` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server eligibility flag | src/telex/commands/clone.py | core.telegram.org/api/paid-media | Server-determined channel paid-media eligibility. |
| `can_view_stars_revenue` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer monetization permission | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Owner Stars revenue capability bit. |
| `paid_reactions_available` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.SetChatAvailableReactionsRequest | src/telex/clone/verify.py | tests/test_clone_appearance.py | Compare in verify only. No restrictions, purchases or paid features are applied by this policy. |
| `stargifts_available` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-computed channel gift availability | src/telex/commands/clone.py | telethon.tl.types.ChannelFull.stargifts_available | Server-managed Star Gifts availability flag. |
| `paid_messages_available` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-computed paid messages availability | src/telex/commands/clone.py | telethon.tl.types.ChannelFull.paid_messages_available | Server eligibility flag. |
| `has_welcome_messages` | `conditional` | `partial` | `proven` | `code+tl` | `-` | ephemeral.GetWelcomeMessagesRequest, ephemeral.SendMessageRequest (welcome=True, receiver_id=InputUserEmpty) | src/telex/clone/init_peers.py, src/telex/clone/verify.py | tests/test_clone_welcome_and_avatar.py, tests/test_cli_clone_verify.py | Copy supported templates at creation with management rights on both peers. Read existing templates before writes. Report skipped content. Live server acceptance remains unverified. |
| `participants_count` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-computed member count | src/telex/clone/roster.py | core.telegram.org/constructor/channelFull, src/telex/clone/roster.py:collect | Cannot be spoofed. Member roster is archived offline in participants.jsonl when permitted. |
| `admins_count` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed admin count | src/telex/clone/roster.py | core.telegram.org/constructor/channelFull | Server-derived member count. |
| `kicked_count` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed restriction count | src/telex/clone/roster.py | core.telegram.org/constructor/channelFull | Server-derived moderation count. |
| `banned_count` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed ban count | src/telex/clone/roster.py | core.telegram.org/constructor/channelFull | Server-derived moderation count. |
| `online_count` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | ephemeral live presence count | src/telex/clone/roster.py | core.telegram.org/constructor/channelFull | Live online presence counter. |
| `exported_invite` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.ExportChatInviteRequest | src/telex/clone/init_peers.py | core.telegram.org/constructor/channelFull | Source invite links are unique server tokens tied to the source chat. |
| `migrated_from_chat_id` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-recorded basic-group migration id | src/telex/clone/attribution.py | core.telegram.org/constructor/channelFull | Historical migration lineage cannot be forged on a new channel. |
| `migrated_from_max_id` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-recorded basic-group migration boundary | src/telex/clone/attribution.py | core.telegram.org/constructor/channelFull | Historical migration boundary cannot be forged. |
| `pinned_msg_id` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.UpdatePinnedMessageRequest | src/telex/clone/pin.py, src/telex/clone/sync.py | src/telex/clone/pin.py:sync_phase, src/telex/clone/sync.py:_sync_presentation | Summary pointer for pinned messages. Canonical multi-pin, default-sync, unpin, forum, and discussion pin gaps are tracked on Message.pinned. |
| `stickerset` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.SetStickersRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.setStickers | Returns PARTICIPANTS_TOO_FEW below the supergroup member threshold (>= 100 members), impossible on a 1-member private clone. |
| `available_min_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer history floor | src/telex/clone/sync.py | core.telegram.org/constructor/channelFull | Per-viewer visibility boundary. |
| `folder_id` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | messages.UpdateDialogFilterRequest | src/telex/clone/ergonomics.py | src/telex/clone/ergonomics.py:_ensure_folder | Viewer archive folder. Destinations are deliberately filed in the Clone dialog folder by ergonomics.py. |
| `linked_chat_id` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.SetDiscussionGroupRequest | src/telex/clone/discussion.py, src/telex/clone/init_peers.py | src/telex/clone/discussion.py:linked_chat_id, src/telex/clone/init_peers.py:init_discussion | Detected via linked_chat_id and replicated as a private owned discussion megagroup. |
| `location` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.CreateChannelRequest, channels.EditLocationRequest | src/telex/commands/clone.py | core.telegram.org/api/nearby, core.telegram.org/method/channels.editLocation | Intentionally not mirrored. Geogroups require geo_point at creation time and advertise the peer publicly via contacts.getLocated, breaking the private-clone invariant. |
| `slowmode_seconds` | `native` | `dropped_reported` | `proven` | `docs+tl` | `-` | channels.ToggleSlowModeRequest | src/telex/clone/verify.py | tests/test_clone_appearance.py | Compare in verify only. No restrictions, purchases or paid features are applied by this policy. |
| `slowmode_next_send_date` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer cooldown timestamp | src/telex/clone/sync.py | core.telegram.org/constructor/channelFull | Per-viewer slowmode cooldown. |
| `stats_dc` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | server-assigned stats datacenter id | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Internal Telegram routing hint. |
| `call` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | ephemeral active group call handle | src/telex/clone/sync.py | core.telegram.org/constructor/channelFull | Live call reference cannot be archived natively. |
| `ttl_period` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | messages.SetHistoryTTLRequest | src/telex/commands/clone.py | core.telegram.org/method/messages.setHistoryTTL | Intentionally not mirrored because copying an auto-delete timer would erase the cloned archive. |
| `pending_suggestions` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | client UI hint list | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Admin UI prompts with no archive value. |
| `groupcall_default_join_as` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer call join preference | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Per-viewer preference. |
| `theme_emoticon` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.SetChatThemeRequest | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | Creation only. Copy supported values without payment. Refusals are warnings. Verify compares later drift without changing settings. |
| `requests_pending` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | pending user join requests count | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Live moderation queue state. |
| `recent_requesters` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | pending user join requester ids | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Live moderation queue state. |
| `default_send_as` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.SaveDefaultSendAsRequest | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Per-viewer send-as preference. |
| `available_reactions` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.SetChatAvailableReactionsRequest | src/telex/clone/init_peers.py | core.telegram.org/method/messages.setChatAvailableReactions, core.telegram.org/api/reactions | New clones request the source reaction policy, subject to server approval. Custom emoji reactions require destination boosts. |
| `reactions_limit` | `native` | `partial` | `proven` | `docs+tl` | `-` | messages.SetChatAvailableReactionsRequest | src/telex/clone/init_peers.py | core.telegram.org/method/messages.setChatAvailableReactions | New clones request the per-post reaction limit alongside available_reactions without boosts. |
| `stories` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | active peer stories container | src/telex/clone/snapshot.py | core.telegram.org/api/stories | Channel story posting requires boosts and expires. Message-linked stories are tracked under MessageMediaStory. |
| `wallpaper` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.SetChatWallPaperRequest | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | Creation only. Copy supported values without payment. Refusals are warnings. Verify compares later drift without changing settings. |
| `boosts_applied` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer boosts applied to source | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Per-viewer boost counter. |
| `boosts_unrestrict` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.SetBoostsToUnblockRestrictionsRequest | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Group boost-unblock threshold is irrelevant on a private creator-only clone. |
| `emojiset` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | channels.SetEmojiStickersRequest | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | Creation only. Copy supported values without payment. Refusals are warnings. Verify compares later drift without changing settings. |
| `bot_verification` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | third-party bot verification object | src/telex/clone/init_peers.py | core.telegram.org/constructor/channelFull | Assigned only by an authorized verification bot. |
| `stargifts_count` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed received Star Gifts count | src/telex/commands/clone.py | core.telegram.org/constructor/channelFull | Real Star Gifts cannot be duplicated. |
| `send_paid_messages_stars` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.UpdatePaidMessagesPriceRequest | src/telex/commands/clone.py | core.telegram.org/method/channels.updatePaidMessagesPrice | Monetization setting intentionally left unset on a private archive clone. |
| `main_tab` | `native` | `partial` | `proven` | `docs+tl` | `-` | channels.SetMainProfileTabRequest | src/telex/clone/init_peers.py | tests/test_clone_appearance.py | Creation only. Copy supported values without payment. Refusals are warnings. Verify compares later drift without changing settings. |
| `guard_bot_id` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | channels.ToggleJoinRequestRequest (guard_bot=InputUser) | src/telex/commands/clone.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/ChatManager.cpp, telethon.tl.functions.channels.ToggleJoinRequestRequest | TDLib documents exact preconditions for channels.ToggleJoinRequestRequest(guard_bot=...): admin-only on source, ordinary supergroup only (not broadcast, gigagroup, or monoforum), requires can_restrict_members right, join_request=True, and a bot with User.bot_guard=True already promoted as admin with invite_users right. Intentionally not mirrored because join-request gating is irrelevant and adding a third-party admin bot violates the private creator-only clone invariant. |
| `share_theme` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | messages.SetShareThemeRequest, messages.GetShareThemeBackdropsRequest | src/telex/commands/clone.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/ThemeManager.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_share_themes.cpp, telethon.tl.functions.messages.SetShareThemeRequest | TDLib and TDesktop prove messages.SetShareThemeRequest requires a public channel username (The chat must have a username and !channel->username().isEmpty()) plus can_change_info right, and ShareThemeGift requires an upgraded StarGift owned by the chat via InputShareThemeGift(InputSavedStarGift). Intentionally not mirrored because private clone destinations must not hold a public username. |

## Chat fields

All `15` TL fields of `telethon.tl.types.Chat` (`0x41cbf256`) for basic-group sources.

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-assigned basic-group id | src/telex/clone/attribution.py | src/telex/clone/attribution.py:source_kind | Basic groups archive into private broadcast channels with a new destination peer id. |
| `title` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.EditTitleRequest | src/telex/commands/clone.py, src/telex/clone/cdc.py | src/telex/commands/clone.py:_shape_destination | Copied with the [Clone] prefix onto the destination channel and synced on drift. |
| `photo` | `native` | `preserved` | `proven` | `code+tl` | `-` | channels.EditPhotoRequest | src/telex/clone/init_peers.py | src/telex/clone/init_peers.py:copy_profile | Static basic-group avatar copied onto the destination channel. |
| `participants_count` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-computed member count | src/telex/clone/roster.py | src/telex/clone/roster.py:collect | Cannot be spoofed. Basic-group members are archived in participants.jsonl. |
| `date` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-assigned creation timestamp | src/telex/commands/clone.py | core.telegram.org/method/channels.createChannel | Destination gets its own creation timestamp. |
| `version` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-incremented basic-group revision | src/telex/clone/resolve.py | telethon.tl.types.Chat.version | Internal Telegram version counter for legacy basic groups. |
| `creator` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-managed ownership flag | src/telex/clone/init_peers.py | src/telex/clone/init_peers.py:is_private_owned_broadcast | Cloning account always owns the destination channel. |
| `left` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | viewer membership flag | src/telex/clone/resolve.py | telethon.tl.types.Chat.left | Per-viewer membership state on the source basic group. |
| `deactivated` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server basic-group deactivation flag | src/telex/clone/attribution.py | src/telex/clone/attribution.py:source_kind | Refused cleanly with PolicyError when the basic group is deactivated. |
| `call_active` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | ephemeral live call state | src/telex/clone/sync.py | telethon.tl.types.Chat.call_active | Live call presence is ephemeral. |
| `call_not_empty` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | ephemeral live call state | src/telex/clone/sync.py | telethon.tl.types.Chat.call_not_empty | Live call presence is ephemeral. |
| `noforwards` | `native` | `not_implemented` | `proven` | `code+tl` | `-` | messages.ToggleNoForwardsRequest | src/telex/clone/transport.py | core.telegram.org/method/messages.toggleNoForwards, src/telex/clone/transport.py:decide | Read from basic-group source to trigger reupload. Opt-in mirroring gap is tracked canonically on Channel.noforwards. |
| `migrated_to` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server migration pointer | src/telex/clone/attribution.py | src/telex/clone/attribution.py:source_kind | Refused with PolicyError directing the operator to clone the target supergroup instead. |
| `admin_rights` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | viewer admin permissions on source | src/telex/clone/init_peers.py | telethon.tl.types.Chat.admin_rights | Viewer permission bitmask on the source basic group. |
| `default_banned_rights` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | messages.EditChatDefaultBannedRightsRequest | src/telex/commands/clone.py | core.telegram.org/method/messages.editChatDefaultBannedRights | Basic groups archive into broadcast channels where member send restrictions do not apply. Megagroup gap is tracked on Channel.default_banned_rights. |

## ChatFull fields

All `21` TL fields of `telethon.tl.types.ChatFull` (`0x2633421b`) for basic-group sources.

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-assigned basic-group id | src/telex/clone/state.py | src/telex/clone/state.py | Destination channel gets a new server peer id. |
| `about` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.EditChatAboutRequest | src/telex/clone/init_peers.py | src/telex/clone/init_peers.py:copy_profile | Copied via GetFullChatRequest on init. Drift and empty-clear gaps are tracked canonically on ChannelFull.about. |
| `participants` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-managed basic-group member list | src/telex/clone/roster.py | src/telex/clone/roster.py:collect | Cannot be replicated on a private clone. Archived in participants.jsonl. |
| `notify_settings` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | account.UpdateNotifySettingsRequest | src/telex/clone/ergonomics.py | src/telex/clone/ergonomics.py:_mute_peer | Per-viewer notification preference. Destination is muted by ergonomics.py. |
| `can_set_username` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | viewer capability flag | src/telex/clone/init_peers.py | telethon.tl.types.ChatFull.can_set_username | Viewer permission bit. |
| `has_scheduled` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | admin-only scheduled queue flag | src/telex/clone/sync.py | telethon.tl.types.ChatFull.has_scheduled | Pending scheduled queue is not delivered history. |
| `translations_disabled` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.TogglePeerTranslationsRequest | src/telex/commands/clone.py | core.telegram.org/api/translation | Per-viewer translation popup dismissal. |
| `has_welcome_messages` | `conditional` | `not_implemented` | `inferred` | `tl_only` | `-` | ephemeral.GetWelcomeMessagesRequest | src/telex/clone/verify.py | telethon.tl.types.ChatFull.has_welcome_messages | Basic group template support cannot be inferred from ChannelFull. The channel verifier does not fetch ChatFull for basic groups. |
| `chat_photo` | `native` | `partial` | `proven` | `code+tl` | `-` | channels.EditPhotoRequest | src/telex/clone/init_peers.py | src/telex/clone/init_peers.py:copy_profile | Static avatar copied on init. Animated and deletion gaps are tracked canonically on ChannelFull.chat_photo. |
| `exported_invite` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | messages.ExportChatInviteRequest | src/telex/clone/init_peers.py | telethon.tl.types.ChatFull.exported_invite | Invite link token bound to the source chat. |
| `bot_info` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-derived bot member list | src/telex/clone/init_peers.py | telethon.tl.types.ChatFull.bot_info | Populated only by bots present in the group. |
| `pinned_msg_id` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.UpdatePinnedMessageRequest | src/telex/clone/pin.py | src/telex/clone/pin.py:_source_pinned_msg_id | Basic groups sync only the single latest pinned_msg_id. Multi-pin gap is tracked canonically on Message.pinned. |
| `folder_id` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | messages.UpdateDialogFilterRequest | src/telex/clone/ergonomics.py | src/telex/clone/ergonomics.py:_ensure_folder | Per-viewer folder placement. |
| `call` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | ephemeral active group call handle | src/telex/clone/sync.py | telethon.tl.types.ChatFull.call | Live call reference cannot be archived natively. |
| `ttl_period` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | messages.SetHistoryTTLRequest | src/telex/commands/clone.py | core.telegram.org/method/messages.setHistoryTTL | Intentionally not mirrored because auto-delete would erase the archive. |
| `groupcall_default_join_as` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | viewer call join preference | src/telex/commands/clone.py | telethon.tl.types.ChatFull.groupcall_default_join_as | Per-viewer preference. |
| `theme_emoticon` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | messages.SetChatThemeRequest | src/telex/commands/clone.py | core.telegram.org/api/themes | Mirror of ChannelFull.theme_emoticon, tracked canonically on ChannelFull.theme_emoticon. |
| `requests_pending` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | pending user join requests count | src/telex/commands/clone.py | telethon.tl.types.ChatFull.requests_pending | Live moderation queue state. |
| `recent_requesters` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | pending user join requester ids | src/telex/commands/clone.py | telethon.tl.types.ChatFull.recent_requesters | Live moderation queue state. |
| `available_reactions` | `conditional` | `not_implemented` | `proven` | `docs+tl` | `-` | messages.SetChatAvailableReactionsRequest | src/telex/commands/clone.py | core.telegram.org/method/messages.setChatAvailableReactions | Mirror of ChannelFull.available_reactions, tracked canonically on ChannelFull.available_reactions. |
| `reactions_limit` | `native` | `not_implemented` | `proven` | `docs+tl` | `-` | messages.SetChatAvailableReactionsRequest | src/telex/commands/clone.py | core.telegram.org/method/messages.setChatAvailableReactions | Mirror of ChannelFull.reactions_limit, tracked canonically on ChannelFull.reactions_limit. |

## ForumTopic fields

All `22` TL fields of `telethon.tl.types.ForumTopic` (`0xfcdad815`).

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-assigned topic root message id | src/telex/clone/topics.py, src/telex/clone/state.py | src/telex/clone/topics.py:create_topic | Destination assigns a new topic id mapped in CloneState.topic_map (except General topic id 1). |
| `date` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-assigned topic creation timestamp | src/telex/clone/topics.py | core.telegram.org/api/forum | Topic creation timestamp cannot be backdated. |
| `peer` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | destination forum peer | src/telex/clone/topics.py | src/telex/clone/topics.py:create_topic | Always points to the cloned destination forum megagroup. |
| `title` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.CreateForumTopicRequest, messages.EditForumTopicRequest | src/telex/clone/topics.py, src/telex/clone/sync.py | src/telex/clone/topics.py:create_topic, src/telex/clone/topics.py:edit_topic | Copied on topic creation, lazy ensure_topic discovery, and MessageActionTopicEdit. |
| `icon_color` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.CreateForumTopicRequest | src/telex/clone/topics.py, src/telex/clone/sync.py | core.telegram.org/api/forum, src/telex/clone/topics.py:ensure_topic | Copied from MessageActionTopicCreate and during lazy topic creation from GetForumTopicsByIDRequest. |
| `top_message` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed latest message id in topic | src/telex/clone/topics.py | core.telegram.org/api/forum | Automatically updated by Telegram as messages arrive. |
| `read_inbox_max_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer topic read watermark | src/telex/clone/topics.py | core.telegram.org/api/forum | Per-viewer read state. |
| `read_outbox_max_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer topic outbox read watermark | src/telex/clone/topics.py | core.telegram.org/api/forum | Per-viewer read state. |
| `unread_count` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer unread counter | src/telex/clone/topics.py | core.telegram.org/api/forum | Per-viewer unread counter. |
| `unread_mentions_count` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer unread mentions counter | src/telex/clone/topics.py | core.telegram.org/api/forum | Per-viewer unread counter. |
| `unread_reactions_count` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer unread reactions counter | src/telex/clone/topics.py | core.telegram.org/api/forum | Per-viewer unread counter. |
| `unread_poll_votes_count` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | viewer unread poll votes counter | src/telex/clone/topics.py | telethon.tl.types.ForumTopic.unread_poll_votes_count | Per-viewer unread poll votes counter. |
| `from_id` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-assigned topic creator peer | src/telex/clone/topics.py | core.telegram.org/api/forum | Destination topics are always created by the cloning account. |
| `notify_settings` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | account.UpdateNotifySettingsRequest | src/telex/clone/ergonomics.py | core.telegram.org/api/forum | Per-viewer topic notification setting. |
| `my` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer topic ownership flag | src/telex/clone/topics.py | core.telegram.org/api/forum | Always True for the cloning account on destination. |
| `closed` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.EditForumTopicRequest | src/telex/clone/topics.py | tests/test_clone_topics.py | With --posts-first reconcile mapped topics after backfill, including closed state and General visibility. Use --pins for pin order. Preserve manual pins. Copy title_missing at topic creation. |
| `pinned` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.UpdatePinnedForumTopicRequest, messages.ReorderPinnedForumTopicsRequest | src/telex/clone/topics.py | tests/test_clone_topics.py | With --posts-first reconcile mapped topics after backfill, including closed state and General visibility. Use --pins for pin order. Preserve manual pins. Copy title_missing at topic creation. |
| `short` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | TL short-constructor transport flag | src/telex/clone/topics.py | core.telegram.org/api/forum | Transport hint indicating omitted topic metadata fields. |
| `hidden` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.EditForumTopicRequest | src/telex/clone/topics.py | tests/test_clone_topics.py | With --posts-first reconcile mapped topics after backfill, including closed state and General visibility. Use --pins for pin order. Preserve manual pins. Copy title_missing at topic creation. |
| `title_missing` | `native` | `partial` | `inferred` | `code+tl` | `-` | messages.CreateForumTopicRequest | src/telex/clone/topics.py | tests/test_clone_topics.py | With --posts-first reconcile mapped topics after backfill, including closed state and General visibility. Use --pins for pin order. Preserve manual pins. Copy title_missing at topic creation. |
| `icon_emoji_id` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.CreateForumTopicRequest, messages.EditForumTopicRequest | src/telex/clone/topics.py, src/telex/clone/sync.py | core.telegram.org/api/forum, src/telex/clone/topics.py:ensure_topic | Non-Premium accounts can use default topic icons and Premium accounts can use any custom emoji. Copied from MessageActionTopicCreate and MessageActionTopicEdit with refusal fallback, also copied by topics.ensure_topic. |
| `draft` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer local draft state | src/telex/clone/topics.py | core.telegram.org/api/forum | Per-viewer unsent draft message. |

## Message fields

All `49` TL fields serialized by `telethon.tl.types.Message` (`0x7600b9d3`).
Telethon patches `types.Message.__init__` with its `custom.Message` mixin, adding two `MessageService`-only parameters (`action`, `reactions_are_possible`).
Service messages (`types.MessageService`, `0x7a800e0a`, `16` TL fields) carry `action: TypeMessageAction`, classified exhaustively across all `72` constructors below.

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-assigned sequential message id | src/telex/clone/statedb.py | src/telex/clone/statedb.py | Destination assigns sequential ids mapped in SQLite id_map. |
| `peer_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | destination peer replaces source peer | src/telex/clone/send.py | src/telex/clone/send.py | Always the destination channel or discussion group. |
| `date` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-assigned send timestamp | src/telex/clone/send.py | core.telegram.org/method/messages.sendMessage, core.telegram.org/method/messages.initHistoryImport | Original send timestamp cannot be spoofed on SendMessage, SendMedia, or ForwardMessages. messages.initHistoryImport only supports foreign-app export formats into eligible chats. |
| `message` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.SendMessageRequest, messages.SendMediaRequest | src/telex/clone/send.py | src/telex/clone/send.py:_send, src/telex/clone/send.py:split_caption | Preserved verbatim with UTF-16 boundary splitting into CaptionRest messages when text or caption exceeds account limits. |
| `out` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | viewer direction flag | src/telex/clone/attribution.py | src/telex/clone/attribution.py:author_of | Read from source for dialog author attribution, always outgoing in destination. |
| `mentioned` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer mention badge flag | src/telex/clone/sync.py | core.telegram.org/constructor/message | Per-viewer notification state. |
| `media_unread` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer played-media badge flag | src/telex/clone/sync.py | core.telegram.org/constructor/message | Per-viewer state. |
| `silent` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.SendMessageRequest, messages.SendMediaRequest, messages.SendMultiMediaRequest, messages.ForwardMessagesRequest | src/telex/clone/send.py | tests/test_clone_send_fidelity.py | Split forward batches by silent flag. Preserve silent on forwards, standalone sends, albums, snapshots and continuations. Verify checks the copied flag. |
| `post` | `native` | `preserved` | `proven` | `code+tl` | `-` | broadcast channel post flag | src/telex/clone/send.py | src/telex/clone/send.py | Automatically True on broadcast destinations and False on forum and discussion megagroups. |
| `from_scheduled` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server historical delivery flag | src/telex/clone/sync.py | core.telegram.org/constructor/message | Cannot be set retroactively on regular sends. |
| `legacy` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | deprecated Telegram flag | src/telex/clone/sync.py | core.telegram.org/constructor/message | Legacy client compatibility flag. |
| `edit_hide` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-controlled silent edit flag | src/telex/clone/cdc.py | core.telegram.org/constructor/message | Cannot be set by client sends. |
| `pinned` | `native` | `partial` | `proven` | `code+tl` | `-` | messages.UpdatePinnedMessageRequest | src/telex/clone/pin.py | tests/test_clone_pin.py | With --pins mirror mapped pins for posts and linked discussions, including auto-forward anchors. Preserve manual pins. |
| `noforwards` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.SendMessageRequest (bot-only flag) | src/telex/clone/transport.py | core.telegram.org/method/messages.sendMessage, src/telex/clone/transport.py:decide | Per-message noforwards is documented as bot-only on Send* requests. Read from source to force reupload. |
| `invert_media` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.SendMessageRequest, messages.SendMediaRequest, messages.SendMultiMediaRequest | src/telex/clone/send.py, src/telex/clone/verify.py | src/telex/clone/send.py:_send, src/telex/clone/verify.py | Forwarded explicitly on text, media, and album sends and audited by clone verify. |
| `offline` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | local client offline queue flag | src/telex/clone/sync.py | telethon.tl.types.Message.offline | Transient client-local state. |
| `video_processing_pending` | `viewer_state` | `not_applicable` | `proven` | `code+tl` | `-` | transient server transcoding flag | src/telex/clone/cdc.py, src/telex/clone/sync.py | src/telex/clone/cdc.py:is_video_processing, src/telex/clone/sync.py:run_posts_window | sync.py defers cloning batches with video_processing_pending=True until transcoding completes. |
| `paid_suggested_post_stars` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-assigned Stars payment flag | src/telex/clone/sync.py | telethon.tl.types.Message.paid_suggested_post_stars | Escrow payment state cannot be forged. |
| `paid_suggested_post_ton` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-assigned TON payment flag | src/telex/clone/sync.py | telethon.tl.types.Message.paid_suggested_post_ton | Escrow payment state cannot be forged. |
| `from_id` | `conditional` | `snapshot` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest | src/telex/clone/attribution.py, src/telex/clone/send.py | src/telex/clone/attribution.py:author_of, src/telex/clone/send.py:drops_author | Preserved as fwd_from on unprotected forwards with drop_author=False. Telegram forbids spoofing from_id on new sends, so reuploads render an author prefix with optional mention. |
| `from_boosts_applied` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed sender boost badge | src/telex/clone/sync.py | core.telegram.org/api/boost | Cannot be set by sender. |
| `from_rank` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-computed sender admin rank badge | src/telex/clone/sync.py | telethon.tl.types.Message.from_rank | Tied to source group admin titles and cannot be set per message. |
| `saved_peer_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | Saved Messages sub-dialog peer | src/telex/clone/sync.py | core.telegram.org/constructor/message | Only used inside Saved Messages. |
| `fwd_from` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest | src/telex/clone/send.py, src/telex/clone/reforward.py, src/telex/clone/attribution.py | src/telex/clone/reforward.py:locate, src/telex/clone/attribution.py:forwarded_author_of | Native on unprotected forwards and proven discussion re-forwards. Protected reuploads render a truthful text attribution prefix because Telegram forbids forging fwd_from headers. |
| `via_bot_id` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.SendInlineBotResultRequest | src/telex/clone/sync.py | core.telegram.org/method/messages.sendInlineBotResult | Preserved only on unprotected forwards. Inline bot query_id is ephemeral and cannot be reconstructed on reupload. |
| `via_business_bot_id` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-assigned Telegram Business bot id | src/telex/clone/sync.py | core.telegram.org/api/business | Set only by connected Business bots. |
| `guestchat_via_from` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-assigned guest chat relay metadata | src/telex/clone/sync.py | telethon.tl.types.Message.guestchat_via_from | Cannot be set on user sends. |
| `reply_to` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputReplyToMessage, InputReplyToStory, messages.ForwardMessagesRequest | src/telex/clone/replies.py, src/telex/clone/quotes.py, src/telex/clone/quote_fallback.py | src/telex/clone/replies.py:_classify_header, src/telex/clone/quotes.py:resolve | Classified exhaustively per field in the MessageReplyHeader and MessageReplyStoryHeader tables below. |
| `media` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputMedia* | src/telex/clone/fidelity.py, src/telex/clone/reupload.py, src/telex/clone/snapshot.py | src/telex/clone/fidelity.py:MEDIA_POLICY | Classified exhaustively per constructor and field in the MessageMedia tables below. |
| `reply_markup` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.SendMessageRequest (bot-only), messages.ForwardMessagesRequest | src/telex/clone/fidelity.py, src/telex/clone/sync.py, src/telex/clone/verify.py | core.telegram.org/method/messages.sendMessage, src/telex/clone/fidelity.py:dropped_buttons | Bot-only on SendMessage and SendMedia, absent on InputSingleMedia, preserved only on unprotected forwards. Non-forward drops are reported in markup_dropped. Classified per constructor below. |
| `entities` | `conditional` | `partial` | `proven` | `code+tl` | `-` | MessageEntity*, InputMessageEntityMentionName | src/telex/clone/fidelity.py, src/telex/clone/send.py | src/telex/clone/fidelity.py:ENTITY_POLICY, src/telex/clone/send.py:_prepare_entities | Classified exhaustively per constructor in the MessageEntity table below. |
| `views` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed view counter | src/telex/clone/sync.py | core.telegram.org/constructor/message | Cannot be set by users. |
| `forwards` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed forward counter | src/telex/clone/sync.py | core.telegram.org/constructor/message | Cannot be set by users. |
| `replies` | `conditional` | `partial` | `proven` | `code+tl` | `-` | channels.SetDiscussionGroupRequest | src/telex/clone/comments.py, src/telex/clone/discussion.py | src/telex/clone/comments.py:sync_phase | Counter and recent_repliers cannot be spoofed, while actual comment threads are replicated when the linked discussion group is readable. |
| `edit_date` | `protocol_impossible` | `snapshot` | `proven` | `code+tl` | `-` | messages.EditMessageRequest | src/telex/clone/cdc.py | src/telex/clone/cdc.py:apply_edit | Original edit timestamp cannot be backdated. Live and PTS edits are preserved as edit-reply history, and poll edits refresh in place. |
| `post_author` | `conditional` | `snapshot` | `proven` | `code+tl` | `-` | channels.ToggleSignaturesRequest | src/telex/clone/attribution.py | src/telex/clone/attribution.py:author_of | Arbitrary post_author strings cannot be spoofed on send. attribution.author_of renders post_author in the prefix when from_id is absent. |
| `grouped_id` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.SendMultiMediaRequest, messages.ForwardMessagesRequest | src/telex/clone/batching.py, src/telex/clone/send.py | src/telex/clone/batching.py, src/telex/clone/send.py:_send | Album grouping is preserved on both forward and reupload paths. |
| `reactions` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.SendReactionRequest | src/telex/clone/sync.py | core.telegram.org/api/reactions | A single user account cannot reproduce other users' reaction counts or reactors. |
| `restriction_reason` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-enforced restriction metadata | src/telex/clone/sync.py | core.telegram.org/constructor/message | Assigned only by Telegram compliance systems. |
| `ttl_period` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | inherited from chat history TTL | src/telex/commands/clone.py | core.telegram.org/method/messages.setHistoryTTL | Intentionally not mirrored because auto-deletion would destroy archived messages. |
| `quick_reply_shortcut_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | Telegram Business quick-reply slot | src/telex/clone/sync.py | core.telegram.org/api/business | Account-private Business template reference. |
| `effect` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.SendMessageRequest, messages.SendMediaRequest, messages.SendMultiMediaRequest | src/telex/clone/send.py | core.telegram.org/api/effects, core.telegram.org/method/messages.sendMessage, src/telex/clone/send.py:_send_request | Telegram restricts effects to 1-on-1 private chats (EFFECT_CHAT_INVALID in groups and channels). On EFFECT_CHAT_INVALID the sender retries once without the effect using the same random IDs and records the fallback. |
| `factcheck` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | restricted independent fact-checker annotation | src/telex/clone/sync.py | core.telegram.org/constructor/message | Cannot be set by regular user accounts. |
| `report_delivery_until_date` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | server delivery-receipt tracking window | src/telex/clone/sync.py | telethon.tl.types.Message.report_delivery_until_date | Transient delivery-report metadata. |
| `paid_message_stars` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-recorded Stars fee paid by sender | src/telex/clone/sync.py | telethon.tl.types.Message.paid_message_stars | Real payment receipt metadata cannot be forged. |
| `suggested_post` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | monoforum suggested-post workflow state | src/telex/clone/sync.py | telethon.tl.types.Message.suggested_post | Approval and escrow workflow metadata cannot be duplicated. |
| `schedule_repeat_period` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | scheduled-message recurrence interval | src/telex/clone/sync.py | telethon.tl.types.Message.schedule_repeat_period | Only applies to pending scheduled messages, not delivered history. |
| `summary_from_language` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-generated AI summary language hint | src/telex/clone/sync.py | telethon.tl.types.Message.summary_from_language | Computed by Telegram servers. |
| `rich_message` | `conditional` | `partial` | `proven` | `code+tl` | `P1` | messages.ForwardMessagesRequest, messages.SendMessageRequest, messages.EditMessageRequest | src/telex/clone/send.py | tests/test_clone_rich_layout.py, tests/test_clone_rich_album.py | Forward eligible posts and albums. Verify the group, item order and each member before advancing. Use InputRichMessage for mapped replies, discussion anchors and reachable unprotected foreign parents. Read back blocks, attachments, parent, thread and quote. Protected content and albums requiring a remapped reply fail closed. |

## MessageReplyHeader fields

All `15` TL fields of `telethon.tl.types.MessageReplyHeader` (`0xddb5ab75`).

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `reply_to_scheduled` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | scheduled-queue reply flag | src/telex/clone/replies.py | core.telegram.org/constructor/messageReplyHeader, src/telex/clone/replies.py:_classify_header | Scheduled replies cannot reference delivered history and are flattened. |
| `forum_topic` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputReplyToMessage.top_msg_id | src/telex/clone/topics.py, src/telex/clone/replies.py | core.telegram.org/api/forum, src/telex/clone/topics.py:place | Preserved on forum destinations via topic_id_of and topics.place. |
| `quote` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputReplyToMessage.quote_text | src/telex/clone/quotes.py, src/telex/clone/quote_fallback.py | core.telegram.org/constructor/inputReplyToMessage, src/telex/clone/quotes.py:resolve | Derived automatically by Telegram when quote_text is sent. Quote degradation gaps are tracked on quote_entities, reply_from, and reply_media. |
| `reply_to_ephemeral` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | InputReplyToEphemeralMessage (ephemeral.SendMessageRequest only) | src/telex/clone/replies.py, src/telex/clone/verify.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessagesManager.cpp, tdlib/td:td/telegram/RepliedMessageInfo.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/data/components/ephemeral_messages.cpp, src/telex/clone/replies.py:_classify_header | TDLib and TDesktop prove ephemeral messages (EphemeralMessage) are transient session-scoped bot exchanges delivered only via UpdateNewEphemeralMessage and never stored in server history returned by messages.GetHistoryRequest. InputReplyToEphemeralMessage is used only inside ephemeral.SendMessageRequest targeting a bot (and exposed as bot-only in td_api), never on regular history sends. replies.py and verify.py already flatten it defensively. |
| `reply_to_msg_id` | `conditional` | `preserved` | `proven` | `code+tl` | `-` | InputReplyToMessage.reply_to_msg_id | src/telex/clone/replies.py, src/telex/clone/quotes.py | src/telex/clone/replies.py:input_reply, src/telex/clone/quotes.py:resolve | Remapped for in-leg, cross-leg, and reachable foreign-peer replies, with fallback when parent is deleted or unreachable. |
| `reply_to_peer_id` | `conditional` | `preserved` | `proven` | `code+tl` | `-` | InputReplyToMessage.reply_to_peer_id | src/telex/clone/quotes.py, src/telex/clone/quote_fallback.py | core.telegram.org/constructor/inputReplyToMessage, src/telex/clone/quotes.py:_foreign_native | Remapped for cross-leg replies and preserved natively for reachable foreign peers, with blockquote fallback when unreachable or rejected. |
| `reply_from` | `snapshot_only` | `partial` | `proven` | `code+tl` | `-` | server-populated foreign reply attribution | src/telex/clone/quote_fallback.py | tests/test_cli_clone_sync_copy.py | Use embedded author names when the quoted peer is unavailable. A fallback prefix is not a native foreign reply. |
| `reply_media` | `conditional` | `partial` | `proven` | `code+tl` | `P2` | server-populated foreign reply media preview | src/telex/clone/quotes.py | tests/test_clone_preview_delivery.py | Forward eligible detached photo and document previews with readback. A changed preview blocks progress. Threaded replies that require a different parent cannot attach an arbitrary preview. Report the loss and leave embedded bytes unchecked. |
| `reply_to_top_id` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputReplyToMessage.top_msg_id | src/telex/clone/quotes.py, src/telex/clone/topics.py | src/telex/clone/quotes.py:_place_thread, src/telex/clone/topics.py:place | Remapped to destination discussion anchor or forum topic id. |
| `quote_text` | `conditional` | `preserved` | `proven` | `code+tl` | `-` | InputReplyToMessage.quote_text | src/telex/clone/replies.py, src/telex/clone/quotes.py, src/telex/clone/quote_fallback.py | src/telex/clone/replies.py:input_reply, src/telex/clone/quote_fallback.py:drop_stale_quote | Preserved natively on in-leg, cross-leg, and reachable foreign quotes, stripped cleanly on QUOTE_TEXT_INVALID after parent edits, and rendered as a blockquote on unreachable fallback. |
| `quote_entities` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputReplyToMessage.quote_entities | src/telex/clone/send.py | tests/test_cli_clone_sync_comments.py | Normalize native quote entities and rebase fallback spans using UTF-16. Verify fallback styling independently. |
| `quote_offset` | `conditional` | `preserved` | `proven` | `code+tl` | `-` | InputReplyToMessage.quote_offset | src/telex/clone/replies.py, src/telex/clone/quotes.py | src/telex/clone/replies.py:input_reply | Preserved on native quote replies. |
| `todo_item_id` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputReplyToMessage.todo_item_id | src/telex/clone/replies.py | core.telegram.org/api/todo, src/telex/clone/replies.py:_classify_header | Mapped snapshots retain the parent reply. The selector is reported as a degradation. Native external targets retain the selector. |
| `poll_option` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputReplyToMessage.poll_option | src/telex/clone/replies.py | core.telegram.org/constructor/inputReplyToMessage, src/telex/clone/replies.py:_classify_header | Mapped snapshots retain the parent reply. The selector is reported as a degradation. Native external targets retain the selector. |
| `quote_rich` | `conditional` | `preserved` | `proven` | `code+tl` | `-` | InputReplyToMessage.quote_rich | src/telex/clone/replies.py, src/telex/clone/quotes.py, src/telex/clone/quote_fallback.py, src/telex/clone/verify.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageQuote.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/data/data_histories.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/history/history_item_components.cpp, src/telex/clone/replies.py:_validate_parent_and_quote | TDLib and TDesktop prove regular user clients send InputReplyToMessage.quote_rich (up to 32 allowed inline RichText items, mutually exclusive with quote_text because Telegram rejects flat copies of rich quotes) when replying to a RichMessage post. replies.py validates mutual exclusivity and quote_offset without quote_text, quotes.py forwards quote_rich, quote_fallback.py renders rich excerpts and strips stale quote_rich on QUOTE_ errors, and verify.py checks read-back equality. Live server acceptance against a cloned RichMessage remains unverified. |

## MessageReplyStoryHeader fields

All `2` TL fields of `telethon.tl.types.MessageReplyStoryHeader` (`0x0e5af939`).

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `peer` | `protocol_impossible` | `dropped_reported` | `proven` | `docs+tl` | `-` | InputReplyToStory | src/telex/clone/verify.py | core.telegram.org/api/stories#replying-to-stories | Telegram requires the destination to be the story author. A separate clone cannot reproduce this reply. Verify reports the original peer and story ID without contacting the author. |
| `story_id` | `protocol_impossible` | `dropped_reported` | `proven` | `docs+tl` | `-` | InputReplyToStory | src/telex/clone/verify.py | core.telegram.org/api/stories#replying-to-stories | Telegram requires the destination to be the story author. A separate clone cannot reproduce this reply. Verify reports the original peer and story ID without contacting the author. |

## MessageMedia constructors

All `20` constructors in `telethon.tl.types.TypeMessageMedia`, cross-checked against `src/telex/clone/fidelity.py:MEDIA_POLICY`.
Constructor priority reflects the highest priority across the constructor and its fields.

| Constructor | TL id | TL fields | telex policy | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `MessageMediaEmpty` | `0x3ded6320` | (none) | `empty` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.SendMessageRequest | src/telex/clone/fidelity.py:MEDIA_POLICY | Treated as plain text message and never skipped. |
| `MessageMediaPhoto` | `0xe216eb63` | `spoiler`, `live_photo`, `photo`, `ttl_seconds`, `video` | `native_upload` | `native` | `partial` | `proven` | `code+tl` | `-` | InputMediaUploadedPhoto, InputMediaPhoto | core.telegram.org/constructor/inputMediaPhoto, src/telex/clone/reupload.py:uploaded_media | Preserves largest photo size and spoiler. TTL photos are skipped as MessageMediaPhotoTTL. Live Photo video and flag gaps are tracked on MessageMediaPhoto.video. |
| `MessageMediaGeo` | `0x56e0d474` | `geo` | `native_inline` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaGeoPoint | src/telex/clone/fidelity.py:inline_input_media | Copies lat, long, and accuracy_radius without file transfer. GeoPointEmpty is skipped and reported. |
| `MessageMediaContact` | `0x70322949` | `phone_number`, `first_name`, `last_name`, `vcard`, `user_id` | `native_inline` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaContact | src/telex/clone/fidelity.py:inline_input_media | Copies phone_number, first_name, last_name, and vcard. Telegram resolves user_id from phone_number. |
| `MessageMediaUnsupported` | `0x9f84f49e` | (none) | `unsupported` | `protocol_impossible` | `dropped_reported` | `proven` | `code+tl` | `-` | opaque future-layer placeholder | src/telex/clone/fidelity.py:MEDIA_POLICY | Skipped and reported in skipped_unsupported. |
| `MessageMediaDocument` | `0x52d8ccd9` | `nopremium`, `spoiler`, `video`, `round`, `voice`, `document`, `alt_documents`, `video_cover`, `video_timestamp`, `ttl_seconds` | `native_upload` | `native` | `partial` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument, InputMediaDocument | src/telex/clone/reupload.py:uploaded_media, src/telex/clone/send.py:_input_media_from | Preserves bytes, mime_type, attributes, still thumb, spoiler, nosound_video, video_cover, and video_timestamp within 2 GB and 4 GB account limits. Sticker-pack reupload loss is tracked under DocumentAttributeSticker. |
| `MessageMediaWebPage` | `0xddf10c3b` | `webpage`, `force_large_media`, `force_small_media`, `manual`, `safe` | `native_webpage` | `native` | `partial` | `proven` | `code+tl` | `-` | InputMediaWebPage, messages.SendMessageRequest | src/telex/clone/fidelity.py:inline_input_media | Uses InputMediaWebPage for manual previews and explicit sizes. Preview content is re-fetched live by Telegram. |
| `MessageMediaVenue` | `0x2ec0533f` | `geo`, `title`, `address`, `provider`, `venue_id`, `venue_type` | `native_inline` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaVenue | src/telex/clone/fidelity.py:inline_input_media | Copies geo, accuracy_radius, title, address, provider, venue_id, and venue_type. |
| `MessageMediaGame` | `0xfdb19008` | `game` | `snapshot` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Eligible broadcasts retry once with attribution on explicit copy refusal. Readback checks identity and available content. References alone cannot certify story details. A labeled snapshot preserves visible metadata only. Server parity is unverified. |
| `MessageMediaInvoice` | `0xf6a548d3` | `title`, `description`, `currency`, `total_amount`, `start_param`, `shipping_address_requested`, `test`, `photo`, `receipt_msg_id`, `extended_media` | `snapshot` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaGeoLive` | `0xb940c666` | `geo`, `period`, `heading`, `proximity_notification_radius` | `native_inline` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputMediaGeoLive, InputMediaGeoPoint | tests/test_clone_special_media_fidelity.py | Preserve the static map location on reconstruction. Report lost live metadata. Do not start a new live location session. |
| `MessageMediaPoll` | `0x773f4e66` | `poll`, `results`, `attached_media` | `snapshot` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaDice` | `0x08cbec07` | `value`, `emoticon`, `game_outcome` | `native_inline` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputMediaDice, messages.ForwardMessagesRequest | src/telex/clone/fidelity.py:inline_input_media | Unprotected forwards keep rolled value. Reuploads send InputMediaDice(emoticon), which rolls a new server-generated value because Telegram forbids setting dice outcomes. |
| `MessageMediaStory` | `0x68cb6283` | `peer`, `id`, `via_mention`, `story` | `snapshot` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaGiveaway` | `0xaa073beb` | `channels`, `quantity`, `until_date`, `only_new_subscribers`, `winners_are_visible`, `countries_iso2`, `prize_description`, `months`, `stars` | `snapshot` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaGiveawayResults` | `0xceaa3ea1` | `channel_id`, `launch_msg_id`, `winners_count`, `unclaimed_count`, `winners`, `until_date`, `only_new_subscribers`, `refunded`, `additional_peers_count`, `months`, `stars`, `prize_description` | `snapshot` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaPaidMedia` | `0xa8852491` | `stars_amount`, `extended_media` | `snapshot` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaToDo` | `0x8a53b014` | `todo`, `completions` | `snapshot` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaVideoStream` | `0xca5cab89` | `call`, `rtmp_stream` | `snapshot` | `conditional` | `partial` | `inferred` | `tl_only` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Attempt native forward with readback when permitted. A labeled snapshot preserves only visible metadata on refusal or when a mapped reply is required. Server parity is unverified. |
| `MessageMediaWidget` | `0x2238f214` | `width`, `height`, `payload`, `is_copy`, `can_query`, `background_query`, `public_data`, `public_data_hash`, `chat_data`, `widget_id` | `snapshot` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | tests/test_clone_interactive_forward.py | Forward with attribution and verify public state and payload digest. Private state and query capability are not guaranteed. The snapshot excludes payloads. |

## MessageMedia field inventory

All `94` TL fields across the `20` `MessageMedia*` constructors.

| Field | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | telex reference | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|
| `MessageMediaPhoto.spoiler` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedPhoto.spoiler, InputMediaPhoto.spoiler | src/telex/clone/reupload.py, src/telex/clone/send.py | src/telex/clone/reupload.py:uploaded_media | Preserved on single reuploads, by-reference sends, and albums. |
| `MessageMediaPhoto.live_photo` | `native` | `partial` | `proven` | `code+tl` | `-` | InputMediaUploadedPhoto.live_photo, InputMediaPhoto.live_photo | src/telex/clone/reupload.py, src/telex/clone/send.py | core.telegram.org/constructor/inputMediaPhoto, core.telegram.org/constructor/inputMediaUploadedPhoto | Validated with the paired video. Live server validation is tracked canonically on MessageMediaPhoto.video. |
| `MessageMediaPhoto.photo` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedPhoto.file, InputMediaPhoto.id | src/telex/clone/reupload.py | src/telex/clone/reupload.py:download_for_reupload | Downloaded at largest PhotoSize and uploaded as JPEG. |
| `MessageMediaPhoto.ttl_seconds` | `conditional` | `dropped_reported` | `proven` | `code+tl` | `-` | InputMediaUploadedPhoto.ttl_seconds (one-to-one only) | src/telex/clone/fidelity.py | core.telegram.org/constructor/inputMediaUploadedPhoto, src/telex/clone/fidelity.py:unsupported_kind | Skipped as MessageMediaPhotoTTL because self-destructing photos are restricted to private chats and incompatible with permanent archives. |
| `MessageMediaPhoto.video` | `native` | `partial` | `proven` | `code+tl` | `-` | InputMediaPhoto.video, InputMediaUploadedPhoto.video (InputDocument) | src/telex/clone/reupload.py | tests/test_clone_live_photo.py | Transfer motion and still together, including reference refresh and album registration. Reject incomplete pairs. Tested on local TL wire only. |
| `MessageMediaGeo.geo` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaGeoPoint.geo_point | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copies lat, long, and accuracy_radius. |
| `MessageMediaContact.phone_number` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaContact.phone_number | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaContact.first_name` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaContact.first_name | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaContact.last_name` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaContact.last_name | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaContact.vcard` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaContact.vcard | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaContact.user_id` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-resolved from phone_number | src/telex/clone/fidelity.py | telethon.tl.types.InputMediaContact | InputMediaContact has no user_id field. Telegram populates it automatically when phone_number matches an account. |
| `MessageMediaDocument.nopremium` | `viewer_state` | `not_applicable` | `inferred` | `tl_only` | `-` | viewer tier hint | src/telex/clone/reupload.py | telethon.tl.types.MessageMediaDocument.nopremium | Server flag reflecting viewer Premium status. |
| `MessageMediaDocument.spoiler` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.spoiler, InputMediaDocument.spoiler | src/telex/clone/reupload.py, src/telex/clone/send.py | src/telex/clone/reupload.py:uploaded_media | Preserved on single reuploads, by-reference sends, and albums. |
| `MessageMediaDocument.video` | `native` | `preserved` | `proven` | `code+tl` | `-` | DocumentAttributeVideo, InputMediaUploadedDocument.nosound_video | src/telex/clone/reupload.py | src/telex/clone/reupload.py:uploaded_media | Preserved through document attributes and nosound_video. |
| `MessageMediaDocument.round` | `native` | `preserved` | `proven` | `code+tl` | `-` | DocumentAttributeVideo(round_message=True) | src/telex/clone/reupload.py | src/telex/clone/reupload.py:uploaded_media | Preserved through copied document attributes. |
| `MessageMediaDocument.voice` | `native` | `preserved` | `proven` | `code+tl` | `-` | DocumentAttributeAudio(voice=True) | src/telex/clone/reupload.py | src/telex/clone/reupload.py:uploaded_media | Preserved through copied document attributes. |
| `MessageMediaDocument.document` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.file, InputMediaDocument.id | src/telex/clone/reupload.py, src/telex/clone/send.py | src/telex/clone/reupload.py:uploaded_media, src/telex/clone/send.py:reupload_batch | Copied by reference on unprotected sources or downloaded and reuploaded with still thumb and attributes within account file-size limits. |
| `MessageMediaDocument.alt_documents` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-generated adaptive bitrate streams | src/telex/clone/reupload.py | telethon.tl.types.MessageMediaDocument.alt_documents | Telegram generates HLS alternative bitrates server-side after video upload. |
| `MessageMediaDocument.video_cover` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.video_cover, InputMediaDocument.video_cover | src/telex/clone/reupload.py, src/telex/clone/send.py | src/telex/clone/reupload.py:uploaded_video_cover, src/telex/clone/send.py:_input_media_from | Reference sends and albums retain the cover. Uploads register a separate photo via UploadMediaRequest and fall back without cover on refusal. |
| `MessageMediaDocument.video_timestamp` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.video_timestamp, InputMediaDocument.video_timestamp | src/telex/clone/reupload.py, src/telex/clone/send.py | src/telex/clone/reupload.py:uploaded_media, src/telex/clone/send.py:_input_media_from | Reference sends, uploads, and album conversion carry the start time. Verification compares the resulting timestamp. |
| `MessageMediaDocument.ttl_seconds` | `conditional` | `dropped_reported` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.ttl_seconds (one-to-one only) | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:unsupported_kind | Skipped as MessageMediaDocumentTTL because self-destructing media is restricted to one-to-one chats and incompatible with archives. |
| `MessageMediaWebPage.webpage` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputMediaWebPage.url | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Telegram re-fetches live preview content from webpage.url. Rendering depends on live origin availability. |
| `MessageMediaWebPage.force_large_media` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaWebPage.force_large_media | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Passed through via fidelity.inline_input_media. |
| `MessageMediaWebPage.force_small_media` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaWebPage.force_small_media | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Passed through via fidelity.inline_input_media. |
| `MessageMediaWebPage.manual` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaWebPage(url=..., optional=False) | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Preserves manual preview selection even without size flags. |
| `MessageMediaWebPage.safe` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-computed safe preview flag | src/telex/clone/fidelity.py | telethon.tl.types.MessageMediaWebPage.safe | Set by Telegram link-preview servers. |
| `MessageMediaVenue.geo` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaVenue.geo_point | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim with accuracy_radius. |
| `MessageMediaVenue.title` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaVenue.title | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaVenue.address` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaVenue.address | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaVenue.provider` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaVenue.provider | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaVenue.venue_id` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaVenue.venue_id | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaVenue.venue_type` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaVenue.venue_type | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaGame.game` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.title` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.description` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.currency` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.total_amount` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.start_param` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | bot payment deep-link token | src/telex/clone/fidelity.py | core.telegram.org/constructor/inputMediaInvoice | Bound to the originating payment bot. |
| `MessageMediaInvoice.shipping_address_requested` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.test` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.photo` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaInvoice.receipt_msg_id` | `viewer_state` | `not_applicable` | `proven` | `docs+tl` | `-` | viewer payment receipt link | src/telex/clone/fidelity.py | core.telegram.org/constructor/messageMediaInvoice | Per-viewer purchase receipt reference. |
| `MessageMediaInvoice.extended_media` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGeoLive.geo` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaGeoPoint.geo_point | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Last known coordinates preserved as static geo pin. |
| `MessageMediaGeoLive.period` | `conditional` | `dropped_reported` | `proven` | `code+tl` | `-` | InputMediaGeoLive.period | src/telex/clone/fidelity.py | core.telegram.org/constructor/inputMediaGeoLive | Reported as dropped metadata on static location fallback. |
| `MessageMediaGeoLive.heading` | `conditional` | `dropped_reported` | `proven` | `code+tl` | `-` | InputMediaGeoLive.heading | src/telex/clone/fidelity.py | core.telegram.org/constructor/inputMediaGeoLive | Reported as dropped metadata on static location fallback. |
| `MessageMediaGeoLive.proximity_notification_radius` | `conditional` | `dropped_reported` | `proven` | `code+tl` | `-` | InputMediaGeoLive.proximity_notification_radius | src/telex/clone/fidelity.py | core.telegram.org/constructor/inputMediaGeoLive | Reported as dropped metadata on static location fallback. |
| `MessageMediaPoll.poll` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaPoll.results` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaPoll.attached_media` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaDice.value` | `conditional` | `partial` | `proven` | `code+tl` | `-` | server-rolled on InputMediaDice, preserved on ForwardMessagesRequest | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Reupload rolls a fresh server value. Original roll cannot be set. |
| `MessageMediaDice.emoticon` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaDice.emoticon | src/telex/clone/fidelity.py | src/telex/clone/fidelity.py:inline_input_media | Copied verbatim. |
| `MessageMediaDice.game_outcome` | `protocol_impossible` | `not_applicable` | `inferred` | `tl_only` | `-` | server-computed stake dice outcome | src/telex/clone/fidelity.py | telethon.tl.types.MessageMediaDice.game_outcome | Cryptographic server outcome cannot be forged. |
| `MessageMediaStory.peer` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaStory.id` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaStory.via_mention` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/journal.py, src/telex/clone/verify.py | tests/test_clone_interactive_forward.py | Delivery, recovery and verification compare the mention flag even when only the story reference is available. Server preservation remains unverified. |
| `MessageMediaStory.story` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.channels` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.quantity` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.until_date` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.only_new_subscribers` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.winners_are_visible` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.countries_iso2` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.prize_description` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.months` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveaway.stars` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.channel_id` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.launch_msg_id` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.winners_count` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.unclaimed_count` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.winners` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.until_date` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.only_new_subscribers` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.refunded` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.additional_peers_count` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.months` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.stars` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaGiveawayResults.prize_description` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaPaidMedia.stars_amount` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaPaidMedia.extended_media` | `conditional` | `partial` | `proven` | `code+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaToDo.todo` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaToDo.completions` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaVideoStream.call` | `conditional` | `partial` | `inferred` | `tl_only` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaVideoStream.rtmp_stream` | `conditional` | `partial` | `inferred` | `tl_only` | `-` | messages.ForwardMessagesRequest or labeled snapshot | src/telex/clone/send.py, src/telex/clone/snapshot.py | tests/test_clone_interactive_forward.py | Covered by the native forwarding attempt. The fallback is a textual representation only. See the constructor and CLI tests for losses. |
| `MessageMediaWidget.width` | `conditional` | `snapshot` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest (drop_author=False), InputMediaWidget (bot-only) | src/telex/clone/snapshot.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Widget width in CSS pixels (0 means full bubble width). Included in snapshot text and preserved on unprotected ForwardMessagesRequest(drop_author=False). Tracked at constructor level on MessageMediaWidget. |
| `MessageMediaWidget.height` | `conditional` | `snapshot` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest (drop_author=False), InputMediaWidget (bot-only) | src/telex/clone/snapshot.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Widget height in CSS pixels (0 means auto height). Included in snapshot text and preserved on unprotected ForwardMessagesRequest(drop_author=False). Tracked at constructor level on MessageMediaWidget. |
| `MessageMediaWidget.payload` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest (drop_author=False), InputMediaWidget.html (bot-only) | src/telex/clone/fidelity.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Zlib-compressed HTML widget code (up to 32768 bytes uncompressed, 4096 bytes compressed). Preserved on unprotected ForwardMessagesRequest(drop_author=False). Tracked at constructor level on MessageMediaWidget. |
| `MessageMediaWidget.is_copy` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-managed widget copy flag | src/telex/clone/fidelity.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Server-managed flag forced to True on every forwarded widget copy. |
| `MessageMediaWidget.can_query` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | InputMediaWidget.allow_queries (bot-only) | src/telex/clone/fidelity.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Bot-query capability forced to False on forwarded widget copies and settable only by bots on InputMediaWidget. |
| `MessageMediaWidget.background_query` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-managed widget query flag | src/telex/clone/fidelity.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Server-managed background-query flag forced to False on forwarded widget copies. |
| `MessageMediaWidget.public_data` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest (drop_author=False), InputMediaWidget.public_data (bot-only) | src/telex/clone/fidelity.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Shared widget data preserved in forwards of the message. Tracked at constructor level on MessageMediaWidget. |
| `MessageMediaWidget.public_data_hash` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-computed widget state hash | src/telex/clone/fidelity.py | tdlib/td:td/telegram/MessageContent.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/tgw/tgw_media.cpp | Server-computed hash of public_data carried alongside forwarded public_data. |
| `MessageMediaWidget.chat_data` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | messages.EditMessageWidgetDataRequest (bot-only) | src/telex/clone/fidelity.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Per-chat widget state explicitly cleared on forward and editable only by the originating bot. |
| `MessageMediaWidget.widget_id` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest (drop_author=False), InputMediaWidgetId (bot-only) | src/telex/clone/fidelity.py | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp | Shared widget identifier preserved on unprotected ForwardMessagesRequest(drop_author=False). InputMediaWidgetId is bot-only. Tracked at constructor level on MessageMediaWidget. |

## DocumentAttribute constructors

All `8` constructors in `telethon.tl.types.TypeDocumentAttribute` carried inside `Document.attributes`.

| Constructor | TL id | TL fields | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|---|
| `DocumentAttributeImageSize` | `0x6c37c15c` | `w`, `h` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.attributes | src/telex/clone/reupload.py:uploaded_media | Copied verbatim in document attributes on reupload and preserved on reference sends. |
| `DocumentAttributeAnimated` | `0x11b58939` | (none) | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.attributes | src/telex/clone/reupload.py:_plain_video | Preserved verbatim and used to distinguish GIFs from plain videos. |
| `DocumentAttributeSticker` | `0x6319d612` | `alt`, `stickerset`, `mask`, `mask_coords` | `conditional` | `partial` | `inferred` | `code+tl` | `-` | InputMediaDocument (by-reference), InputMediaUploadedDocument.attributes | tests/test_clone_send_fidelity.py | Native transfers retain the set. Fresh uploads detach the foreign set with a warning and retain alt, mask and coordinates. |
| `DocumentAttributeVideo` | `0x43c57c48` | `duration`, `w`, `h`, `round_message`, `supports_streaming`, `nosound`, `preload_prefix_size`, `video_start_ts`, `video_codec` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.attributes | src/telex/clone/reupload.py:uploaded_media | Preserves duration, dimensions, round_message, supports_streaming, nosound, video_start_ts, and video_codec. |
| `DocumentAttributeAudio` | `0x9852f9c6` | `duration`, `voice`, `title`, `performer`, `waveform` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.attributes | src/telex/clone/reupload.py:uploaded_media | Preserves duration, voice flag, title, performer, and waveform. |
| `DocumentAttributeFilename` | `0x15590068` | `file_name` | `native` | `preserved` | `proven` | `code+tl` | `-` | InputMediaUploadedDocument.attributes | src/telex/clone/reupload.py:uploaded_media | Preserved verbatim across reupload and reference sends. |
| `DocumentAttributeHasStickers` | `0x9801d2f7` | (none) | `conditional` | `partial` | `inferred` | `code+tl` | `-` | InputMediaUploadedDocument.stickers, InputMediaUploadedPhoto.stickers | telethon.tl.types.InputMediaUploadedDocument.stickers, src/telex/clone/reupload.py:uploaded_media | Preserved on forwards and reference sends. Attached mask stickers are not fetched via messages.getAttachedStickers on protected reuploads. |
| `DocumentAttributeCustomEmoji` | `0xfd149899` | `alt`, `stickerset`, `free`, `text_color` | `conditional` | `partial` | `proven` | `code+tl` | `-` | MessageEntityCustomEmoji, InputMediaDocument | core.telegram.org/api/custom-emoji, src/telex/clone/send.py:_unavailable_emoji | Inspected by send.py to verify stickerset availability on DOCUMENT_INVALID fallback. Non-Premium warning gap is tracked on MessageEntityCustomEmoji. |

## MessageEntity constructors

All `26` constructors in `telethon.tl.types.TypeMessageEntity` (25 `MessageEntity*` constructors checked by `src/telex/clone/fidelity.py:ENTITY_POLICY` plus input-only `InputMessageEntityMentionName`).

| Constructor | TL id | TL fields | telex policy | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `MessageEntityUnknown` | `0xbb92ba95` | `offset`, `length` | `server_only` | `protocol_impossible` | `dropped_reported` | `proven` | `code+tl` | `-` | stripped on send | src/telex/clone/fidelity.py:ENTITY_POLICY, src/telex/clone/send.py:_prepare_entities | Classified SERVER_ONLY and stripped in _prepare_entities. |
| `MessageEntityMention` | `0xfa04579d` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | core.telegram.org/api/entities, src/telex/clone/fidelity.py:ENTITY_POLICY | Passed natively and re-parsed from verbatim @username text. |
| `MessageEntityHashtag` | `0x6f635b0d` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | core.telegram.org/api/entities, src/telex/clone/fidelity.py:ENTITY_POLICY | Passed natively and re-parsed from verbatim #tag text. |
| `MessageEntityBotCommand` | `0x6cef8ac7` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | core.telegram.org/api/entities, src/telex/clone/fidelity.py:ENTITY_POLICY | Passed natively and re-parsed from verbatim /command text. |
| `MessageEntityUrl` | `0x6ed02538` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | src/telex/clone/links.py:rewrite, src/telex/clone/sync.py:_sync_presentation | Passed natively and re-parsed from text. Internal link rewriting in links.py currently runs only on --posts-first broadcast syncs and skips default syncs, forums, and discussions. |
| `MessageEntityEmail` | `0x64e475c2` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | core.telegram.org/api/entities | Passed natively and re-parsed from verbatim email text. |
| `MessageEntityBold` | `0xbd610bc9` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityBold | core.telegram.org/api/entities, src/telex/clone/fidelity.py:ENTITY_POLICY | Passed natively with UTF-16 offset shifting. |
| `MessageEntityItalic` | `0x826f8b60` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityItalic | core.telegram.org/api/entities, src/telex/clone/fidelity.py:ENTITY_POLICY | Passed natively with UTF-16 offset shifting. |
| `MessageEntityCode` | `0x28a20571` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityCode | core.telegram.org/api/entities, src/telex/clone/fidelity.py:ENTITY_POLICY | Passed natively with UTF-16 offset shifting. |
| `MessageEntityPre` | `0x73924be0` | `offset`, `length`, `language` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityPre(language=...) | core.telegram.org/api/entities, src/telex/clone/fidelity.py:ENTITY_POLICY | Passed natively, preserving language attribute across offset shifts. |
| `MessageEntityTextUrl` | `0x76a6d327` | `offset`, `length`, `url` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityTextUrl(url=...) | src/telex/clone/links.py:rewrite, src/telex/clone/sync.py:_sync_presentation | Passed natively across offset shifts. Internal URL rewriting in links.py currently runs only on --posts-first broadcast syncs and skips default syncs, forums, and discussions. |
| `MessageEntityMentionName` | `0xdc7b1140` | `offset`, `length`, `user_id` | `convert_mention` | `conditional` | `partial` | `proven` | `code+tl` | `-` | InputMessageEntityMentionName(user_id=InputUser) | tests/test_clone_send_fidelity.py | Convert resolvable mentions, warn about missing peers and non-Premium emoji, and report missing formatting during verification. |
| `InputMessageEntityMentionName` | `0x208e68c9` | `offset`, `length`, `user_id` | `input_only` | `native` | `not_applicable` | `proven` | `code+tl` | `-` | InputMessageEntityMentionName (input-only counterpart) | src/telex/clone/send.py:_prepare_entities | Input-side TL constructor produced by _prepare_entities from MessageEntityMentionName. Never received in message history. |
| `MessageEntityPhone` | `0x9b69e34b` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | core.telegram.org/api/entities | Passed natively and re-parsed from verbatim phone number text. |
| `MessageEntityCashtag` | `0x4c4e743f` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | core.telegram.org/api/entities | Passed natively and re-parsed from verbatim $TAG text. |
| `MessageEntityUnderline` | `0x9c4e7e8b` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityUnderline | core.telegram.org/api/entities | Passed natively with UTF-16 offset shifting. |
| `MessageEntityStrike` | `0xbf0693d4` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityStrike | core.telegram.org/api/entities | Passed natively with UTF-16 offset shifting. |
| `MessageEntityBankCard` | `0x761e6af4` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | server auto-parsed from text | core.telegram.org/api/entities | Passed natively and re-parsed from verbatim card text. |
| `MessageEntitySpoiler` | `0x32ca960f` | `offset`, `length` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntitySpoiler | core.telegram.org/api/entities | Passed natively with UTF-16 offset shifting. |
| `MessageEntityCustomEmoji` | `0xc8cf05f8` | `offset`, `length`, `document_id` | `custom_emoji` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | MessageEntityCustomEmoji(document_id=...) (Premium or free attribute) | tests/test_clone_send_fidelity.py | Convert resolvable mentions, warn about missing peers and non-Premium emoji, and report missing formatting during verification. |
| `MessageEntityBlockquote` | `0xf1ccaaac` | `offset`, `length`, `collapsed` | `native` | `native` | `preserved` | `proven` | `code+tl` | `-` | MessageEntityBlockquote(collapsed=...) | core.telegram.org/api/entities | Passed natively, preserving collapsed (expandable quote) across copy and offset shifts. |
| `MessageEntityFormattedDate` | `0x904ac7c7` | `offset`, `length`, `date`, `relative`, `short_time`, `long_time`, `short_date`, `long_date`, `day_of_week` | `native` | `native` | `preserved` | `proven` | `docs+tl` | `-` | MessageEntityFormattedDate(date=..., relative=..., ...) | core.telegram.org/api/entities, core.telegram.org/method/messages.sendMessage | Passed natively with all date formatting flags intact within Telegram date range and UTF-16 length limits. |
| `MessageEntityDiffInsert` | `0x71777116` | `offset`, `length` | `server_only` | `protocol_impossible` | `dropped_reported` | `proven` | `docs+tl` | `-` | AI composer diff entity | core.telegram.org/api/entities | Documented as AI-composer only and unusable in normal messages. Classified SERVER_ONLY and stripped in _prepare_entities. |
| `MessageEntityDiffReplace` | `0xc6c1e5a7` | `offset`, `length`, `old_text` | `server_only` | `protocol_impossible` | `dropped_reported` | `proven` | `docs+tl` | `-` | AI composer diff entity | core.telegram.org/api/entities | Documented as AI-composer only and unusable in normal messages. Classified SERVER_ONLY and stripped in _prepare_entities. |
| `MessageEntityDiffDelete` | `0x0652c1c5` | `offset`, `length` | `server_only` | `protocol_impossible` | `dropped_reported` | `proven` | `docs+tl` | `-` | AI composer diff entity | core.telegram.org/api/entities | Documented as AI-composer only and unusable in normal messages. Classified SERVER_ONLY and stripped in _prepare_entities. |
| `MessageEntityTonAddress` | `0xfdabbfcd` | `offset`, `length` | `native` | `native` | `preserved` | `unknown` | `unverified_live` | `-` | server auto-parsed from text (TDLib and TDesktop strip outgoing entity) | tdlib/td:td/telegram/MessageEntity.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/api/api_text_entities.cpp, telethon.tl.types.MessageEntityTonAddress, src/telex/clone/fidelity.py:ENTITY_POLICY | TDLib (get_user_entities_mask, match_ton_addresses) and TDesktop (ConvertOption::SkipLocal) prove MessageEntityTonAddress is an auto-parsed non-user entity stripped before outgoing sends and re-parsed from verbatim TON address text, giving Ceiling.NATIVE. Verification requires exact UTF-16 spans on both sides. Because send._prepare_entities currently passes explicit MessageEntityTonAddress on SendMessageRequest.entities, live server acceptance versus rejection of the explicit outgoing entity remains unverified. |

## ReplyMarkup constructors

All `4` constructors in `telethon.tl.types.TypeReplyMarkup`.
In `core.telegram.org/method/messages.sendMessage`, `reply_markup` is documented as bot-only.
`InputSingleMedia` has no `reply_markup` field at all.
Only unprotected `messages.ForwardMessagesRequest` can preserve inline keyboards natively, and Telegram still strips chat-bound buttons where required.

| Constructor | TL id | TL fields | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|---|
| `ReplyKeyboardHide` | `0xa03e5b85` | `selective` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | bot-only UI directive | core.telegram.org/method/messages.sendMessage | Transient bot directive to hide a custom keyboard. Carries no rows or archive content. |
| `ReplyKeyboardForceReply` | `0x86b40b08` | `single_use`, `selective`, `placeholder` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | bot-only UI directive | core.telegram.org/method/messages.sendMessage | Transient bot prompt directive. Carries no rows or archive content. |
| `ReplyKeyboardMarkup` | `0x85dd99d1` | `rows`, `resize`, `single_use`, `selective`, `persistent`, `force_reply`, `placeholder` | `protocol_impossible` | `dropped_reported` | `proven` | `docs+tl` | `-` | Send* reply_markup is bot-only | core.telegram.org/method/messages.sendMessage, src/telex/clone/fidelity.py:dropped_buttons | Bot-only custom reply keyboard. Dropped buttons are reported in markup_dropped. |
| `ReplyInlineMarkup` | `0xb2b15770` | `rows`, `force_reply` | `conditional` | `partial` | `proven` | `docs+tl` | `-` | messages.ForwardMessagesRequest (unprotected only), Send* reply_markup is bot-only | tests/test_cli_clone_sync_media.py | Report dropped URLs and copy text, without printing private callback payloads. Compare markup and button payloads in verify. |

### InlineButtonType constructors

All `12` constructors in `telethon.tl.types.TypeInlineButtonType` carried inside `ReplyInlineMarkup.rows` (`KeyboardInlineButton.type`, paired with `KeyboardButtonStyle`).

| Constructor | TL id | TL fields |
|---|---|---|
| `InlineButtonTypeUrl` | `0xeca4f8d4` | `url` |
| `InlineButtonTypeUrlAuth` | `0xbfd02da2` | `url`, `button_id`, `fwd_text` |
| `InputInlineButtonTypeUrlAuth` | `0x9961bcb4` | `url`, `request_write_access`, `fwd_text`, `bot` |
| `InlineButtonTypeWebView` | `0x3bcab5b4` | `url` |
| `InlineButtonTypeCallback` | `0x2955bc38` | `data`, `requires_password` |
| `InlineButtonTypeGame` | `0x5cd3709d` | (none) |
| `InlineButtonTypeBuy` | `0x48bad7a5` | (none) |
| `InlineButtonTypeSwitchInline` | `0x93773ff5` | `query`, `same_peer`, `peer_types` |
| `InlineButtonTypeUserProfile` | `0x3fa33fcf` | `user_id` |
| `InputInlineButtonTypeUserProfile` | `0x53f3ce5a` | `user_id` |
| `InlineButtonTypeCopy` | `0xb41d3272` | `copy_text` |
| `InlineButtonTypeDisabled` | `0xa438619d` | (none) |

### ButtonType constructors

All `7` constructors in `telethon.tl.types.TypeButtonType` carried inside `ReplyKeyboardMarkup.rows` (`KeyboardButton.type`, paired with `KeyboardButtonStyle`).

| Constructor | TL id | TL fields |
|---|---|---|
| `ButtonTypeDefault` | `0xc9dd90e9` | (none) |
| `ButtonTypeRequestPhone` | `0xdf3d36f9` | (none) |
| `ButtonTypeRequestGeoLocation` | `0x9beee140` | (none) |
| `ButtonTypeRequestPoll` | `0xaacfff84` | `quiz` |
| `ButtonTypeRequestPeer` | `0x4f58a237` | `button_id`, `peer_type`, `max_quantity` |
| `InputButtonTypeRequestPeer` | `0x3fe268fe` | `button_id`, `peer_type`, `max_quantity`, `name_requested`, `username_requested`, `photo_requested` |
| `ButtonTypeSimpleWebView` | `0xc01a597a` | `url` |

## MessageAction constructors

All `72` constructors in `telethon.tl.types.TypeMessageAction` carried inside `MessageService.action`.

| Constructor | TL id | TL fields | Ceiling | telex | Certainty | Evidence | Priority | MTProto mechanism | Proof | Notes |
|---|---|---|---|---|---|---|---|---|---|---|
| `MessageActionEmpty` | `0xb6aef7b0` | (none) | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionChatCreate` | `0xbd47cbad` | `title`, `users` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionChatEditTitle` | `0xb5a1ce5a` | `title` | `native` | `partial` | `proven` | `code+tl` | `-` | channels.EditTitleRequest | tests/test_clone_appearance.py | Verification reports drift and service events. No additional changes to existing clone appearance. No avatar deletion or discussion group renaming. |
| `MessageActionChatEditPhoto` | `0x7fcb13a8` | `photo` | `native` | `partial` | `proven` | `code+tl` | `-` | channels.EditPhotoRequest | src/telex/clone/sync.py:_skip_service | Sets profile_changed=True on the posts leg, ignored on the discussion leg. Avatar gaps are tracked on ChannelFull.chat_photo. |
| `MessageActionChatDeletePhoto` | `0x95e3fbef` | (none) | `native` | `partial` | `proven` | `code+tl` | `-` | channels.EditPhotoRequest, InputChatPhotoEmpty | tests/test_clone_appearance.py | Verification reports drift and service events. No additional changes to existing clone appearance. No avatar deletion or discussion group renaming. |
| `MessageActionChatAddUser` | `0x15cefd00` | `users` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionChatDeleteUser` | `0xa43f30cc` | `user_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionChatJoinedByLink` | `0x031224c3` | `inviter_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionChannelCreate` | `0x95d2ac92` | `title` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionChatMigrateTo` | `0xe1037f92` | `channel_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionChannelMigrateFrom` | `0xea3948e9` | `title`, `chat_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionPinMessage` | `0x94bd38ed` | (none) | `native` | `partial` | `proven` | `code+tl` | `-` | messages.UpdatePinnedMessageRequest | src/telex/clone/sync.py:_skip_service, src/telex/clone/comments.py:_Phase.copy | Sets pin_changed=True on the posts leg only, ignored on the discussion leg. Canonical pinning gap is tracked on Message.pinned. |
| `MessageActionHistoryClear` | `0x9fbab604` | (none) | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionGameScore` | `0x92a72876` | `game_id`, `score` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionPaymentSentMe` | `0xffa00ccc` | `currency`, `total_amount`, `payload`, `charge`, `recurring_init`, `recurring_used`, `info`, `shipping_option_id`, `subscription_until_date` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionPaymentSent` | `0xc624b16e` | `currency`, `total_amount`, `recurring_init`, `recurring_used`, `invoice_slug`, `subscription_until_date` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionPhoneCall` | `0x80e11a7f` | `call_id`, `video`, `reason`, `duration` | `snapshot_only` | `dropped_reported` | `proven` | `code+tl` | `-` | snapshot text | tests/test_clone_appearance.py | Report the source action with leg and message ID in metadata.source_events. No extra message or replay of user activity. |
| `MessageActionScreenshotTaken` | `0x4792929b` | (none) | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionCustomAction` | `0xfae69f56` | `message` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionBotAllowed` | `0xc516d679` | `attach_menu`, `from_request`, `domain`, `app` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionSecureValuesSentMe` | `0x1b287353` | `values`, `credentials` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionSecureValuesSent` | `0xd95c6154` | `types` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionContactSignUp` | `0xf3f25f76` | (none) | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionGeoProximityReached` | `0x98e0d697` | `from_id`, `to_id`, `distance` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionGroupCall` | `0x7a0d7f42` | `call`, `duration` | `snapshot_only` | `dropped_reported` | `proven` | `code+tl` | `-` | snapshot text | tests/test_clone_appearance.py | Report the source action with leg and message ID in metadata.source_events. No extra message or replay of user activity. |
| `MessageActionInviteToGroupCall` | `0x502f92f7` | `call`, `users` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionSetMessagesTTL` | `0x3c134d7b` | `period`, `auto_setting_from` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionGroupCallScheduled` | `0xb3a07661` | `call`, `schedule_date` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionSetChatTheme` | `0xb91bbd3a` | `theme` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionChatJoinedByRequest` | `0xebbca3cb` | (none) | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionWebViewDataSentMe` | `0x47dd8079` | `text`, `data` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionWebViewDataSent` | `0xb4c38cb5` | `text` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionGiftPremium` | `0x48e91302` | `currency`, `amount`, `days`, `crypto_currency`, `crypto_amount`, `message` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionTopicCreate` | `0x0d999256` | `title`, `icon_color`, `title_missing`, `icon_emoji_id` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.CreateForumTopicRequest | src/telex/clone/sync.py:_skip_service, src/telex/clone/topics.py:create_topic | Handled in sync._skip_service to create destination forum topics with title, icon_color, and icon_emoji_id. |
| `MessageActionTopicEdit` | `0xc0944820` | `title`, `icon_emoji_id`, `closed`, `hidden` | `native` | `preserved` | `proven` | `code+tl` | `-` | messages.EditForumTopicRequest | src/telex/clone/sync.py:_skip_service, src/telex/clone/topics.py:edit_topic | Handled in sync._skip_service to mirror topic rename, icon change, close, and hide. |
| `MessageActionSuggestProfilePhoto` | `0x57de635e` | `photo` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionRequestedPeer` | `0x31518e9b` | `button_id`, `peers` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionSetChatWallPaper` | `0x5060a3f4` | `wallpaper`, `same`, `for_both` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionGiftCode` | `0x31c48347` | `days`, `slug`, `via_giveaway`, `unclaimed`, `boost_peer`, `currency`, `amount`, `crypto_currency`, `crypto_amount`, `message` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionGiveawayLaunch` | `0xa80f51e4` | `stars` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionGiveawayResults` | `0x87e2f155` | `winners_count`, `unclaimed_count`, `stars` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionBoostApply` | `0xcc02aa6d` | `boosts` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionRequestedPeerSentMe` | `0x93b31848` | `button_id`, `peers` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionPaymentRefunded` | `0x41b3e202` | `peer`, `currency`, `total_amount`, `charge`, `payload` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionGiftStars` | `0x45d5b021` | `currency`, `amount`, `stars`, `crypto_currency`, `crypto_amount`, `transaction_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionPrizeStars` | `0xb00c47a2` | `stars`, `transaction_id`, `boost_peer`, `giveaway_msg_id`, `unclaimed` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionStarGift` | `0xea2c31d3` | `gift`, `name_hidden`, `saved`, `converted`, `upgraded`, `refunded`, `can_upgrade`, `prepaid_upgrade`, `upgrade_separate`, `auction_acquired`, `message`, `convert_stars`, `upgrade_msg_id`, `upgrade_stars`, `from_id`, `peer`, `saved_id`, `prepaid_upgrade_hash`, `gift_msg_id`, `to_id`, `gift_num` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionStarGiftUnique` | `0x7e1c1187` | `gift`, `upgrade`, `transferred`, `saved`, `refunded`, `prepaid_upgrade`, `assigned`, `from_offer`, `craft`, `name_hidden`, `can_export_at`, `transfer_stars`, `from_id`, `peer`, `saved_id`, `resale_amount`, `can_transfer_at`, `can_resell_at`, `drop_original_details_stars`, `can_craft_at`, `message` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionPaidMessagesRefunded` | `0xac1f1fcd` | `count`, `stars` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionPaidMessagesPrice` | `0x84b88578` | `stars`, `broadcast_messages_allowed` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionConferenceCall` | `0x2ffe2f7a` | `call_id`, `missed`, `active`, `video`, `duration`, `other_participants` | `snapshot_only` | `dropped_reported` | `inferred` | `code+tl` | `-` | snapshot text | tests/test_clone_appearance.py | Report the source action with leg and message ID in metadata.source_events. No extra message or replay of user activity. |
| `MessageActionTodoCompletions` | `0xcc7c5c89` | `completed`, `incompleted` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.ToggleTodoCompletedRequest, messages.EditMessageRequest | tests/test_clone_appearance.py | Report the source action with leg and message ID in metadata.source_events. No extra message or replay of user activity. |
| `MessageActionTodoAppendTasks` | `0xc7edbc83` | `list` | `conditional` | `dropped_reported` | `proven` | `docs+tl` | `-` | messages.AppendTodoListRequest, messages.EditMessageRequest | tests/test_clone_appearance.py | Report the source action with leg and message ID in metadata.source_events. No extra message or replay of user activity. |
| `MessageActionSuggestedPostApproval` | `0xee7a1596` | `rejected`, `balance_too_low`, `reject_comment`, `schedule_date`, `price` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionSuggestedPostSuccess` | `0x95ddcf69` | `price` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionSuggestedPostRefund` | `0x69f916f8` | `payer_initiated` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionGiftTon` | `0xa8a3c699` | `currency`, `amount`, `crypto_currency`, `crypto_amount`, `transaction_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionSuggestBirthday` | `0x2c8f2a25` | `birthday` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionStarGiftPurchaseOffer` | `0x774278d4` | `gift`, `price`, `expires_at`, `accepted`, `declined` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionStarGiftPurchaseOfferDeclined` | `0x73ada76b` | `gift`, `price`, `expired` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionNewCreatorPending` | `0xb07ed085` | `new_creator_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionChangeCreator` | `0xe188503b` | `new_creator_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionNoForwardsToggle` | `0xbf7d6572` | `prev_value`, `new_value` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionNoForwardsRequest` | `0x3e2793ba` | `prev_value`, `new_value`, `expired` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Chat lifecycle or setting change service message. Relevant steady-state channel settings are classified in Channel and ChannelFull. |
| `MessageActionPollAppendAnswer` | `0x9da1cd6c` | `answer` | `snapshot_only` | `dropped_reported` | `inferred` | `code+tl` | `-` | messages.AddPollAnswerRequest, messages.EditMessageRequest | tests/test_clone_appearance.py | Report the source action with leg and message ID in metadata.source_events. No extra message or replay of user activity. |
| `MessageActionPollDeleteAnswer` | `0x399674dc` | `answer` | `snapshot_only` | `dropped_reported` | `inferred` | `code+tl` | `-` | messages.DeletePollAnswerRequest, messages.EditMessageRequest | tests/test_clone_appearance.py | Report the source action with leg and message ID in metadata.source_events. No extra message or replay of user activity. |
| `MessageActionManagedBotCreated` | `0x16605e3e` | `bot_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionChangeCommunity` | `0x5d20bae8` | `community_id` | `protocol_impossible` | `not_applicable` | `proven` | `docs+tl` | `-` | server-generated service message (communities.TogglePeerLinkRequest) | tdlib/td:td/generate/scheme/td_api.tl, tdlib/td:td/telegram/MessageContent.cpp, telegramdesktop/tdesktop:Telegram/SourceFiles/history/history_item.cpp, telethon.tl.types.MessageActionChangeCommunity | TDLib and TDesktop prove MessageActionChangeCommunity is a server-generated lifecycle service message (messageChatAddedToCommunity when community_id is present, messageChatRemovedFromCommunity when absent) that cannot be forwarded or forged natively. Steady-state community membership is tracked canonically on Channel.linked_community_id. |
| `MessageActionChatJoinedViaCommunity` | `0x4a8bfe80` | `community_id` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Membership, presence, or ephemeral social event that cannot be forged natively on a private single-owner clone. |
| `MessageActionGramTransfer` | `0x9329ea33` | `amount`, `peer_address`, `transaction_id`, `comment_encrypted`, `comment` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |
| `MessageActionWalletTonConnectRequest` | `0x69b8c4bf` | `session_id`, `expires`, `accepted`, `declined`, `topic`, `trace_id`, `dapp_name` | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Bot, Passport, Mini App, or TON Connect interaction service message bound to an external bot or session. |
| `MessageActionNoPaidMessagesTokenUsed` | `0xc1d2f1c6` | (none) | `protocol_impossible` | `not_applicable` | `proven` | `code+tl` | `-` | server-generated MessageService action | src/telex/clone/sync.py:_skip_service | Server-issued payment, gift, giveaway-notice, or escrow transaction receipt that cannot be forged natively. |

## Recursive schema inventory

Starting at Message, Chat, ChatFull and ForumTopic, follow each annotated TL field type through unions and single constructors.
The traversal finds 540 constructors and 1806 field occurrences. This measures schema discovery only. Nested fields have no implied copy or comparison guarantee.
Unresolved type aliases: none.

| Family | Constructor | TL id | Fields |
|---|---|---|---|
| TypeBaseTheme | BaseThemeArctic | 0x5b11125a | (none) |
| TypeBaseTheme | BaseThemeClassic | 0xc3a12462 | (none) |
| TypeBaseTheme | BaseThemeDay | 0xfbd81688 | (none) |
| TypeBaseTheme | BaseThemeNight | 0xb7b31ea8 | (none) |
| TypeBaseTheme | BaseThemeTinted | 0x6d5f77ee | (none) |
| TypeBirthday | Birthday | 0x6c8e1e06 | day, month, year |
| TypeBotApp | BotApp | 0x95fcd1d6 | id, access_hash, short_name, title, description, photo, hash, document |
| TypeBotApp | BotAppNotModified | 0x5da674b7 | (none) |
| TypeBotAppSettings | BotAppSettings | 0xc99b1950 | placeholder_path, background_color, background_dark_color, header_color, header_dark_color |
| TypeBotCommand | BotCommand | 0x9852d6d2 | command, description, ephemeral |
| TypeBotInfo | BotInfo | 0x4d8a0299 | has_preview_medias, user_id, description, description_photo, description_document, commands, menu_button, privacy_policy_url, app_settings, verifier_settings |
| TypeBotMenuButton | BotMenuButton | 0xc7b57ce6 | text, url |
| TypeBotMenuButton | BotMenuButtonCommands | 0x4258c205 | (none) |
| TypeBotMenuButton | BotMenuButtonDefault | 0x7533a588 | (none) |
| TypeBotVerification | BotVerification | 0xf72e0ed9 | bot_id, icon, description |
| TypeBotVerifierSettings | BotVerifierSettings | 0xa12aefff | icon, company, can_modify_custom_description, custom_description |
| TypeButtonType | ButtonTypeDefault | 0xc9dd90e9 | (none) |
| TypeButtonType | ButtonTypeRequestGeoLocation | 0x9beee140 | (none) |
| TypeButtonType | ButtonTypeRequestPeer | 0x4f58a237 | button_id, peer_type, max_quantity |
| TypeButtonType | ButtonTypeRequestPhone | 0xdf3d36f9 | (none) |
| TypeButtonType | ButtonTypeRequestPoll | 0xaacfff84 | quiz |
| TypeButtonType | ButtonTypeSimpleWebView | 0xc01a597a | url |
| TypeButtonType | InputButtonTypeRequestPeer | 0x3fe268fe | button_id, peer_type, max_quantity, name_requested, username_requested, photo_requested |
| TypeChannelLocation | ChannelLocation | 0x209b82db | geo_point, address |
| TypeChannelLocation | ChannelLocationEmpty | 0xbfb5ad8b | (none) |
| TypeChat | Channel | 0x7ad15240 | id, title, photo, date, creator, left, broadcast, verified, megagroup, restricted, signatures, min, scam, has_link, has_geo, slowmode_enabled, call_active, call_not_empty, fake, gigagroup, noforwards, join_to_send, join_request, forum, stories_hidden, stories_hidden_min, stories_unavailable, signature_profiles, autotranslation, broadcast_messages_allowed, monoforum, forum_tabs, in_news, forum_sidebar, access_hash, username, restriction_reason, admin_rights, banned_rights, default_banned_rights, participants_count, usernames, stories_max_id, color, profile_color, emoji_status, level, subscription_until_date, bot_verification_icon, send_paid_messages_stars, linked_monoforum_id, linked_community_id, pinned_msg_id |
| TypeChat | ChannelForbidden | 0x17d493d5 | id, access_hash, title, broadcast, megagroup, monoforum, until_date |
| TypeChat | Chat | 0x41cbf256 | id, title, photo, participants_count, date, version, creator, left, deactivated, call_active, call_not_empty, noforwards, migrated_to, admin_rights, default_banned_rights |
| TypeChat | ChatEmpty | 0x29562865 | id |
| TypeChat | ChatForbidden | 0x6592a1a7 | id, title |
| TypeChat | Community | 0x65efe954 | id, title, photo, date, creator, left, min, collapsed_in_dialogs, access_hash, admin_rights, default_banned_rights |
| TypeChat | CommunityForbidden | 0xfd3cdab8 | id, title, access_hash |
| TypeChatAdminRights | ChatAdminRights | 0x5fb224d5 | change_info, post_messages, edit_messages, delete_messages, ban_users, invite_users, pin_messages, add_admins, anonymous, manage_call, other, manage_topics, post_stories, edit_stories, delete_stories, manage_direct_messages, manage_ranks, manage_linked_peers, manage_welcome_messages |
| TypeChatBannedRights | ChatBannedRights | 0x9f120418 | until_date, view_messages, send_messages, send_media, send_stickers, send_gifs, send_games, send_inline, embed_links, send_polls, change_info, invite_users, pin_messages, manage_topics, send_photos, send_videos, send_roundvideos, send_audios, send_voices, send_docs, send_plain, edit_rank, send_reactions, manage_linked_peers |
| TypeChatFull | ChannelFull | 0xc4c4dd40 | id, about, read_inbox_max_id, read_outbox_max_id, unread_count, chat_photo, notify_settings, bot_info, pts, can_view_participants, can_set_username, can_set_stickers, hidden_prehistory, can_set_location, has_scheduled, can_view_stats, blocked, can_delete_channel, antispam, participants_hidden, translations_disabled, stories_pinned_available, view_forum_as_messages, restricted_sponsored, can_view_revenue, paid_media_allowed, can_view_stars_revenue, paid_reactions_available, stargifts_available, paid_messages_available, has_welcome_messages, participants_count, admins_count, kicked_count, banned_count, online_count, exported_invite, migrated_from_chat_id, migrated_from_max_id, pinned_msg_id, stickerset, available_min_id, folder_id, linked_chat_id, location, slowmode_seconds, slowmode_next_send_date, stats_dc, call, ttl_period, pending_suggestions, groupcall_default_join_as, theme_emoticon, requests_pending, recent_requesters, default_send_as, available_reactions, reactions_limit, stories, wallpaper, boosts_applied, boosts_unrestrict, emojiset, bot_verification, stargifts_count, send_paid_messages_stars, main_tab, guard_bot_id, share_theme |
| TypeChatFull | ChatFull | 0x2633421b | id, about, participants, notify_settings, can_set_username, has_scheduled, translations_disabled, has_welcome_messages, chat_photo, exported_invite, bot_info, pinned_msg_id, folder_id, call, ttl_period, groupcall_default_join_as, theme_emoticon, requests_pending, recent_requesters, available_reactions, reactions_limit |
| TypeChatFull | CommunityFull | 0xcbb7a507 | id, about, chat_photo, linked_peers, admins_count, kicked_count, peer_link_requests_pending |
| TypeChatParticipant | ChatParticipant | 0x38e79fde | user_id, inviter_id, date, rank |
| TypeChatParticipant | ChatParticipantAdmin | 0x0360d5d2 | user_id, inviter_id, date, rank |
| TypeChatParticipant | ChatParticipantCreator | 0xe1f867b8 | user_id, rank |
| TypeChatParticipants | ChatParticipants | 0x3cbc93f8 | chat_id, participants, version |
| TypeChatParticipants | ChatParticipantsForbidden | 0x8763d3e1 | chat_id, self_participant |
| TypeChatPhoto | ChatPhoto | 0x1c6e1c11 | photo_id, dc_id, has_video, stripped_thumb |
| TypeChatPhoto | ChatPhotoEmpty | 0x37c1011c | (none) |
| TypeChatReactions | ChatReactionsAll | 0x52928bca | allow_custom |
| TypeChatReactions | ChatReactionsNone | 0xeafc32bc | (none) |
| TypeChatReactions | ChatReactionsSome | 0x661d4037 | reactions |
| TypeChatTheme | ChatTheme | 0xc3dffc04 | emoticon |
| TypeChatTheme | ChatThemeUniqueGift | 0x3458f9c8 | gift, theme_settings |
| TypeCommunityPeer | CommunityPeer | 0x76141ebd | peer, can_view_history, visible |
| TypeDataJSON | DataJSON | 0x7d748d04 | data |
| TypeDocument | Document | 0x8fd4c4d8 | id, access_hash, file_reference, date, mime_type, size, dc_id, attributes, thumbs, video_thumbs |
| TypeDocument | DocumentEmpty | 0x36f8c871 | id |
| TypeDocumentAttribute | DocumentAttributeAnimated | 0x11b58939 | (none) |
| TypeDocumentAttribute | DocumentAttributeAudio | 0x9852f9c6 | duration, voice, title, performer, waveform |
| TypeDocumentAttribute | DocumentAttributeCustomEmoji | 0xfd149899 | alt, stickerset, free, text_color |
| TypeDocumentAttribute | DocumentAttributeFilename | 0x15590068 | file_name |
| TypeDocumentAttribute | DocumentAttributeHasStickers | 0x9801d2f7 | (none) |
| TypeDocumentAttribute | DocumentAttributeImageSize | 0x6c37c15c | w, h |
| TypeDocumentAttribute | DocumentAttributeSticker | 0x6319d612 | alt, stickerset, mask, mask_coords |
| TypeDocumentAttribute | DocumentAttributeVideo | 0x43c57c48 | duration, w, h, round_message, supports_streaming, nosound, preload_prefix_size, video_start_ts, video_codec |
| TypeDraftMessage | DraftMessage | 0x60fe3294 | message, date, no_webpage, invert_media, reply_to, entities, media, effect, suggested_post, rich_message |
| TypeDraftMessage | DraftMessageEmpty | 0x1b0c841a | date |
| TypeEmojiGameOutcome | EmojiGameOutcome | 0xda2ad647 | seed, stake_ton_amount, ton_amount |
| TypeEmojiStatus | EmojiStatus | 0xe7ff068a | document_id, until |
| TypeEmojiStatus | EmojiStatusCollectible | 0x7184603b | collectible_id, document_id, title, slug, pattern_document_id, center_color, edge_color, pattern_color, text_color, until |
| TypeEmojiStatus | EmojiStatusEmpty | 0x2de11aae | (none) |
| TypeEmojiStatus | InputEmojiStatusCollectible | 0x07141dbf | collectible_id, until |
| TypeExportedChatInvite | ChatInviteExported | 0xa22cbd96 | link, admin_id, date, revoked, permanent, request_needed, start_date, expire_date, usage_limit, usage, requested, subscription_expired, title, subscription_pricing |
| TypeExportedChatInvite | ChatInvitePublicJoinRequests | 0xed107ab7 | (none) |
| TypeFactCheck | FactCheck | 0xb89bfccf | hash, need_check, country, text |
| TypeForumTopic | ForumTopic | 0xfcdad815 | id, date, peer, title, icon_color, top_message, read_inbox_max_id, read_outbox_max_id, unread_count, unread_mentions_count, unread_reactions_count, unread_poll_votes_count, from_id, notify_settings, my, closed, pinned, short, hidden, title_missing, icon_emoji_id, draft |
| TypeForumTopic | ForumTopicDeleted | 0x023f109b | id |
| TypeGame | Game | 0xbdf9653b | id, access_hash, short_name, title, description, photo, document |
| TypeGeoPoint | GeoPoint | 0xb2a2f663 | long, lat, access_hash, accuracy_radius |
| TypeGeoPoint | GeoPointEmpty | 0x1117dd5f | (none) |
| TypeGeoPointAddress | GeoPointAddress | 0xde4c5d93 | country_iso2, state, city, street |
| TypeInlineButtonType | InlineButtonTypeBuy | 0x48bad7a5 | (none) |
| TypeInlineButtonType | InlineButtonTypeCallback | 0x2955bc38 | data, requires_password |
| TypeInlineButtonType | InlineButtonTypeCopy | 0xb41d3272 | copy_text |
| TypeInlineButtonType | InlineButtonTypeDisabled | 0xa438619d | (none) |
| TypeInlineButtonType | InlineButtonTypeGame | 0x5cd3709d | (none) |
| TypeInlineButtonType | InlineButtonTypeSwitchInline | 0x93773ff5 | query, same_peer, peer_types |
| TypeInlineButtonType | InlineButtonTypeUrl | 0xeca4f8d4 | url |
| TypeInlineButtonType | InlineButtonTypeUrlAuth | 0xbfd02da2 | url, button_id, fwd_text |
| TypeInlineButtonType | InlineButtonTypeUserProfile | 0x3fa33fcf | user_id |
| TypeInlineButtonType | InlineButtonTypeWebView | 0x3bcab5b4 | url |
| TypeInlineButtonType | InputInlineButtonTypeUrlAuth | 0x9961bcb4 | url, request_write_access, fwd_text, bot |
| TypeInlineButtonType | InputInlineButtonTypeUserProfile | 0x53f3ce5a | user_id |
| TypeInlineQueryPeerType | InlineQueryPeerTypeBotPM | 0x0e3b2d0c | (none) |
| TypeInlineQueryPeerType | InlineQueryPeerTypeBroadcast | 0x6334ee9a | (none) |
| TypeInlineQueryPeerType | InlineQueryPeerTypeChat | 0xd766c50a | (none) |
| TypeInlineQueryPeerType | InlineQueryPeerTypeMegagroup | 0x5ec4be43 | (none) |
| TypeInlineQueryPeerType | InlineQueryPeerTypePM | 0x833c0fac | (none) |
| TypeInlineQueryPeerType | InlineQueryPeerTypeSameBotPM | 0x3081ed9d | (none) |
| TypeInputChannel | InputChannel | 0xf35aec28 | channel_id, access_hash |
| TypeInputChannel | InputChannelEmpty | 0xee8c1e86 | (none) |
| TypeInputChannel | InputChannelFromMessage | 0x5b934f9d | peer, msg_id, channel_id |
| TypeInputDocument | InputDocument | 0x1abfb575 | id, access_hash, file_reference |
| TypeInputDocument | InputDocumentEmpty | 0x72f0eaae | (none) |
| TypeInputFile | InputFile | 0xf52ff27f | id, parts, name, md5_checksum |
| TypeInputFile | InputFileBig | 0xfa4f0bb5 | id, parts, name |
| TypeInputFile | InputFileStoryDocument | 0x62dc8b48 | id |
| TypeInputGame | InputGameID | 0x032c3e77 | id, access_hash |
| TypeInputGame | InputGameShortName | 0xc331e80a | bot_id, short_name |
| TypeInputGeoPoint | InputGeoPoint | 0x48222faf | lat, long, accuracy_radius |
| TypeInputGeoPoint | InputGeoPointEmpty | 0xe4c123d6 | (none) |
| TypeInputGroupCall | InputGroupCall | 0xd8aa840f | id, access_hash |
| TypeInputGroupCall | InputGroupCallInviteMessage | 0x8c10603f | msg_id |
| TypeInputGroupCall | InputGroupCallSlug | 0xfe06823f | slug |
| TypeInputMedia | InputMediaContact | 0xf8ab7dfb | phone_number, first_name, last_name, vcard |
| TypeInputMedia | InputMediaDice | 0xe66fbf7b | emoticon |
| TypeInputMedia | InputMediaDocument | 0xa8763ab5 | id, spoiler, video_cover, video_timestamp, ttl_seconds, query |
| TypeInputMedia | InputMediaDocumentExternal | 0x779600f9 | url, spoiler, ttl_seconds, video_cover, video_timestamp |
| TypeInputMedia | InputMediaEmpty | 0x9664f57f | (none) |
| TypeInputMedia | InputMediaGame | 0xd33f43f3 | id |
| TypeInputMedia | InputMediaGeoLive | 0x971fa843 | geo_point, stopped, heading, period, proximity_notification_radius |
| TypeInputMedia | InputMediaGeoPoint | 0xf9c44144 | geo_point |
| TypeInputMedia | InputMediaInvoice | 0x405fef0d | title, description, invoice, payload, provider_data, photo, provider, start_param, extended_media |
| TypeInputMedia | InputMediaPaidMedia | 0xc4103386 | stars_amount, extended_media, payload |
| TypeInputMedia | InputMediaPhoto | 0xe3af4434 | id, spoiler, live_photo, ttl_seconds, video |
| TypeInputMedia | InputMediaPhotoExternal | 0xe5bbfe1a | url, spoiler, ttl_seconds |
| TypeInputMedia | InputMediaPoll | 0x883a4108 | poll, correct_answers, attached_media, solution, solution_entities, solution_media |
| TypeInputMedia | InputMediaStakeDice | 0xf3a9244a | game_hash, ton_amount, client_seed |
| TypeInputMedia | InputMediaStory | 0x89fdd778 | peer, id |
| TypeInputMedia | InputMediaTodo | 0x9fc55fde | todo |
| TypeInputMedia | InputMediaUploadedDocument | 0x037c9330 | file, mime_type, attributes, nosound_video, force_file, spoiler, thumb, stickers, video_cover, video_timestamp, ttl_seconds |
| TypeInputMedia | InputMediaUploadedPhoto | 0x7d8375da | file, spoiler, live_photo, stickers, ttl_seconds, video |
| TypeInputMedia | InputMediaVenue | 0xc13d1c11 | geo_point, title, address, provider, venue_id, venue_type |
| TypeInputMedia | InputMediaWebPage | 0xc21b8849 | url, force_large_media, force_small_media, optional |
| TypeInputMedia | InputMediaWidget | 0x44f6c04e | width, height, html, allow_queries, shared_widget, public_data, chat_data |
| TypeInputMedia | InputMediaWidgetId | 0x7c855cb5 | widget_id, chat_data |
| TypeInputPeer | InputPeerChannel | 0x27bcbbfc | channel_id, access_hash |
| TypeInputPeer | InputPeerChannelFromMessage | 0xbd2a0840 | peer, msg_id, channel_id |
| TypeInputPeer | InputPeerChat | 0x35a95cb9 | chat_id |
| TypeInputPeer | InputPeerEmpty | 0x7f3b18ea | (none) |
| TypeInputPeer | InputPeerSelf | 0x7da07ec9 | (none) |
| TypeInputPeer | InputPeerUser | 0xdde8a54c | user_id, access_hash |
| TypeInputPeer | InputPeerUserFromMessage | 0xa87b0a1c | peer, msg_id, user_id |
| TypeInputPhoto | InputPhoto | 0x3bb3b94a | id, access_hash, file_reference |
| TypeInputPhoto | InputPhotoEmpty | 0x1cd7bf0d | (none) |
| TypeInputReplyTo | InputReplyToEphemeralMessage | 0x4119b95e | id |
| TypeInputReplyTo | InputReplyToMessage | 0x75c1ad70 | reply_to_msg_id, top_msg_id, reply_to_peer_id, quote_text, quote_entities, quote_offset, monoforum_peer_id, todo_item_id, poll_option, quote_rich |
| TypeInputReplyTo | InputReplyToMonoForum | 0x69d66c45 | monoforum_peer_id |
| TypeInputReplyTo | InputReplyToStory | 0x5881323a | peer, story_id |
| TypeInputSavedStarGift | InputSavedStarGiftChat | 0xf101aa7f | peer, saved_id |
| TypeInputSavedStarGift | InputSavedStarGiftSlug | 0x2085c238 | slug |
| TypeInputSavedStarGift | InputSavedStarGiftUser | 0x69279795 | msg_id |
| TypeInputStickerSet | InputStickerSetAnimatedEmoji | 0x028703c8 | (none) |
| TypeInputStickerSet | InputStickerSetAnimatedEmojiAnimations | 0x0cde3739 | (none) |
| TypeInputStickerSet | InputStickerSetDice | 0xe67f520e | emoticon |
| TypeInputStickerSet | InputStickerSetEmojiChannelDefaultStatuses | 0x49748553 | (none) |
| TypeInputStickerSet | InputStickerSetEmojiDefaultStatuses | 0x29d0f5ee | (none) |
| TypeInputStickerSet | InputStickerSetEmojiDefaultTopicIcons | 0x44c1f8e9 | (none) |
| TypeInputStickerSet | InputStickerSetEmojiGenericAnimations | 0x04c4d4ce | (none) |
| TypeInputStickerSet | InputStickerSetEmpty | 0xffb62b95 | (none) |
| TypeInputStickerSet | InputStickerSetID | 0x9de7a269 | id, access_hash |
| TypeInputStickerSet | InputStickerSetPremiumGifts | 0xc88b3b02 | (none) |
| TypeInputStickerSet | InputStickerSetShortName | 0x861cc8a0 | short_name |
| TypeInputStickerSet | InputStickerSetTonGifts | 0x1cf671a0 | (none) |
| TypeInputUser | InputUser | 0xf21158c6 | user_id, access_hash |
| TypeInputUser | InputUserEmpty | 0xb98886cf | (none) |
| TypeInputUser | InputUserFromMessage | 0x1da448e2 | peer, msg_id, user_id |
| TypeInputUser | InputUserSelf | 0xf7c1b13f | (none) |
| TypeInputWebDocument | InputWebDocument | 0x9bed434d | url, size, mime_type, attributes |
| TypeInvoice | Invoice | 0x049ee584 | currency, prices, test, name_requested, phone_requested, email_requested, shipping_address_requested, flexible, phone_to_provider, email_to_provider, recurring, max_tip_amount, suggested_tip_amounts, terms_url, subscription_period |
| TypeKeyboardButton | KeyboardButton | 0x2f67a72f | text, type, style |
| TypeKeyboardButtonRow | KeyboardButtonRow | 0x77608b83 | buttons |
| TypeKeyboardButtonStyle | KeyboardButtonStyle | 0x4fdd3430 | bg_primary, bg_danger, bg_success, icon |
| TypeKeyboardInlineButton | KeyboardInlineButton | 0x11c1a322 | text, type, style |
| TypeKeyboardInlineButtonRow | KeyboardInlineButtonRow | 0x19420af6 | buttons |
| TypeLabeledPrice | LabeledPrice | 0xcb296bf8 | label, amount |
| TypeMaskCoords | MaskCoords | 0xaed6dbb2 | n, x, y, zoom |
| TypeMediaArea | InputMediaAreaChannelPost | 0x2271f2bf | coordinates, channel, msg_id |
| TypeMediaArea | InputMediaAreaVenue | 0xb282217f | coordinates, query_id, result_id |
| TypeMediaArea | MediaAreaChannelPost | 0x770416af | coordinates, channel_id, msg_id |
| TypeMediaArea | MediaAreaGeoPoint | 0xcad5452d | coordinates, geo, address |
| TypeMediaArea | MediaAreaStarGift | 0x5787686d | coordinates, slug |
| TypeMediaArea | MediaAreaSuggestedReaction | 0x14455871 | coordinates, reaction, dark, flipped |
| TypeMediaArea | MediaAreaUrl | 0x37381085 | coordinates, url |
| TypeMediaArea | MediaAreaVenue | 0xbe82db9c | coordinates, geo, title, address, provider, venue_id, venue_type |
| TypeMediaArea | MediaAreaWeather | 0x49a6549c | coordinates, emoji, temperature_c, color |
| TypeMediaAreaCoordinates | MediaAreaCoordinates | 0xcfc9e002 | x, y, w, h, rotation, radius |
| TypeMessage | Message | 0x7600b9d3 | id, peer_id, date, message, out, mentioned, media_unread, silent, post, from_scheduled, legacy, edit_hide, pinned, noforwards, invert_media, offline, video_processing_pending, paid_suggested_post_stars, paid_suggested_post_ton, from_id, from_boosts_applied, from_rank, saved_peer_id, fwd_from, via_bot_id, via_business_bot_id, guestchat_via_from, reply_to, media, reply_markup, entities, views, forwards, replies, edit_date, post_author, grouped_id, reactions, restriction_reason, ttl_period, quick_reply_shortcut_id, effect, factcheck, report_delivery_until_date, paid_message_stars, suggested_post, schedule_repeat_period, summary_from_language, rich_message |
| TypeMessage | MessageEmpty | 0x90a6ca84 | id, peer_id |
| TypeMessage | MessageService | 0x7a800e0a | id, peer_id, date, action, out, mentioned, media_unread, reactions_are_possible, silent, post, legacy, from_id, saved_peer_id, reply_to, reactions, ttl_period |
| TypeMessageAction | MessageActionBoostApply | 0xcc02aa6d | boosts |
| TypeMessageAction | MessageActionBotAllowed | 0xc516d679 | attach_menu, from_request, domain, app |
| TypeMessageAction | MessageActionChangeCommunity | 0x5d20bae8 | community_id |
| TypeMessageAction | MessageActionChangeCreator | 0xe188503b | new_creator_id |
| TypeMessageAction | MessageActionChannelCreate | 0x95d2ac92 | title |
| TypeMessageAction | MessageActionChannelMigrateFrom | 0xea3948e9 | title, chat_id |
| TypeMessageAction | MessageActionChatAddUser | 0x15cefd00 | users |
| TypeMessageAction | MessageActionChatCreate | 0xbd47cbad | title, users |
| TypeMessageAction | MessageActionChatDeletePhoto | 0x95e3fbef | (none) |
| TypeMessageAction | MessageActionChatDeleteUser | 0xa43f30cc | user_id |
| TypeMessageAction | MessageActionChatEditPhoto | 0x7fcb13a8 | photo |
| TypeMessageAction | MessageActionChatEditTitle | 0xb5a1ce5a | title |
| TypeMessageAction | MessageActionChatJoinedByLink | 0x031224c3 | inviter_id |
| TypeMessageAction | MessageActionChatJoinedByRequest | 0xebbca3cb | (none) |
| TypeMessageAction | MessageActionChatJoinedViaCommunity | 0x4a8bfe80 | community_id |
| TypeMessageAction | MessageActionChatMigrateTo | 0xe1037f92 | channel_id |
| TypeMessageAction | MessageActionConferenceCall | 0x2ffe2f7a | call_id, missed, active, video, duration, other_participants |
| TypeMessageAction | MessageActionContactSignUp | 0xf3f25f76 | (none) |
| TypeMessageAction | MessageActionCustomAction | 0xfae69f56 | message |
| TypeMessageAction | MessageActionEmpty | 0xb6aef7b0 | (none) |
| TypeMessageAction | MessageActionGameScore | 0x92a72876 | game_id, score |
| TypeMessageAction | MessageActionGeoProximityReached | 0x98e0d697 | from_id, to_id, distance |
| TypeMessageAction | MessageActionGiftCode | 0x31c48347 | days, slug, via_giveaway, unclaimed, boost_peer, currency, amount, crypto_currency, crypto_amount, message |
| TypeMessageAction | MessageActionGiftPremium | 0x48e91302 | currency, amount, days, crypto_currency, crypto_amount, message |
| TypeMessageAction | MessageActionGiftStars | 0x45d5b021 | currency, amount, stars, crypto_currency, crypto_amount, transaction_id |
| TypeMessageAction | MessageActionGiftTon | 0xa8a3c699 | currency, amount, crypto_currency, crypto_amount, transaction_id |
| TypeMessageAction | MessageActionGiveawayLaunch | 0xa80f51e4 | stars |
| TypeMessageAction | MessageActionGiveawayResults | 0x87e2f155 | winners_count, unclaimed_count, stars |
| TypeMessageAction | MessageActionGramTransfer | 0x9329ea33 | amount, peer_address, transaction_id, comment_encrypted, comment |
| TypeMessageAction | MessageActionGroupCall | 0x7a0d7f42 | call, duration |
| TypeMessageAction | MessageActionGroupCallScheduled | 0xb3a07661 | call, schedule_date |
| TypeMessageAction | MessageActionHistoryClear | 0x9fbab604 | (none) |
| TypeMessageAction | MessageActionInviteToGroupCall | 0x502f92f7 | call, users |
| TypeMessageAction | MessageActionManagedBotCreated | 0x16605e3e | bot_id |
| TypeMessageAction | MessageActionNewCreatorPending | 0xb07ed085 | new_creator_id |
| TypeMessageAction | MessageActionNoForwardsRequest | 0x3e2793ba | prev_value, new_value, expired |
| TypeMessageAction | MessageActionNoForwardsToggle | 0xbf7d6572 | prev_value, new_value |
| TypeMessageAction | MessageActionNoPaidMessagesTokenUsed | 0xc1d2f1c6 | (none) |
| TypeMessageAction | MessageActionPaidMessagesPrice | 0x84b88578 | stars, broadcast_messages_allowed |
| TypeMessageAction | MessageActionPaidMessagesRefunded | 0xac1f1fcd | count, stars |
| TypeMessageAction | MessageActionPaymentRefunded | 0x41b3e202 | peer, currency, total_amount, charge, payload |
| TypeMessageAction | MessageActionPaymentSent | 0xc624b16e | currency, total_amount, recurring_init, recurring_used, invoice_slug, subscription_until_date |
| TypeMessageAction | MessageActionPaymentSentMe | 0xffa00ccc | currency, total_amount, payload, charge, recurring_init, recurring_used, info, shipping_option_id, subscription_until_date |
| TypeMessageAction | MessageActionPhoneCall | 0x80e11a7f | call_id, video, reason, duration |
| TypeMessageAction | MessageActionPinMessage | 0x94bd38ed | (none) |
| TypeMessageAction | MessageActionPollAppendAnswer | 0x9da1cd6c | answer |
| TypeMessageAction | MessageActionPollDeleteAnswer | 0x399674dc | answer |
| TypeMessageAction | MessageActionPrizeStars | 0xb00c47a2 | stars, transaction_id, boost_peer, giveaway_msg_id, unclaimed |
| TypeMessageAction | MessageActionRequestedPeer | 0x31518e9b | button_id, peers |
| TypeMessageAction | MessageActionRequestedPeerSentMe | 0x93b31848 | button_id, peers |
| TypeMessageAction | MessageActionScreenshotTaken | 0x4792929b | (none) |
| TypeMessageAction | MessageActionSecureValuesSent | 0xd95c6154 | types |
| TypeMessageAction | MessageActionSecureValuesSentMe | 0x1b287353 | values, credentials |
| TypeMessageAction | MessageActionSetChatTheme | 0xb91bbd3a | theme |
| TypeMessageAction | MessageActionSetChatWallPaper | 0x5060a3f4 | wallpaper, same, for_both |
| TypeMessageAction | MessageActionSetMessagesTTL | 0x3c134d7b | period, auto_setting_from |
| TypeMessageAction | MessageActionStarGift | 0xea2c31d3 | gift, name_hidden, saved, converted, upgraded, refunded, can_upgrade, prepaid_upgrade, upgrade_separate, auction_acquired, message, convert_stars, upgrade_msg_id, upgrade_stars, from_id, peer, saved_id, prepaid_upgrade_hash, gift_msg_id, to_id, gift_num |
| TypeMessageAction | MessageActionStarGiftPurchaseOffer | 0x774278d4 | gift, price, expires_at, accepted, declined |
| TypeMessageAction | MessageActionStarGiftPurchaseOfferDeclined | 0x73ada76b | gift, price, expired |
| TypeMessageAction | MessageActionStarGiftUnique | 0x7e1c1187 | gift, upgrade, transferred, saved, refunded, prepaid_upgrade, assigned, from_offer, craft, name_hidden, can_export_at, transfer_stars, from_id, peer, saved_id, resale_amount, can_transfer_at, can_resell_at, drop_original_details_stars, can_craft_at, message |
| TypeMessageAction | MessageActionSuggestBirthday | 0x2c8f2a25 | birthday |
| TypeMessageAction | MessageActionSuggestProfilePhoto | 0x57de635e | photo |
| TypeMessageAction | MessageActionSuggestedPostApproval | 0xee7a1596 | rejected, balance_too_low, reject_comment, schedule_date, price |
| TypeMessageAction | MessageActionSuggestedPostRefund | 0x69f916f8 | payer_initiated |
| TypeMessageAction | MessageActionSuggestedPostSuccess | 0x95ddcf69 | price |
| TypeMessageAction | MessageActionTodoAppendTasks | 0xc7edbc83 | list |
| TypeMessageAction | MessageActionTodoCompletions | 0xcc7c5c89 | completed, incompleted |
| TypeMessageAction | MessageActionTopicCreate | 0x0d999256 | title, icon_color, title_missing, icon_emoji_id |
| TypeMessageAction | MessageActionTopicEdit | 0xc0944820 | title, icon_emoji_id, closed, hidden |
| TypeMessageAction | MessageActionWalletTonConnectRequest | 0x69b8c4bf | session_id, expires, accepted, declined, topic, trace_id, dapp_name |
| TypeMessageAction | MessageActionWebViewDataSent | 0xb4c38cb5 | text |
| TypeMessageAction | MessageActionWebViewDataSentMe | 0x47dd8079 | text, data |
| TypeMessageEntity | InputMessageEntityMentionName | 0x208e68c9 | offset, length, user_id |
| TypeMessageEntity | MessageEntityBankCard | 0x761e6af4 | offset, length |
| TypeMessageEntity | MessageEntityBlockquote | 0xf1ccaaac | offset, length, collapsed |
| TypeMessageEntity | MessageEntityBold | 0xbd610bc9 | offset, length |
| TypeMessageEntity | MessageEntityBotCommand | 0x6cef8ac7 | offset, length |
| TypeMessageEntity | MessageEntityCashtag | 0x4c4e743f | offset, length |
| TypeMessageEntity | MessageEntityCode | 0x28a20571 | offset, length |
| TypeMessageEntity | MessageEntityCustomEmoji | 0xc8cf05f8 | offset, length, document_id |
| TypeMessageEntity | MessageEntityDiffDelete | 0x0652c1c5 | offset, length |
| TypeMessageEntity | MessageEntityDiffInsert | 0x71777116 | offset, length |
| TypeMessageEntity | MessageEntityDiffReplace | 0xc6c1e5a7 | offset, length, old_text |
| TypeMessageEntity | MessageEntityEmail | 0x64e475c2 | offset, length |
| TypeMessageEntity | MessageEntityFormattedDate | 0x904ac7c7 | offset, length, date, relative, short_time, long_time, short_date, long_date, day_of_week |
| TypeMessageEntity | MessageEntityHashtag | 0x6f635b0d | offset, length |
| TypeMessageEntity | MessageEntityItalic | 0x826f8b60 | offset, length |
| TypeMessageEntity | MessageEntityMention | 0xfa04579d | offset, length |
| TypeMessageEntity | MessageEntityMentionName | 0xdc7b1140 | offset, length, user_id |
| TypeMessageEntity | MessageEntityPhone | 0x9b69e34b | offset, length |
| TypeMessageEntity | MessageEntityPre | 0x73924be0 | offset, length, language |
| TypeMessageEntity | MessageEntitySpoiler | 0x32ca960f | offset, length |
| TypeMessageEntity | MessageEntityStrike | 0xbf0693d4 | offset, length |
| TypeMessageEntity | MessageEntityTextUrl | 0x76a6d327 | offset, length, url |
| TypeMessageEntity | MessageEntityTonAddress | 0xfdabbfcd | offset, length |
| TypeMessageEntity | MessageEntityUnderline | 0x9c4e7e8b | offset, length |
| TypeMessageEntity | MessageEntityUnknown | 0xbb92ba95 | offset, length |
| TypeMessageEntity | MessageEntityUrl | 0x6ed02538 | offset, length |
| TypeMessageExtendedMedia | MessageExtendedMedia | 0xee479c64 | media |
| TypeMessageExtendedMedia | MessageExtendedMediaPreview | 0xad628cc8 | w, h, thumb, video_duration |
| TypeMessageFwdHeader | MessageFwdHeader | 0x4e4df4bb | date, imported, saved_out, from_id, from_name, channel_post, post_author, saved_from_peer, saved_from_msg_id, saved_from_id, saved_from_name, saved_date, psa_type |
| TypeMessageMedia | MessageMediaContact | 0x70322949 | phone_number, first_name, last_name, vcard, user_id |
| TypeMessageMedia | MessageMediaDice | 0x08cbec07 | value, emoticon, game_outcome |
| TypeMessageMedia | MessageMediaDocument | 0x52d8ccd9 | nopremium, spoiler, video, round, voice, document, alt_documents, video_cover, video_timestamp, ttl_seconds |
| TypeMessageMedia | MessageMediaEmpty | 0x3ded6320 | (none) |
| TypeMessageMedia | MessageMediaGame | 0xfdb19008 | game |
| TypeMessageMedia | MessageMediaGeo | 0x56e0d474 | geo |
| TypeMessageMedia | MessageMediaGeoLive | 0xb940c666 | geo, period, heading, proximity_notification_radius |
| TypeMessageMedia | MessageMediaGiveaway | 0xaa073beb | channels, quantity, until_date, only_new_subscribers, winners_are_visible, countries_iso2, prize_description, months, stars |
| TypeMessageMedia | MessageMediaGiveawayResults | 0xceaa3ea1 | channel_id, launch_msg_id, winners_count, unclaimed_count, winners, until_date, only_new_subscribers, refunded, additional_peers_count, months, stars, prize_description |
| TypeMessageMedia | MessageMediaInvoice | 0xf6a548d3 | title, description, currency, total_amount, start_param, shipping_address_requested, test, photo, receipt_msg_id, extended_media |
| TypeMessageMedia | MessageMediaPaidMedia | 0xa8852491 | stars_amount, extended_media |
| TypeMessageMedia | MessageMediaPhoto | 0xe216eb63 | spoiler, live_photo, photo, ttl_seconds, video |
| TypeMessageMedia | MessageMediaPoll | 0x773f4e66 | poll, results, attached_media |
| TypeMessageMedia | MessageMediaStory | 0x68cb6283 | peer, id, via_mention, story |
| TypeMessageMedia | MessageMediaToDo | 0x8a53b014 | todo, completions |
| TypeMessageMedia | MessageMediaUnsupported | 0x9f84f49e | (none) |
| TypeMessageMedia | MessageMediaVenue | 0x2ec0533f | geo, title, address, provider, venue_id, venue_type |
| TypeMessageMedia | MessageMediaVideoStream | 0xca5cab89 | call, rtmp_stream |
| TypeMessageMedia | MessageMediaWebPage | 0xddf10c3b | webpage, force_large_media, force_small_media, manual, safe |
| TypeMessageMedia | MessageMediaWidget | 0x2238f214 | width, height, payload, is_copy, can_query, background_query, public_data, public_data_hash, chat_data, widget_id |
| TypeMessagePeerReaction | MessagePeerReaction | 0x8c79b63c | peer_id, date, reaction, big, unread, my |
| TypeMessageReactions | MessageReactions | 0x0a339f0b | results, min, can_see_list, reactions_as_tags, recent_reactions, top_reactors |
| TypeMessageReactor | MessageReactor | 0x4ba3a95a | count, top, my, anonymous, peer_id |
| TypeMessageReplies | MessageReplies | 0x83d60fc2 | replies, replies_pts, comments, recent_repliers, channel_id, max_id, read_max_id |
| TypeMessageReplyHeader | MessageReplyHeader | 0xddb5ab75 | reply_to_scheduled, forum_topic, quote, reply_to_ephemeral, reply_to_msg_id, reply_to_peer_id, reply_from, reply_media, reply_to_top_id, quote_text, quote_entities, quote_offset, todo_item_id, poll_option, quote_rich |
| TypeMessageReplyHeader | MessageReplyStoryHeader | 0x0e5af939 | peer, story_id |
| TypeNotificationSound | NotificationSoundDefault | 0x97e8bebe | (none) |
| TypeNotificationSound | NotificationSoundLocal | 0x830b9ae4 | title, data |
| TypeNotificationSound | NotificationSoundNone | 0x6f0c34df | (none) |
| TypeNotificationSound | NotificationSoundRingtone | 0xff6c8049 | id |
| TypePage | Page | 0x98657f0d | url, blocks, photos, documents, part, rtl, v2, views |
| TypePageBlock | InputPageBlockMap | 0x574b617f | geo, zoom, w, h, caption |
| TypePageBlock | PageBlockAnchor | 0xce0d37b0 | name |
| TypePageBlock | PageBlockAudio | 0x804361ea | audio_id, caption |
| TypePageBlock | PageBlockAuthorDate | 0xbaafe5e0 | author, published_date |
| TypePageBlock | PageBlockBlockquote | 0x66d1670b | text, caption, collapsed |
| TypePageBlock | PageBlockBlockquoteBlocks | 0x0e6e47c4 | blocks, caption |
| TypePageBlock | PageBlockButtonRow | 0x6d640318 | buttons, align_left, align_center, align_right |
| TypePageBlock | PageBlockChannel | 0xef1751b5 | channel |
| TypePageBlock | PageBlockCollage | 0x65a0fa4d | items, caption |
| TypePageBlock | PageBlockCover | 0x39f23300 | cover |
| TypePageBlock | PageBlockDetails | 0x76768bed | blocks, title, open |
| TypePageBlock | PageBlockDivider | 0xdb20b188 | (none) |
| TypePageBlock | PageBlockDocument | 0x38fa3ba3 | document_id, caption |
| TypePageBlock | PageBlockEmbed | 0xa8718dc5 | caption, full_width, allow_scrolling, url, html, poster_photo_id, w, h |
| TypePageBlock | PageBlockEmbedPost | 0xf259a80b | url, webpage_id, author_photo_id, author, date, blocks, caption |
| TypePageBlock | PageBlockFooter | 0x48870999 | text |
| TypePageBlock | PageBlockHeader | 0xbfd064ec | text |
| TypePageBlock | PageBlockHeading1 | 0xbaff072f | text |
| TypePageBlock | PageBlockHeading2 | 0x096b2aec | text |
| TypePageBlock | PageBlockHeading3 | 0x67e731ad | text |
| TypePageBlock | PageBlockHeading4 | 0xb532772b | text |
| TypePageBlock | PageBlockHeading5 | 0xdbbe6c6a | text |
| TypePageBlock | PageBlockHeading6 | 0x682a41a9 | text |
| TypePageBlock | PageBlockKicker | 0x1e148390 | text |
| TypePageBlock | PageBlockList | 0xe4e88011 | items |
| TypePageBlock | PageBlockMap | 0xa44f3ef6 | geo, zoom, w, h, caption |
| TypePageBlock | PageBlockMath | 0x59080c20 | source |
| TypePageBlock | PageBlockOrderedList | 0x1fd6f6c1 | items, reversed, start, type |
| TypePageBlock | PageBlockParagraph | 0x467a0766 | text |
| TypePageBlock | PageBlockPhoto | 0x1759c560 | photo_id, caption, spoiler, url, webpage_id |
| TypePageBlock | PageBlockPreformatted | 0xc070d93e | text, language |
| TypePageBlock | PageBlockPullquote | 0x4f4456d3 | text, caption |
| TypePageBlock | PageBlockRelatedArticles | 0x16115a96 | title, articles |
| TypePageBlock | PageBlockSlideshow | 0x031f9590 | items, caption |
| TypePageBlock | PageBlockSubheader | 0xf12bb6e1 | text |
| TypePageBlock | PageBlockSubtitle | 0x8ffa9a1f | text |
| TypePageBlock | PageBlockTable | 0xbf4dea82 | title, rows, bordered, striped, compact |
| TypePageBlock | PageBlockThinking | 0x3c29a3e2 | text |
| TypePageBlock | PageBlockTitle | 0x70abc3fd | text |
| TypePageBlock | PageBlockUnsupported | 0x13567e8a | (none) |
| TypePageBlock | PageBlockVideo | 0x7c8fe7b6 | video_id, caption, autoplay, loop, spoiler |
| TypePageButton | PageButton | 0x692a5488 | text, type, style |
| TypePageCaption | PageCaption | 0x6f747657 | text, credit |
| TypePageListItem | PageListItemBlocks | 0x63ca67aa | blocks, checkbox, checked |
| TypePageListItem | PageListItemText | 0x2f58683c | text, checkbox, checked |
| TypePageListOrderedItem | PageListOrderedItemBlocks | 0x8ff2d5f0 | blocks, checkbox, checked, num, value, type |
| TypePageListOrderedItem | PageListOrderedItemText | 0x15031189 | text, checkbox, checked, num, value, type |
| TypePageRelatedArticle | PageRelatedArticle | 0xb390dc08 | url, webpage_id, title, description, photo_id, author, published_date |
| TypePageTableCell | PageTableCell | 0x34566b6a | header, align_center, align_right, valign_middle, valign_bottom, text, colspan, rowspan |
| TypePageTableRow | PageTableRow | 0xe0c0c5e5 | cells |
| TypePaymentCharge | PaymentCharge | 0xea02c27e | id, provider_charge_id |
| TypePaymentRequestedInfo | PaymentRequestedInfo | 0x909c3f94 | name, phone, email, shipping_address |
| TypePeer | PeerChannel | 0xa2a5371e | channel_id |
| TypePeer | PeerChat | 0x36c6019a | chat_id |
| TypePeer | PeerUser | 0x59511722 | user_id |
| TypePeerColor | InputPeerColorCollectible | 0xb8ea86a9 | collectible_id |
| TypePeerColor | PeerColor | 0xb54b5acf | color, background_emoji_id |
| TypePeerColor | PeerColorCollectible | 0xb9c0639a | collectible_id, gift_emoji_id, background_emoji_id, accent_color, colors, dark_accent_color, dark_colors |
| TypePeerNotifySettings | PeerNotifySettings | 0x99622c0c | show_previews, silent, mute_until, ios_sound, android_sound, other_sound, stories_muted, stories_hide_sender, stories_ios_sound, stories_android_sound, stories_other_sound |
| TypePeerStories | PeerStories | 0x9a35e999 | peer, stories, max_read_id |
| TypePhoneCallDiscardReason | PhoneCallDiscardReasonBusy | 0xfaf7e8c9 | (none) |
| TypePhoneCallDiscardReason | PhoneCallDiscardReasonDisconnect | 0xe095c1a0 | (none) |
| TypePhoneCallDiscardReason | PhoneCallDiscardReasonHangup | 0x57adc690 | (none) |
| TypePhoneCallDiscardReason | PhoneCallDiscardReasonMigrateConferenceCall | 0x9fbbf1f7 | slug |
| TypePhoneCallDiscardReason | PhoneCallDiscardReasonMissed | 0x85e42301 | (none) |
| TypePhoto | Photo | 0xfb197a65 | id, access_hash, file_reference, date, sizes, dc_id, has_stickers, video_sizes |
| TypePhoto | PhotoEmpty | 0x2331b22d | id |
| TypePhotoSize | PhotoCachedSize | 0x021e1ad6 | type, w, h, bytes |
| TypePhotoSize | PhotoPathSize | 0xd8214d41 | type, bytes |
| TypePhotoSize | PhotoSize | 0x75c78e60 | type, w, h, size |
| TypePhotoSize | PhotoSizeEmpty | 0x0e17e23c | type |
| TypePhotoSize | PhotoSizeProgressive | 0xfa3efb95 | type, w, h, sizes |
| TypePhotoSize | PhotoStrippedSize | 0xe0b0bc2e | type, bytes |
| TypePoll | Poll | 0x966e2dbf | id, question, answers, hash, closed, public_voters, multiple_choice, quiz, open_answers, revoting_disabled, shuffle_answers, hide_results_until_close, creator, subscribers_only, close_period, close_date, countries_iso2 |
| TypePollAnswer | InputPollAnswer | 0x199fed96 | text, media |
| TypePollAnswer | PollAnswer | 0x4b7d786a | text, option, media, added_by, date |
| TypePollAnswerVoters | PollAnswerVoters | 0x3645230a | option, chosen, correct, voters, recent_voters |
| TypePollResults | PollResults | 0xba7bb15e | min, has_unread_votes, can_view_stats, results, total_voters, recent_voters, solution, solution_entities, solution_media |
| TypePostAddress | PostAddress | 0x1e8caaeb | street_line1, street_line2, city, state, country_iso2, post_code |
| TypePrivacyRule | PrivacyValueAllowAll | 0x65427b82 | (none) |
| TypePrivacyRule | PrivacyValueAllowBots | 0x21461b5d | (none) |
| TypePrivacyRule | PrivacyValueAllowChatParticipants | 0x6b134e8e | chats |
| TypePrivacyRule | PrivacyValueAllowCloseFriends | 0xf7e8d89b | (none) |
| TypePrivacyRule | PrivacyValueAllowContacts | 0xfffe1bac | (none) |
| TypePrivacyRule | PrivacyValueAllowPremium | 0xece9814b | (none) |
| TypePrivacyRule | PrivacyValueAllowUsers | 0xb8905fb2 | users |
| TypePrivacyRule | PrivacyValueDisallowAll | 0x8b73e763 | (none) |
| TypePrivacyRule | PrivacyValueDisallowBots | 0xf6a5f82f | (none) |
| TypePrivacyRule | PrivacyValueDisallowChatParticipants | 0x41c87565 | chats |
| TypePrivacyRule | PrivacyValueDisallowContacts | 0xf888fa1a | (none) |
| TypePrivacyRule | PrivacyValueDisallowUsers | 0xe4621141 | users |
| TypeProfileTab | ProfileTabFiles | 0xab339c00 | (none) |
| TypeProfileTab | ProfileTabGifs | 0xa2c0f695 | (none) |
| TypeProfileTab | ProfileTabGifts | 0x4d4bd46a | (none) |
| TypeProfileTab | ProfileTabLinks | 0xd3656499 | (none) |
| TypeProfileTab | ProfileTabMedia | 0x72c64955 | (none) |
| TypeProfileTab | ProfileTabMusic | 0x9f27d26e | (none) |
| TypeProfileTab | ProfileTabPosts | 0xb98cd696 | (none) |
| TypeProfileTab | ProfileTabVoice | 0xe477092e | (none) |
| TypeReaction | ReactionCustomEmoji | 0x8935fc73 | document_id |
| TypeReaction | ReactionEmoji | 0x1b2286b8 | emoticon |
| TypeReaction | ReactionEmpty | 0x79f5d419 | (none) |
| TypeReaction | ReactionPaid | 0x523da4eb | (none) |
| TypeReactionCount | ReactionCount | 0xa3d1cb80 | reaction, count, chosen_order |
| TypeRecentStory | RecentStory | 0x711d692d | live, max_id |
| TypeReplyMarkup | ReplyInlineMarkup | 0xb2b15770 | rows, force_reply |
| TypeReplyMarkup | ReplyKeyboardForceReply | 0x86b40b08 | single_use, selective, placeholder |
| TypeReplyMarkup | ReplyKeyboardHide | 0xa03e5b85 | selective |
| TypeReplyMarkup | ReplyKeyboardMarkup | 0x85dd99d1 | rows, resize, single_use, selective, persistent, force_reply, placeholder |
| TypeRequestPeerType | RequestPeerTypeBroadcast | 0x339bef6c | creator, has_username, user_admin_rights, bot_admin_rights |
| TypeRequestPeerType | RequestPeerTypeChat | 0xc9f06e1b | creator, bot_participant, has_username, forum, user_admin_rights, bot_admin_rights |
| TypeRequestPeerType | RequestPeerTypeCreateBot | 0x3e81e078 | bot_managed, suggested_name, suggested_username |
| TypeRequestPeerType | RequestPeerTypeUser | 0x5f3b8a00 | bot, premium |
| TypeRequestedPeer | RequestedPeerChannel | 0x8ba403e4 | channel_id, title, username, photo |
| TypeRequestedPeer | RequestedPeerChat | 0x7307544f | chat_id, title, photo |
| TypeRequestedPeer | RequestedPeerUser | 0xd62ff46a | user_id, first_name, last_name, username, photo |
| TypeRestrictionReason | RestrictionReason | 0xd072acb4 | platform, reason, text |
| TypeRichButtonStyle | RichButtonStyle | 0x03c610bd | bg_primary, bg_danger, bg_success, link |
| TypeRichMessage | RichMessage | 0xbaf39d8b | blocks, photos, documents, rtl, part |
| TypeRichText | TextAnchor | 0x35553762 | text, name |
| TypeRichText | TextAutoEmail | 0xc556a45d | text |
| TypeRichText | TextAutoPhone | 0x24c26789 | text |
| TypeRichText | TextAutoUrl | 0xac6a83aa | text |
| TypeRichText | TextBankCard | 0xb956812d | text |
| TypeRichText | TextBold | 0x6724abc4 | text |
| TypeRichText | TextBotCommand | 0x02ff29d3 | text |
| TypeRichText | TextButton | 0xafc79cd6 | text, type, style |
| TypeRichText | TextCashtag | 0x7b9e1801 | text |
| TypeRichText | TextConcat | 0x7e6260d7 | texts |
| TypeRichText | TextCustomEmoji | 0xa26156c0 | document_id, alt |
| TypeRichText | TextDate | 0xa5b45e2b | text, date, relative, short_time, long_time, short_date, long_date, day_of_week |
| TypeRichText | TextDiff | 0x9686cb50 | text, old_text |
| TypeRichText | TextEmail | 0xde5a0dd6 | text, email |
| TypeRichText | TextEmpty | 0xdc3d824f | (none) |
| TypeRichText | TextFixed | 0x6c3f19b9 | text |
| TypeRichText | TextHashtag | 0x519524ea | text |
| TypeRichText | TextImage | 0x081ccf4f | document_id, w, h |
| TypeRichText | TextItalic | 0xd912a59c | text |
| TypeRichText | TextMarked | 0x034b8621 | text |
| TypeRichText | TextMath | 0x9d2eac97 | source |
| TypeRichText | TextMention | 0xcd24cf44 | text |
| TypeRichText | TextMentionName | 0x01a9fbfc | text, user_id |
| TypeRichText | TextPhone | 0x1ccb966a | text, phone |
| TypeRichText | TextPlain | 0x744694e0 | text |
| TypeRichText | TextSpoiler | 0x4c2a5d62 | text |
| TypeRichText | TextStrike | 0x9bf8bb95 | text |
| TypeRichText | TextSubscript | 0xed6a8504 | text |
| TypeRichText | TextSuperscript | 0xc7fb5e01 | text |
| TypeRichText | TextTonAddress | 0x3cd2a36a | text |
| TypeRichText | TextUnderline | 0xc12622c4 | text |
| TypeRichText | TextUrl | 0x3c2884c1 | text, url, webpage_id |
| TypeSecureCredentialsEncrypted | SecureCredentialsEncrypted | 0x33f0ea47 | data, hash, secret |
| TypeSecureData | SecureData | 0x8aeabec3 | data, data_hash, secret |
| TypeSecureFile | SecureFile | 0x7d09c27e | id, access_hash, size, dc_id, date, file_hash, secret |
| TypeSecureFile | SecureFileEmpty | 0x64199744 | (none) |
| TypeSecurePlainData | SecurePlainEmail | 0x21ec5a5f | email |
| TypeSecurePlainData | SecurePlainPhone | 0x7d6099dd | phone |
| TypeSecureValue | SecureValue | 0x187fa0ca | type, hash, data, front_side, reverse_side, selfie, translation, files, plain_data |
| TypeSecureValueType | SecureValueTypeAddress | 0xcbe31e26 | (none) |
| TypeSecureValueType | SecureValueTypeBankStatement | 0x89137c0d | (none) |
| TypeSecureValueType | SecureValueTypeDriverLicense | 0x06e425c4 | (none) |
| TypeSecureValueType | SecureValueTypeEmail | 0x8e3ca7ee | (none) |
| TypeSecureValueType | SecureValueTypeIdentityCard | 0xa0d0744b | (none) |
| TypeSecureValueType | SecureValueTypeInternalPassport | 0x99a48f23 | (none) |
| TypeSecureValueType | SecureValueTypePassport | 0x3dac6a00 | (none) |
| TypeSecureValueType | SecureValueTypePassportRegistration | 0x99e3806a | (none) |
| TypeSecureValueType | SecureValueTypePersonalDetails | 0x9d2a81e3 | (none) |
| TypeSecureValueType | SecureValueTypePhone | 0xb320aadb | (none) |
| TypeSecureValueType | SecureValueTypeRentalAgreement | 0x8b883488 | (none) |
| TypeSecureValueType | SecureValueTypeTemporaryRegistration | 0xea02ec33 | (none) |
| TypeSecureValueType | SecureValueTypeUtilityBill | 0xfc36954e | (none) |
| TypeShareTheme | InputShareThemeGift | 0x3fb92b5b | stargift |
| TypeShareTheme | ShareThemeDefault | 0x95ace84f | (none) |
| TypeShareTheme | ShareThemeEmojiBackdrop | 0x64b334e1 | backdrop_id, emojis |
| TypeShareTheme | ShareThemeGift | 0xebece66d | stargift |
| TypeStarGift | StarGift | 0x313a9547 | id, sticker, stars, convert_stars, limited, sold_out, birthday, require_premium, limited_per_user, peer_color_available, auction, availability_remains, availability_total, availability_resale, first_sale_date, last_sale_date, upgrade_stars, resell_min_stars, title, released_by, per_user_total, per_user_remains, locked_until_date, auction_slug, gifts_per_round, auction_start_date, upgrade_variants, background |
| TypeStarGift | StarGiftUnique | 0x85f0a9cd | id, gift_id, title, slug, num, attributes, availability_issued, availability_total, require_premium, resale_ton_only, theme_available, burned, crafted, owner_id, owner_name, owner_address, gift_address, resell_amount, released_by, value_amount, value_currency, value_usd_amount, theme_peer, peer_color, host_id, offer_min_stars, craft_chance_permille |
| TypeStarGiftAttribute | StarGiftAttributeBackdrop | 0x9f2504e4 | name, backdrop_id, center_color, edge_color, pattern_color, text_color, rarity |
| TypeStarGiftAttribute | StarGiftAttributeModel | 0x565251e2 | name, document, rarity, crafted |
| TypeStarGiftAttribute | StarGiftAttributeOriginalDetails | 0xe0bff26c | recipient_id, date, sender_id, message |
| TypeStarGiftAttribute | StarGiftAttributePattern | 0x4e7085ea | name, document, rarity |
| TypeStarGiftAttributeRarity | StarGiftAttributeRarity | 0x36437737 | permille |
| TypeStarGiftAttributeRarity | StarGiftAttributeRarityEpic | 0x78fbf3a8 | (none) |
| TypeStarGiftAttributeRarity | StarGiftAttributeRarityLegendary | 0xcef7e7a8 | (none) |
| TypeStarGiftAttributeRarity | StarGiftAttributeRarityRare | 0xf08d516b | (none) |
| TypeStarGiftAttributeRarity | StarGiftAttributeRarityUncommon | 0xdbce6389 | (none) |
| TypeStarGiftBackground | StarGiftBackground | 0xaff56398 | center_color, edge_color, text_color |
| TypeStarsAmount | StarsAmount | 0xbbb6b4a3 | amount, nanos |
| TypeStarsAmount | StarsTonAmount | 0x74aee3e0 | amount |
| TypeStarsSubscriptionPricing | StarsSubscriptionPricing | 0x05416d58 | period, amount |
| TypeStickerSet | StickerSet | 0x2dd14edc | id, access_hash, title, short_name, count, hash, archived, official, masks, emojis, text_color, channel_emoji_status, creator, installed_date, thumbs, thumb_dc_id, thumb_version, thumb_document_id |
| TypeStoryFwdHeader | StoryFwdHeader | 0xb826e150 | modified, from_, from_name, story_id |
| TypeStoryItem | StoryItem | 0x16a4b93c | id, date, expire_date, media, pinned, public, close_friends, min, noforwards, edited, contacts, selected_contacts, out, from_id, fwd_from, caption, entities, media_areas, privacy, views, sent_reaction, albums, music |
| TypeStoryItem | StoryItemDeleted | 0x51e6ee4f | id |
| TypeStoryItem | StoryItemSkipped | 0xffadc913 | id, date, expire_date, close_friends, live |
| TypeStoryViews | StoryViews | 0x8d595cd6 | views_count, has_viewers, forwards_count, reactions, reactions_count, recent_viewers |
| TypeSuggestedPost | SuggestedPost | 0x0e8e37e5 | accepted, rejected, price, schedule_date |
| TypeTextWithEntities | TextWithEntities | 0x751f3146 | text, entities |
| TypeThemeSettings | ThemeSettings | 0xfa58b6d4 | base_theme, accent_color, message_colors_animated, outbox_accent_color, message_colors, wallpaper |
| TypeTodoCompletion | TodoCompletion | 0x221bb5e4 | id, completed_by, date |
| TypeTodoItem | TodoItem | 0xcba9a52f | id, title |
| TypeTodoList | TodoList | 0x49b92a26 | title, list, others_can_append, others_can_complete |
| TypeUsername | Username | 0xb4073647 | username, editable, active, deletable, expired |
| TypeVideoSize | VideoSize | 0xde33b094 | type, w, h, size, video_start_ts |
| TypeVideoSize | VideoSizeEmojiMarkup | 0xf85c413c | emoji_id, background_colors |
| TypeVideoSize | VideoSizeStickerMarkup | 0x0da082fe | stickerset, sticker_id, background_colors |
| TypeWallPaper | WallPaper | 0xa437c3ed | id, access_hash, slug, document, creator, default, pattern, dark, settings |
| TypeWallPaper | WallPaperNoFile | 0xe0804116 | id, default, dark, settings |
| TypeWallPaperSettings | WallPaperSettings | 0x372efcd0 | blur, motion, background_color, second_background_color, third_background_color, fourth_background_color, intensity, rotation, emoticon |
| TypeWebDocument | WebDocument | 0x1c570ed1 | url, access_hash, size, mime_type, attributes |
| TypeWebDocument | WebDocumentNoProxy | 0xf9c8bcc6 | url, size, mime_type, attributes |
| TypeWebPage | WebPage | 0xe89c45b2 | id, url, display_url, hash, has_large_media, video_cover_photo, type, site_name, title, description, photo, embed_url, embed_type, embed_width, embed_height, duration, author, document, cached_page, attributes |
| TypeWebPage | WebPageEmpty | 0x211a1788 | id, url |
| TypeWebPage | WebPageNotModified | 0x7311ca11 | cached_page_views |
| TypeWebPage | WebPagePending | 0xb0d13e47 | id, date, url |
| TypeWebPageAttribute | WebPageAttributeAiComposeTone | 0x7781fe18 | emoji_id |
| TypeWebPageAttribute | WebPageAttributeStarGiftAuction | 0x01c641c2 | gift, end_date |
| TypeWebPageAttribute | WebPageAttributeStarGiftCollection | 0x31cad303 | icons |
| TypeWebPageAttribute | WebPageAttributeStickerSet | 0x50cc03d3 | stickers, emojis, text_color |
| TypeWebPageAttribute | WebPageAttributeStory | 0x2e94c3e7 | peer, id, story |
| TypeWebPageAttribute | WebPageAttributeTheme | 0x54b56617 | documents, settings |
| TypeWebPageAttribute | WebPageAttributeUniqueStarGift | 0xcf6f6db8 | gift |
