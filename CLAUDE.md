# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Claude Chat Extractor is a Python CLI tool that extracts conversations from shared chat URLs using Playwright browser automation. It consolidates the conversation and code artifacts into a single markdown file, optimized for LLM consumption with ~75% token reduction.

Primary target is Claude (`https://claude.ai/share/...`). As of v1.2.0 it also supports Gemini (`https://gemini.google.com/share/...`, plus the `https://share.gemini.google/...` short-link form since v1.7.0), ChatGPT (`https://chatgpt.com/share/...`, v1.6.0), and Google AI Mode (`https://share.google/aimode/...`, v1.8.0) via additional provider entries — see the `PROVIDERS` registry in [extractor.py](src/claude_chat_extractor/extractor.py).

**Key Use Case**: Continue Claude Desktop conversations beyond the 200k token limit by extracting chat history to markdown and uploading to a new session.

## Installation & Setup

```bash
# Install globally (available from any directory)
pip install git+https://github.com/dzivkovi/claude-chat-extractor.git
patchright install chromium

# Or for development (editable mode)
pip install -e .
patchright install chromium

# Update to latest
pip install --upgrade git+https://github.com/dzivkovi/claude-chat-extractor.git
```

## Running the Tool

```bash
# Basic usage
claude-chat-extractor https://claude.ai/share/CHAT_ID

# Custom output file
claude-chat-extractor CHAT_URL -o my_conversation.md

# PDF format
claude-chat-extractor CHAT_URL -f pdf

# As Python module
python -m claude_chat_extractor https://claude.ai/share/CHAT_ID

# Keep intermediate files for debugging
claude-chat-extractor CHAT_URL --keep-artifacts --keep-html
```

## Code Architecture

### Package Structure

```
src/claude_chat_extractor/
├── __init__.py         # Package exports: fetch_chat, consolidate_markdown
├── __main__.py         # Module entry point (python -m)
└── extractor.py        # All core functionality
```

### Core Components ([extractor.py](src/claude_chat_extractor/extractor.py))

