# Angela (AI Agent) Runtime Screenshots

Real interactive desktop captures of the Angela AI Agent toolbox feature from `feat/angela-agent` (`b8332aaf`), running live on Windows with local `Antigravity (agy acp)` connected to AALC's local Streamable HTTP MCP server.

## Screenshots

### 1. Toolbox Entry (`screenshots/01-toolbox-angela-entry.png`)
AALC main window on the **Tools** tab showing the new **Angela (AI Agent)** entry card alongside existing toolbox utilities.

![Toolbox Entry](screenshots/01-toolbox-angela-entry.png)

### 2. Welcome Workspace and Status Card (`screenshots/02-angela-welcome-status.png`)
Angela workspace immediately after clicking **Open**, showing the live backend badge (`ACP · agy | Watchdog Idle`), top action bar, welcome `StatusCard` Generative UI widget, quick prompt presets, and chat composer.

![Welcome Workspace](screenshots/02-angela-welcome-status.png)

### 3. Natural-Language Chat with Live MCP-Backed Reply (`screenshots/03-angela-chat-real-reply.png`)
A real conversation turn answered by `agy acp` after querying live AALC state via `aalc_get_status` and `aalc_watchdog_status`, summarizing current status and Mirror Dungeon stall recovery.

![Chat Real Reply](screenshots/03-angela-chat-real-reply.png)

### 4. Generative UI Approval Card (`screenshots/04-angela-approval-card.png`)
A live `ApprovalCard` rendered by Angela's permission gate pausing an ACP MCP call (`aalc_get_status`) for explicit one-time user approval (`Allow Once` / `Deny`).

![Approval Card](screenshots/04-angela-approval-card.png)

### 5. One-Click Bug Report Draft Card (`screenshots/05-angela-bug-report-draft.png`)
Editable `DraftCard` produced by **One-Click Bug Report**, prefilling the official GitHub Issue template after exporting a redacted local diagnostic zip bundle, with privacy notices and confirmation actions.

![Bug Report Draft Card](screenshots/05-angela-bug-report-draft.png)

### 6. Settings and ACP / BYOK Provider Picker (`screenshots/06-angela-settings-providers.png`)
The **Angela Settings** dialog showing non-elevated execution status, live local CLI/ACP tool detection (`agy`, `claude`, `codex`, `git`, `gh`), backend mode switcher (`ACP` / `BYOK OpenAI` / `BYOK Gemini`), ACP preset picker, and empty API key inputs.

![Settings and Providers](screenshots/06-angela-settings-providers.png)
