# ADR-0010: Load a group chat Messages has not loaded before sending to it

**Status:** Accepted

## Context

Messages hands AppleScript only the conversations it has loaded: 276 to 752 of the
11,628 chats on Kevin's hosted Mac on 2026-12-04, and 114 iMessage groups active in
the last 60 days were not among them. ADR-0008's preflight then returns
`rejected:unknown_chat_id`, and until now the only fix was a person opening the
group on the Mac's screen. On 2026-12-04 a send to Mia's group was refused twice;
`open "imessage://open?addresses=<members>"` ran twice and left the loaded count at
276; Carlson then opened NoMachine and typed the name into Messages. It also
happened on 2026-10-12, 2026-10-23, 2026-11-02, 2026-11-05 and 2026-11-11.

Messages has a `groupid` deep link. Beeper's iMessage platform builds
`imessage://open?groupid=<chat id>` for group threads
(https://github.com/beeper/platform-imessage, `src/IMessage/Sources/IMessage/Messages/MessagesDeepLink.swift`).
On the hosted Mac (macOS 26.6.1) on 2026-12-04, `open -g "imessage://open?groupid=<the
part of chat.guid after ;+;>"` made the chat scriptable within 2 seconds for 7 of 8
unloaded groups, both `chat<digits>` and 32-hex shapes, Mia's included, with nothing
sent. `-g` leaves the front app as it was.

## Decision

When the preflight returns unknown chat id, the sender runs that `open -g` once, then
repeats the read-only preflight every 2 seconds for up to 20 seconds. When the chat
becomes scriptable, the send goes on as in ADR-0008. When it never does,
`rejected:unknown_chat_id` is returned as before, and now means the load failed too.

The load is not a lookup: the sender still resolves nothing, and the caller still
supplies the exact id.

## Consequences

- A quiet group no longer needs NoMachine. The conversation opens in the background
  on the hosted Mac's Messages window.
- A send to an unloaded group takes up to 22 seconds longer before its result.
- One group (the Ng family, a `chat<digits>` id that shares its `group_id` with a
  second chat row) stayed unscriptable after both the `groupid` and the
  `message-guid` deep links. Callers treat a remaining `rejected:unknown_chat_id`
  as a bug to report, never as a reason to text members one by one.
