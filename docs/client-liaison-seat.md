# Client Liaison seat (OpenBot)

Directive 2026-12-16: every client gets one isolated, portable OpenBot instance.
The Client Liaison is one of the six FACTORY seats there. This is how that seat
runs. Nothing here deploys anything.

## What the seat is

- Definition: seats/client-liaison.seat.json (entry point, env names, gates, state
  layout, and a binding template for openbot-agent-binding.json).
- Entry point: python liaison_seat.py <command>, run from the helix-agent repo
  root. OpenBot runs it as a command, or as a scheduled automation for deliver.
  It is not a chat agent and calls no model.

| Command | What it does |
|---|---|
| status | Card id, version and status, what still waits on the owner, and whether the hold queue may release anything |
| ask | Builds the short list and puts the owner message in the hold queue. Without SPARK_GATEKEEPER_URL it records not-sent |
| reply --reply-file F --by NAME --channel CH | Reads the owner's answers and writes the next card version. Paid mode also writes Core's propose body. A round asked about an older card version is refused |
| deliver | Sends approved held messages. No transport is wired, so it reports "waiting" |

Every command prints one JSON object. A refusal prints {"ok": false, "error": ...}
and exits 2.

## State (portable)

Everything lives under HELIX_LIAISON_STATE_DIR:

    rounds/     what was asked, and what happened to the message (held / not-sent)
    replies/    what the owner answered and the result
    cards/      card.v<N>.json, each version the seat wrote
    proposals/  propose-v<N>.json, the CardPatchBody for Core (paid mode only)

Put this directory inside the client's instance, and it leaves with the client.

## Env

Required: HELIX_CARD and HELIX_LIAISON_STATE_DIR. Optional:
HELIX_LIAISON_OWNER_CONTACT, HELIX_LIAISON_MODE (paid or demo),
SPARK_GATEKEEPER_URL and HELIX_LIAISON_SEND. These are names only. No value
belongs in the repo.

## Not done here (needs Core, OpenBot or Bino)

- openbot-agent-binding.json has no client-liaison role, so the template's role
  stays null.
- Bino hasn't picked the owner's line, so owner_line is null and deliver has no
  transport.
- The seat writes Core's propose body to a file. Posting it to Core's API (with the
  owner credential) is Core's step.
