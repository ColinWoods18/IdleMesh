# Screenshot critique: IdleMesh web chat (/chat/)

- **User and decision:** someone on campus asks the local model a question, waits in the queue, and decides whether
  to wait, stop, or open another chat. Administrators also manage people and keys.
- **Pattern:** FAIR `agent-chat` (workspace reference `workspaces/agent-chat/desktop.png`) for the chat, and
  `access-gate` (`patterns/access-gate/desktop/default.png`) for sign-in.
- **States checked:** sign-in (live URL); waiting in the queue, composer locked (`queued`); an answered chat
  (`answered`). The chat states are static copies of the signed-in page, made by the scratch browser driver, because the
  checker cannot sign in.
- **Widths and themes:** 1440, 390 and 320 px, light and dark, comfortable density.
- **Checker results (final):** `queued-light-r2`, `queued-dark-r2`, `answered-light`, `answered-dark` pass (axe 0,
  overflow 0, focus 0, tokens 0, runtime 0). `signin-*`: everything 0 except runtime 1. That one is the expected
  `401` from `/api/v1/auth/session` when no one is signed in yet. The page uses that answer to show the sign-in form.

## First pass (before revision)

| Check | Pass or Fail | Screenshot, width and region | Observable evidence |
|---|---|---|---|
| The task and next decision are apparent | Pass | queued 1440, progress card under the IdleMesh turn | "Next in the queue", a bar, elapsed time in seconds, and the next step: "You can start a new chat while you wait." |
| Hierarchy, spacing and alignment support scanning | Fail | first dark run, 1440 and 390, user turn | The "You" bubble used `--surface-recessed`, which in the dark theme is the same colour as the canvas. The question had no visible bubble. |
| Controls and current location are recognizable | Fail | first run 1440, sidebar | Long chat names made the sidebar list scroll sideways. A horizontal scrollbar showed under the list. |
| Content and controls are perceptible and operable | Fail | checker report, queued and answered | `textarea#prompt` had no `--border-control` frame of its own, because the model menu and checkbox shared its box. Turn headers were bold `<p>` (axe `p-as-heading`). The sign-in title was a styled `<p>`. Inline code used a raw `0.92em` size. |
| State, consequences and recovery are clear | Fail | phone 390, after a reload, under "A third question to stop" | A question stopped before its first word showed nothing under it after a reload. Nothing said why there was no answer. |
| One primary action at a decision point | Pass | queued 1440 and 320, composer | While waiting, Send is replaced by Stop. "Start a new chat" is a text link. When idle, Send is the only primary button. |
| Surfaces use solid fills for task headers | Pass | all, masthead and topic | Solid panel masthead. The chat title sits on the canvas. No gradients. |
| Product icons use consistent, functional symbols without emoji | Pass | answered 1440, turn head | Only the "I" agent mark and the text "AI" label. No emoji. |
| Comparable facts share a row, list or table | Pass | People dialog (7-people), keys list (5-keys) | People share one table (name, role, priority). Keys share one list. |
| Internal tools open on the work instead of a centered marketing hero | Pass | signed-in new chat | It opens on an empty transcript and the composer. Two plain lines explain the queue. No hero. |
| Elevation is reserved for actual layers | Pass | dialogs (9-about-ai, 10-confirm) | Only dialogs sit above the page, with the token overlay. Cards are flat with hairlines. |
| The heading names the task without a greeting or slogan | Pass | new chat, sign-in | "New chat" / the chat's title / "Sign in". The old "What can I help with?" greeting was removed. |
| Section breaks use hierarchy or a neutral rule without decorative accent bars | Pass | sidebar foot, sign-in more-options | Neutral hairline rules only. |

## Revisions made

1. The user bubble uses `--surface-selected`, which is visible in both themes.
2. The sidebar list is a single `minmax(0, 1fr)` column with `overflow-x: hidden`. Names end in an ellipsis.
3. The model menu and "Don't save this chat" moved to a row under the composer box. The box now frames only the
   message field. The shortcut hint and the one-question note sit inside the box beside Send/Stop.
4. Turn headers are `h2`. The sign-in panel's "IdleMesh" is the page's `h1`; the card titles are `h2`. Inline code
   uses `--type-small`.
5. A stored question with no stored answer shows "No answer: it was stopped or failed before it began."
6. Sign-in adopted the access-gate split card: an IdleMesh brand panel on `--surface-brand` beside the form. It stacks
   on phones.
7. Second cycle (from `queued-light/320.png`): the placeholder repeated the lock note ("Start a new chat to ask
   something else" twice in the locked composer). The placeholder is now "Waiting for the answer".

## After revision

| Check | Pass or Fail | Screenshot, width and region | Observable evidence |
|---|---|---|---|
| The task and next decision are apparent | Pass | queued-dark-r2 390, progress card and composer | Position, bar, elapsed time, Stop, and one note: "One question at a time in a chat. Start a new chat…" |
| Hierarchy, spacing and alignment support scanning | Pass | queued-dark-r2 390, user turn | The "You" bubble is a visible blue-grey surface in the dark theme. |
| Controls and current location are recognizable | Pass | queued-light-r2 1440, sidebar | The current chat is highlighted. The "Waiting" and "Answering" tags mark the chats in progress. No sideways scroll. |
| Content and controls are perceptible and operable | Pass | checker reports r2 and answered | axe 0, control borders 0, keyboard focus issues 0 at all widths, in both themes. |
| State, consequences and recovery are clear | Pass | 10-confirm, failure foot | Revoke and Remove say what ends, that it cannot be undone, and how to undo the effect (new key or invitation). A failed answer shows the error, its reference, and Try again. A stopped question says so. |
| One primary action at a decision point | Pass | queued-light-r2 1440 | Stop is the only primary button while waiting. |
| Surfaces use solid fills for task headers | Pass | signin-light 1440 | The brand panel is a solid `--surface-brand` fill. |
| Product icons use consistent, functional symbols without emoji | Pass | unchanged | — |
| Comparable facts share a row, list or table | Pass | unchanged | — |
| Internal tools open on the work instead of a centered marketing hero | Pass | signin-light 1440 | The sign-in form is beside a short factual brand panel; no hero image or slogan. |
| Elevation is reserved for actual layers | Pass | unchanged | — |
| The heading names the task without a greeting or slogan | Pass | unchanged | — |
| Section breaks use hierarchy or a neutral rule without decorative accent bars | Pass | unchanged | — |

## Desktop and phone, one task

Asking a second question while the first waits:
- **At 1440:** the "Start a new chat" link sits in the locked composer. The sidebar shows the first chat as
  "Answering" and the new one as "Waiting".
- **At 390:** the same link sits inside the composer box. The chat list is behind the "Chats" button, a drawer with a
  scrim (11-phone-drawer).

Neither width scrolls sideways (driver checks at 390 and 320).

## Remaining gap

The checker cannot sign in, so the chat states are checked as static copies. The live behaviour (locking, queue
position, reattaching after a reload, confirm dialogs) is covered by the scratch browser driver: 25 checks pass with
no console problems.
