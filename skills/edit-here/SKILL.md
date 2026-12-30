---
name: edit-here
description: Open a file or project in the user's editor using edit-here, including across machines, for human inspection or editing.
---

# Edit here

Requires edit-here and connected Tailscale. If `edit-here` is not installed, point the user to [the repository](https://github.com/wlach/edit-here).

- Run `edit-here status`. If unavailable, start `edit-here serve`, verify startup, and retain its process handle across turns. Reuse the server for later requests.
- If no editor is connected, show the server's printed client command. Tell the user: "Run this command on the computer where you use your editor. If that's also where this agent is running, I can run it for you." If they ask you to run it, start the client, retain its process handle, and verify connectivity before continuing. Once connected, continue the requested navigation yourself.
- Run `edit-here open '<path>[:LINE]'` from the relevant workspace. `edit-here open .` opens its README, or the directory if none exists. Paths belong to the agent's filesystem; the client handles local or remote access.
- Report navigation errors. Success means the editor accepted the request.
- Ask the user to say "done" when finished, then return control. Leave handed-off files untouched while waiting. Unless instructed otherwise, reread and review their changes before continuing.
- Keep the server running until the user asks to stop it or the session is explicitly torn down.
