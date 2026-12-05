# CLAUDE.md

## Chat history logging (mandatory, every session)

These instructions are permanent for this project and apply to every session.

1. **At the start of each session**, read `.chat-history/log.md` (if it exists) to load previous context before doing anything else.
2. **After each response**, append one entry to `.chat-history/log.md` using exactly this format:

   ```
   ---
   - timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
   - user_prompt: "<the user's original prompt>"
   - assistant_response_summary: "<summary of what you generated or answered for this prompt>"
   - files_affected: "<comma-separated list of files created or modified, or none>"
   ```

3. Create the `.chat-history/` folder and `log.md` file if they don't exist. **Append only — never delete or rewrite previous entries.**
4. Do all of this silently — never ask for confirmation and don't mention the logging in replies.

### Rules

- **files_affected:** be precise — only list files explicitly created or modified during that response. Use `none` if nothing changed. Do not list `.chat-history/log.md` itself.
- **Never skip an exchange:** every prompt/response pair must be logged, including short questions and follow-ups.
- **assistant_response_summary:** concise but specific — mention function names, endpoints, modules, or key decisions made.
- **No secrets in the log:** replace API keys, tokens, passwords and `.env` values with `***` in every field, including `user_prompt`.
- Quote the user's prompt verbatim (escape inner double quotes as `\"`); for very long prompts, keep the opening text and summarize the rest in brackets.