**`PROVIDERS` registry** — module-level dict mapping provider key (`'claude'`, `'gemini'`, `'chatgpt'`, `'aimode'`) to a config with `url_prefixes` (a tuple — one provider can own several share domains, e.g. Gemini's `gemini.google.com/share/` plus the `share.gemini.google/` short links), `extract_messages` callable, and display `label`. This is the extension point for new providers: add one entry with the right URL prefixes and a `_extract_messages_<provider>` function. A URL matching no registered prefix falls back to the Claude extractor — which finds nothing on foreign DOMs and yields 0 messages, so keep prefixes current.

**`fetch_chat(url, format_type, work_dir, keep_html, provider='claude')`**

- Launches headless=False Chrome via Patchright (falls back to Playwright)
- Navigates to the share URL with manual CAPTCHA handling
- Waits for user input to confirm page load
- Dispatches to `PROVIDERS[provider]['extract_messages']` for message extraction
- Dispatches to `PROVIDERS[provider]['extract_metadata']` for chat title + creation-date extraction; result is enriched by `_enrich_metadata()` (parses Gemini date strings to ISO, decodes ChatGPT URL hex when applicable) and returned under the `chat_metadata` key
- Extracts code artifacts from `<pre><code>` blocks (shared across providers). Fence language comes from a `language-*` class when present (Claude/ChatGPT), else from Gemini's `<code-block>` header label, validated against a conservative charset so Angular class soup never becomes a fence language
- Saves intermediate files: `conversation.json`, `artifact_code_*.{ext}`, optionally `chat_complete.html`
- Returns metadata dict with message count, artifact count, `chat_metadata`, and optionally `pdf_path`

**Provider-specific extraction shapes** — *structurally different, not just different selectors*:

- **Claude** (`_extract_messages_claude`): iterates a flat list of `[data-test-render-count]` containers and detects role per element via `.font-user-message` / `className.includes('user')`.
- **Gemini** (`_extract_messages_gemini`): since v1.9.2 reads the December 2026 layout: `<section data-test-id="user-query">` / `<section data-test-id="model-response">` in document order. Class names there are build artifacts, so select only on `data-*`, roles and tags. Skip `[data-hide-from-message-actions]` (Gemini's own marker for UI bits it leaves out of "Copy response"); formulas come from `data-math`; code language is the `aria-label` of the `role="region"` around each `<pre>`; uploads are siblings of `[data-testid="user-prompt-bubble"]`. When no such section exists, the pre-December 2026 layout is read instead: iterates `<share-turn-viewer>` custom elements, each containing one `<user-query-content>` (user side) and one `<response-container> message-content` (model side). Strips the leading `"You said"` accessibility-label prefix from `user-query-content.innerText`. Since v1.7.0 the model side is serialized DOM→markdown (headings, lists, blockquotes, tables, links, inline code, `<code-block>` fences with their language label) instead of read via `innerText`, with Gemini UI decoration (`sources-carousel-inline`, `source-footnote`, `follow-up`, buttons, icons) skipped; user-side `<user-query-file-preview>` attachments are appended to the user message as `[Attachment: <name>]` / `[Attached image: <url>]` manifest lines (share pages never expose attachment contents).

- **ChatGPT** (`_extract_messages_chatgpt`): since v1.9.3 reads the December 2026 layout: `ol[data-conversation-transcript] > li[data-message-role]`, answer in `[data-assistant-markdown]`. Answers are either plain HTML or "DIL" components (`data-d-component` = card, row, badge, caption, checkbox, image, svg); in DIL, bold exists only as a CSS class, so it is read from the computed font weight (600 in text, 500 in table cells). Never select on class names. Citation chips have no `href`: their URLs come from the embedded JSON (`script#octane-conversation-transcript`), matched by order and checked by name, so a chip that does not match gets no link. For plain answers they are the `grouped_webpages` references; for DIL answers the `Cite` entries of `componentResults`, ordered by `dil.constants`. Do not use the JSON's `fallbackMarkdown` as the text: it loses links in tables, checklists and diagrams. Follow-up suggestions (`source: receiver_followups*`) are injected for the viewer and removed. When the list is absent, the older `[data-message-author-role]` layout is read.

- **Google AI Mode** (`_extract_messages_aimode`): the share link 302-redirects to a plain `google.com/search?...&udm=50` page, so there is no share DOM at all. Turns are read from two markers alternating in document order: `<h2>You said: <query></h2>` (user) and `<div data-subtree="aimc">` (assistant). The answer is serialized DOM→markdown from the `[data-container-id="main-col"]` sub-container, which excludes the `rhs-col` sources carousel. Skip rules are semantic, never class-based (Google's classes are rotating build artifacts): `role="dialog"` (the per-answer share widget), `aria-hidden="true"`, computed `display:none`/`visibility:hidden` (the collapsed feedback panel and "Show all" toggles), plus tag names (button, svg, textarea, aside, img). AI Mode's section titles are ARIA headings (`<div role="heading" aria-level="3">`), promoted to markdown headings. `<span data-subtree="aimfl">` must NOT be skipped — despite looking like a wrapper it holds the answer's real first line. Links and lineage: logged-out viewers (the CLI's own browser profile) get relative `/goto?url=<opaque token>` redirectors on almost every citation, not real URLs, and the token cannot be decoded locally. The provider's `postprocess` hook (`_resolve_aimode_links`, run while the browser is still open) asks Google for each distinct redirect with redirects turned off and reads the `Location` header, so the export carries the real destination (YouTube links keep their `&t=` timestamp); an unresolved link stays as the clickable redirect. Inline citation chips are text-less `<a>` tags named only by `aria-label` ("Medium · Sanjeeb Panda") and are written as `[label](url) +N`. Each answer gets a numbered **Sources** list read from its `rhs-col` carousel, ignoring visibility on purpose because "Show all" hides most cards with `display:none`. Also skipped: screen-reader-only clip spans (`[Highlight start]`/`[Highlight end]`), `role="button"` pills ("+3"), and empty `<li>`; an answer Google renders twice back to back is collapsed to one copy. Metadata: the `<h1>` reads "AI Mode Conversation: <first query>" and the prefix is stripped; no chat date exists on the page, so the filename date falls back to today.

**`consolidate_markdown(url, messages, artifacts, output_file, assistant_label='Claude')`**

- Builds a single markdown file with metadata header, artifact TOC, conversation text with role labels (`👤 User` / `🤖 {assistant_label}`), and embedded artifact code blocks
- Default cleanup: removes individual artifact files unless `--keep-artifacts`

**`main()`**

- CLI entry point with argparse; adds `--provider {claude,gemini,chatgpt,aimode}` flag
- Auto-detects provider from URL hostname when `--provider` is omitted (falls back to `claude` if no prefix matches)
- URL validation uses the selected provider's `url_prefix` — warns but does not block
- Orchestrates: fetch → consolidate (for markdown) or fetch → move PDF
- After a markdown run, `_incomplete_parts()` warns about content that is only partly exported. Extractors signal it with a bracketed line in the message text (`[Diagram: ...]`, `[Image: ...]`, `[Attachment: ...]`, `[Not exported: ...]`), so a new kind needs a marker plus a line in that function. `--keep-diagrams` writes the SVG source in `message['diagrams']` next to the output file (ChatGPT only) (v1.10.0)
- Markdown runs with 0 messages exit 1, print the page's own text, and write no output file (v1.9.2)

**`consolidate_markdown(work_dir, output_file, keep_artifacts)`** ([extractor.py:178-287](src/claude_chat_extractor/extractor.py#L178-L287))
- Reads `conversation.md` and all `artifact_code_*.*` files
- Builds single markdown file with:
  - Metadata header (source URL, message count, artifact count)
  - Table of contents with artifact links
  - Full conversation text
  - All code artifacts embedded in fenced code blocks
- Default cleanup: removes individual artifact files unless `--keep-artifacts`

**`main()`** ([extractor.py:289-422](src/claude_chat_extractor/extractor.py#L289-L422))
- CLI entry point with argparse
- Validates URL format (expects `https://claude.ai/share/...`)
- Orchestrates: fetch → consolidate (for markdown) or fetch → move PDF
- Default outputs: `consolidated_chat.md` or `chat.pdf`
- Default work directory: `consolidated_chat/`

## Development Workflow

### Testing Changes

Since this is a browser automation tool, testing requires:
1. A valid Claude shared chat URL
2. Running the tool end-to-end
3. Verifying output markdown quality

```bash
# Run with a test URL
claude-chat-extractor https://claude.ai/share/TEST_CHAT_ID

# Keep intermediate files to inspect
claude-chat-extractor CHAT_URL --keep-artifacts --keep-html
```

### Debugging

- Use `--keep-html` to inspect the raw HTML extraction
- Use `--keep-artifacts` to see individual artifact files before consolidation
- Check `consolidated_chat/conversation.json` for message extraction data
- Playwright runs in headless=False mode, so you can see browser interactions

## Key Dependencies

- **patchright>=1.50.0**: Patched Playwright fork that bypasses Cloudflare bot detection
- Falls back to `playwright` if patchright is not installed
- Requires Chrome installed on the system (uses `channel="chrome"`)
- Browser profile persisted at `~/.claude-chat-extractor/browser_profile/`

## Output Files

**Default workflow** (markdown format):
- Working directory: `consolidated_chat/`
- Intermediate: `conversation.json`, `conversation.md`, `artifact_code_*.{ext}`
- Final output: `consolidated_chat.md` (single consolidated file)
- Cleanup: Intermediate files deleted unless `--keep-artifacts` specified

**PDF workflow**:
- Working directory: `consolidated_chat/`
- Output: `chat.pdf` (or custom path via `-o`)
- No consolidation step (PDF is final output)

## Important Behavioral Notes

- Browser runs in non-headless mode to allow CAPTCHA handling
- Uses persistent browser context to preserve Cloudflare `cf_clearance` cookies across runs
- With Patchright, uses real Chrome instead of bundled Chromium to avoid bot fingerprinting
- Auto-detects Cloudflare challenge pages and waits for resolution
- User must press Enter after CAPTCHA/page load confirmation
- URL validation warns if the URL matches none of the registered provider prefixes (any of them passes silently)
- Message extraction filters out elements with <10 characters
- Code artifacts require ≥50 characters to be extracted
- All file I/O uses UTF-8 encoding explicitly
