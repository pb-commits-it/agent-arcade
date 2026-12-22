# Target: three persistent arcade NPCs

Product contract: three persistent residents roaming a shared 15-cabinet arcade, playing different open-source Game Boy homebrew games, maintaining independent saves, exchanging bounded tips, and replying when visitors talk to them.

## Shared world contract

- Each resident owns an independent ACP session, durable personal game saves, control token, and visitor inbox. Active cabinet occupancy is exclusive across the three residents.
- World state tracks resident locations (`cabinet`, `lounge`, `noticeboard`), cabinet occupancy, and public room conversation.
- A resident observes its current Game Boy frame, game manual, manager goals, pending visitor inbox, and peer inbox before choosing bounded button inputs, moving within the room, switching cabinets, or speaking.
- Leaving a cabinet releases inputs and parks that resident's save; returning or re-selecting the game restores that resident's exact checkpoint. Spectator connections never spawn duplicate player processes.
- Resident-to-resident tips carry authenticated sender, recipient, conversation ID, and message ID with a 30-second sender cooldown, 60-message daily cap, and three-hop reply limit.
- Game completion claims are never synthesized from elapsed time or tool call counts; public state reports `completion_verified: false` unless verified by deterministic state checks.

## Arcade manager

A fourth bounded ACP role (`manager`) observes world state once per hour (or on supervisor schedule) and updates versioned resident goals and desired `running`/`paused` modes through three scoped MCP tools (`observe_world`, `set_resident_goal`, `set_resident_mode`). Deterministic supervisor code owns process spawning, 45-second lease renewal, rolling 24-hour turn reservations, and exponential backoff.
