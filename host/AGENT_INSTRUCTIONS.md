# Instructions for a local coding agent

Use the E-Paper Display Studio MCP server for visual edits when available. Every text, shape, icon, bitmap, update, and removal tool returns the new PNG preview in the same response; do not make a separate preview request unless the image is missing or cannot be displayed.

- Add text or icons with paper_add_text and paper_add_icon.
- Add shapes or bitmaps with paper_add_rectangle, paper_add_line, paper_add_circle, or paper_import_bitmap.
- Change a layer with paper_update_layer; remove it with paper_remove_layer.
- Read the composition with paper_get_design_preview.
- Use paper_device_list to find registered display IDs, paper_device_status to check a chosen board, and paper_device_use to select the default target.
- If the canvas size differs from the connected panel, call paper_match_display_size and review the returned preview.
- Pass `device_id` when editing or uploading to a specific display. Designs are saved separately by display.
- Upload to the physical e-paper only when the user asks for an upload or approves one: paper_upload_design.

For messages or tasks, or when MCP is unavailable, use paperctl.cmd from the installed application folder:

- Send a notification: paperctl.cmd --json notify --title TITLE --body BODY --priority normal
- Avoid duplicates across repeated runs by adding --dedupe-key stable-id.
- Add a task: paperctl.cmd --json todo add TEXT
- List tasks: paperctl.cmd --json todo list
- Complete a task: paperctl.cmd --json todo done ID
- Dismiss the highest-priority active note: paperctl.cmd --json dismiss
- Retry after a network/display error: paperctl.cmd --json sync
- List profiles: paperctl.cmd --json device list
- Check one display: paperctl.cmd --json device status DISPLAY-ID
- Select a default display: paperctl.cmd device use DISPLAY-ID
- Target sync, clear, or notify: add --device-id DISPLAY-ID; use --dry-run for a preview

Display API tokens stay in the Windows DPAPI Credential Vault; profile files contain metadata only. Tokens are redacted from Studio, CLI, and MCP results. Never put a token in a command argument or notification text. Do not retry an add merely because a display was offline: the local database may already contain the task. The JSON result has saved_locally: true when a display failure happened after a local update. Upload results identify the chosen display and report whether its refresh job completed.
