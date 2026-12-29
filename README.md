# claude-chat-extractor

Extend your Claude Desktop context. Continue conversations beyond 200k tokens.

## The Problem

Claude Desktop conversations hit a context limit. When you reach 200k tokens, you can't continue in the same chat.

## The Solution

Extract your conversation to markdown (75% smaller), upload to a new chat, and continue seamlessly.

## Quick Start

```bash
# 1. Install (requires Chrome browser on your system)
pip install git+https://github.com/dzivkovi/claude-chat-extractor.git
patchright install chromium

# 2. Extract your conversation (browser will open, complete CAPTCHA if needed)
claude-chat-extractor https://claude.ai/share/CHAT_ID

# 3. The tool prints the resume prompt when done. Open a new Claude Desktop chat,
#    attach consolidated_chat.md, and paste the prompt.
```

Your 200k token conversation becomes ~50k tokens (75% reduction) while preserving all content and code artifacts.

**Note:** This tool extracts from Claude shared chat URLs and is designed for continuing conversations in Claude Desktop. Gemini share URLs (`gemini.google.com/share/...` and the short-link form `share.gemini.google/...`) are also supported — see [Gemini support](#gemini-support-experimental) below. ChatGPT (`chatgpt.com/share/...`) and Google AI Mode (`share.google/aimode/...`) are supported too — see [Google AI Mode support](#google-ai-mode-support-experimental).

## What's new in v1.9

**v1.10.0: the tool tells you what it could not fully export.** After a ChatGPT or Gemini run it lists drawings, images, uploaded files and embedded items that are only partly in the file. For ChatGPT drawings, add `--keep-diagrams` to save the original pictures as `.svg` files next to the markdown, linked where they appear. They stay pictures: the tool does not convert them to Mermaid, because it would have to guess which boxes are connected.

**v1.9.3: ChatGPT works again after OpenAI's share-page redesign.** v1.9.2 stopped with "No messages found" on ChatGPT links because the page markup changed. v1.9.3 reads the new page and keeps more of it: headings, bold, lists, tables, checklists and code blocks come out as markdown, citations carry their real links plus a numbered Sources list under each answer, and diagrams keep their text labels. The "If you want, I can" suggestions ChatGPT adds for whoever opens the link are left out, because they are not part of the chat.

**v1.9.2: Gemini works again after Google's share-page redesign.** Google rebuilt the Gemini share page in December 2026, so v1.9.1 found no messages and still reported success with an empty file. v1.9.2 reads the new page, including code blocks with their language, tables, formulas (as LaTeX), generated images and the names of uploaded files. For any provider, a run that finds no messages now stops with an error, shows what the page says (for example "This shared link isn't available") and writes no file.

**v1.9.1: safer link handling.** Cited page titles are escaped so they cannot inject HTML, link targets cannot break markdown, a Google "unusual traffic" or consent page is never saved as a source, and link lookups are time-bounded so a dead network cannot stall a run. Exports from a healthy run are unchanged.

**v1.9.0: Google AI Mode exports now keep their source links.** Google started hiding search-result URLs behind `/goto` redirects for visitors who are not signed in, so v1.8.0 exports had the answer text but none of the links. v1.9.0 resolves each redirect to the real URL, writes inline citations as named links, and adds a numbered Sources list under every answer, so a conversation handed to another model keeps its full trail back to the cited pages. Details in [Google's `/goto` links](#googles-goto-links-why-v180-exports-had-no-links). Link handling is locked down: only real Google redirect addresses are ever contacted, and only `http`/`https` links reach the markdown. Claude, Gemini and ChatGPT extraction is unchanged.

## Why Patchright? (Cloudflare Bot Detection)

In early 2025, Anthropic adopted stronger Cloudflare bot detection on `claude.ai`, including Turnstile challenges and CDP (Chrome DevTools Protocol) fingerprinting. This was in response to large-scale scraping activity, where third-party AI providers were using proxies and automated browsers to harvest training data from Claude conversations.

These security improvements broke the original Playwright-based extractor. Standard Playwright is trivially detectable because:

1. **CDP leak**: Playwright sends a `Runtime.enable` command over the Chrome DevTools Protocol. Cloudflare's detection checks for this specific signal.
2. **`navigator.webdriver` flag**: Playwright's bundled Chromium sets `navigator.webdriver=true`, a standard automation indicator.
3. **Bundled Chromium fingerprint**: Playwright ships its own Chromium build with a distinct fingerprint that differs from a real Chrome installation.

**Patchright** is a drop-in Playwright fork that patches these leaks at the C++ level, making the browser indistinguishable from a manually-opened Chrome window. Combined with a **persistent browser context** (cookies survive between runs), the tool now:

- Uses your real installed Chrome (`channel="chrome"`) instead of bundled Chromium
- Patches the `Runtime.enable` CDP leak at the protocol level
- Stores browser profile and cookies at `~/.claude-chat-extractor/browser_profile/`
- Preserves Cloudflare `cf_clearance` cookies, so you solve CAPTCHA once and skip it on future runs

### About the Yellow Warning Bar

When Chrome opens, you may see a yellow bar saying:

> "You are using an unsupported command-line flag: --disable-blink-features=AutomationControlled"

**This is expected and beneficial.** That flag is a stealth measure injected by Patchright to prevent `navigator.webdriver` detection. The warning is purely cosmetic — Chrome shows it for any non-standard flag. Do not attempt to suppress it, as doing so would disable the stealth feature and cause Cloudflare to block access.

## Installation

```bash
# Install globally (available from any directory)
pip install git+https://github.com/dzivkovi/claude-chat-extractor.git

# Install Patchright browser (requires Chrome installed on system)
patchright install chromium
```

This installs the `claude-chat-extractor` command globally in your Python environment. You can run it from any directory — the current working directory does not matter.

### Check which version you have

```bash
claude-chat-extractor --version
```

Prints the installed version and description, for example:

```text
claude-chat-extractor 1.10.0
Extract and consolidate shared Claude, Gemini, ChatGPT, and Google AI Mode conversations
```

This is the fastest way to confirm an upgrade landed, or to report what you're running when filing a bug.

### Updating to the latest version

When new commits are pushed to `main`, rerun the install with the `--upgrade` flag — pip will re-fetch the repo from GitHub and replace your existing installation in place:

```bash
pip install --upgrade git+https://github.com/dzivkovi/claude-chat-extractor.git
```

Then verify the new version:

```bash
claude-chat-extractor --version
```

Without `--upgrade`, pip sees the package is "already installed" and does nothing, so the flag is load-bearing — it's what makes the command re-install instead of skip.

### Pinning to a specific release

If you want to lock to an exact version (for reproducibility, or to roll back after a bad release), append `@<tag>` to the install URL:

```bash
# Install exactly v1.2.0 regardless of what's on main
pip install git+https://github.com/dzivkovi/claude-chat-extractor.git@v1.2.0
```

Tag names come from the project's git tags; see `git tag -l` in the repo or the [GitHub releases page](https://github.com/dzivkovi/claude-chat-extractor/tags).

### Development Install

If you're contributing or modifying the code:

```bash
git clone https://github.com/dzivkovi/claude-chat-extractor.git
cd claude-chat-extractor
pip install -e .   # editable mode — changes take effect immediately
patchright install chromium
```

### First Run

On the first run (or after clearing your browser profile), you may need to solve a Cloudflare CAPTCHA manually in the browser window. Once solved, the `cf_clearance` cookie is saved and subsequent runs should pass through automatically.

If you get stuck on "Performing security verification" indefinitely, delete the browser profile to start fresh:

```bash
# Linux/macOS
rm -rf ~/.claude-chat-extractor/browser_profile

# Windows
rmdir /s /q %USERPROFILE%\.claude-chat-extractor\browser_profile
```

## Usage

```bash
# Basic usage — produces consolidated_chat.md (no temp folders)
claude-chat-extractor https://claude.ai/share/CHAT_ID

# Custom output file
claude-chat-extractor CHAT_URL -o my_conversation.md

# PDF format (for human reading)
claude-chat-extractor CHAT_URL -f pdf

# As Python module
python -m claude_chat_extractor https://claude.ai/share/CHAT_ID

# Keep intermediate files for debugging
claude-chat-extractor CHAT_URL --keep-artifacts --keep-html
```

## Gemini support (experimental)

In addition to Claude, the tool can extract shared Gemini conversations from `https://gemini.google.com/share/...` URLs, as well as the short links (`https://share.gemini.google/...`) that Gemini's "Copy link" button now hands out. The provider is auto-detected from the URL hostname — no extra flag required:

```bash
# Auto-detected as Gemini from the hostname
claude-chat-extractor https://gemini.google.com/share/ee483c76e7a5

# Short-link form works the same (redirects to the URL above)
claude-chat-extractor https://share.gemini.google/AbCdEf123456

# Or force a provider explicitly
claude-chat-extractor --provider gemini https://gemini.google.com/share/ee483c76e7a5
```

The output format is identical for both providers — the assistant's role label in the markdown reflects which AI answered (`🤖 **Claude**` vs `🤖 **Gemini**`).

**Gemini responses keep their markdown structure (v1.7.0+).** Instead of flattening the rendered page to plain text, the extractor serializes Gemini's response DOM back to markdown: headings, bold/italic, numbered and bulleted lists, blockquotes, tables, links, inline code, and code blocks with their language labels (` ```bash `, ` ```python `, …) all survive. Gemini UI decoration — source-citation chips, follow-up suggestion pills, copy buttons — is stripped instead of leaking into the transcript.

**File attachments are surfaced, not silently dropped (v1.7.0+).** Share pages don't expose uploaded file contents, but each user-side attachment now appears in the transcript as a manifest line: named file chips as `[Attachment: <name>]`, uploaded images as `[Attached image: <googleusercontent-url>]` (the URL remains fetchable from the share page's CDN).

**Why "experimental":** Google publishes no contract for the markup of Gemini's share pages and does change it: the December 2026 redesign replaced every element the extractor relied on. The extractor now reads the `data-test-id="user-query"` and `data-test-id="model-response"` sections, and falls back to the older layout when they are absent. If a Gemini run stops with "No messages found" while the chat is visible in the browser, file an issue — the fix is a selector update in the `PROVIDERS` registry in [src/claude_chat_extractor/extractor.py](src/claude_chat_extractor/extractor.py).

## Google AI Mode support (experimental)

Google AI Mode conversations shared with the in-app "Share" button produce `https://share.google/aimode/<id>` links. Those are supported as of v1.8.0 and auto-detected from the hostname:

```bash
claude-chat-extractor https://share.google/aimode/zqeu8h16N68vKvVTe
```

**This one is structurally different from the other three providers.** A `share.google/aimode/...` link 302-redirects to an ordinary `https://www.google.com/search?...&udm=50` results page — there is no dedicated share DOM. The extractor reads the turn structure from two markers that alternate in document order: the a11y heading `<h2>You said: <query></h2>` for each user turn, and `<div data-subtree="aimc">` ("AI Mode content") for each answer.

Two consequences worth knowing:

- **Only the `share.google/aimode/` form is auto-detected.** If you paste the post-redirect `google.com/search?...` URL instead, the mode lives in a query parameter (`udm=50`) that prefix matching cannot see, so pass `--provider aimode` explicitly.
- **No chat date exists anywhere on the page,** so the filename date falls back to the day you ran the tool (same as Claude).

Answers are serialized DOM → markdown, so tables, nested lists, bold/italic, links and section headings survive. AI Mode marks its section titles as ARIA headings (`<div role="heading" aria-level="3">`) rather than `<h3>`, and those become real markdown headings. Live UI is stripped rather than transcribed: the per-answer share widget (`role="dialog"` with its "Share public link" heading and copy box), the collapsed feedback panel (rating chips plus the Google privacy blurb), screen-reader-only "[Highlight start]" markers, and the "N sites" pill. An answer Google renders twice in a row is written once.

**Source links (v1.9.0).** Every citation is kept, so an export carries the full trail back to the pages Google drew on:

- Inline citation chips become links named after the source, e.g. `[Medium · Sanjeeb Panda](https://medium.com/...) +2`, where `+2` is the number of further sources the chip folds away.
- Each answer ends with a numbered **Sources** list read from the `rhs-col` carousel, including the cards hidden behind "Show all".
- When the browser is not signed in to Google, almost every link on the page is a `/goto?url=<token>` redirect whose token only Google can decode. The tool asks Google where each one points (with redirects turned off, so the target site is never visited) and writes the real URL; YouTube links keep their `&t=` timestamp. A link that cannot be resolved is kept as the redirect, which still works when clicked, and the run prints how many.
- Safety: the tool only contacts addresses that are exactly `https://www.google.<country>/goto` or `/url`, so a lookalike host such as `www.google.evil.com` is never contacted. Only `http` and `https` links are written to the markdown; `javascript:`, `data:` and other link types are dropped in any letter case, so an export cannot carry a link that runs code when clicked. Cited page titles are escaped, so a title cannot inject HTML. If Google answers a redirect with its own "unusual traffic" or consent page, the link is kept as the redirect rather than saved as a source. Lookups stop after 3 failures in a row or 60 seconds in total, so a dead network cannot stall the run, and they are skipped for PDF output.

### Google's `/goto` links (why v1.8.0 exports had no links)

Google now hides the real destination of search links from visitors who are not signed in. Instead of `https://medium.com/...`, the page carries `/goto?url=<token>`, and the token cannot be decoded outside Google. This is not specific to AI Mode. One query compared side by side in December 2026:

| Google page | Not signed in | Signed in |
| --- | --- | --- |
| Web results | 40 of 40 links are `/goto` | 0 `/goto` (direct links) |
| "Web" tab (`udm=14`) | 19 of 19 `/goto` | not compared |
| News | 9 of 9 `/goto` | not compared |
| AI Overview on a normal search | 15 `/goto` | 15 direct |
| AI Mode share page | 87 of 108 `/goto` | all direct |

The extractor's browser profile is not signed in to Google, so v1.8.0 saw only redirects and kept the link text without its URL. It also dropped the citation chips, which have no visible text. v1.9.0 resolves the redirects and keeps every citation, as described above. If you sign in to Google once in the extractor's browser window, Google serves direct links and the resolve step has nothing to do. Either way works.

**Why "experimental":** every CSS class on a Google search page is an obfuscated build artifact that rotates without notice, so the skip rules here are deliberately semantic (tag name, `role`, `aria-hidden`, computed visibility) rather than class-based. Even so, Google can rename `data-subtree="aimc"` or restructure the turn markers at any time. If a run returns 0 messages, the fix is in `_extract_messages_aimode` in [src/claude_chat_extractor/extractor.py](src/claude_chat_extractor/extractor.py).

## How to Continue a Conversation

1. **Share your chat** - Click share button in Claude Desktop
2. **Extract** - Run `claude-chat-extractor https://claude.ai/share/CHAT_ID`
3. **Continue** - The tool prints the resume prompt when done:

   Open a new Claude Desktop chat, attach `consolidated_chat.md`, and paste:

   ```text
   Continuing from previous session. Context attached. Continue from where we left off.
   ```

## Output

Creates a single markdown file containing:

- Metadata header (source URL, message count, artifact count)
- Complete conversation text with role markers
- All code artifacts embedded in fenced code blocks
- Table of contents for artifact navigation

Format optimized for LLM consumption. No intermediate folders created by default.

### Auto-named output files (v1.3.0+)

When you don't pass `-o`, the tool extracts the chat title from the share page and renames the output file accordingly:

```text
consolidated_chat-<YYYY-MM-DD>-<provider>-<chat_title_slug>.md
```

Example outputs:

```text
consolidated_chat-2026-04-08-gemini-Deciphering_Project_Plan_Notes.md
consolidated_chat-2026-05-03-claude-Personal_AI_Agents_in_2026_Convergence.md
```

This means you can run multiple extractions in the same folder in parallel without one overwriting another — different chats produce different filenames automatically. If a name collides anyway (same chat re-extracted, or two chats that auto-titled identically), the second write gets a `_1`, `_2`, … suffix.

**Provider component is derived from the URL, not the registry.** Whatever the leftmost label of the hostname is (lowercased, with leading `www.` and `share.` stripped) becomes the provider slug in the filename:

```text
https://claude.ai/share/...          →  claude
https://chatgpt.com/share/...        →  chatgpt
https://gemini.google.com/share/..   →  gemini
https://share.gemini.google/...      →  gemini
https://share.google/aimode/...      →  google
```

This decouples the filename from internal extractor selection — pointing the tool at a `chatgpt.com` URL produces a `chatgpt`-prefixed file even when the actual extraction is handled by a fallback strategy.

**Date precedence per provider:**

- **Gemini** — uses the "Created with Pro April 8, 2026 at 07:24 PM" line from the share page header. This is the **actual chat-creation date.**
- **ChatGPT** — decodes the Unix timestamp from the first 8 hex chars of the share URL (UUID v8 format). This is the **share-creation moment**, ≈ chat-end time for short chats.
- **Google AI Mode** — the shared search page carries no chat date at all, so the date falls back to **today** (when you ran the tool).
- **Claude** — Anthropic strips chat dates from share pages (verified across multiple URLs), so the date falls back to **today** (when you ran the tool). Filenames will still be unique because the chat title differs, but the date won't reflect when the conversation actually happened.
- The filename is sanitized for **NTFS / Microsoft Windows**: invalid characters (`< > : " / \ | ? *`) become underscores, runs of underscores collapse to one, reserved device names (`CON`, `PRN`, `COM1`, …) get a leading underscore added, length is capped at 80 chars for the title slug.

If you'd rather keep the old `consolidated_chat.md` filename, pass `-o consolidated_chat.md` explicitly — the auto-rename only fires when `-o` is omitted.

### Overriding only the title portion with `--slug`

Sometimes the chat title extracted from the page is missing, truncated, or just unhelpful — especially when the share page hides the title (e.g., a ChatGPT URL run through the fallback extractor). The `--slug` flag lets you replace just the title component of the auto-generated filename while keeping the date and provider auto-derived:

```bash
claude-chat-extractor https://chatgpt.com/share/69f75637-87c4-83ea-bbb6-c2a5a0e2e2ec \
  --slug "3. AI Harness Terminology Explained"
# → consolidated_chat-2026-05-03-chatgpt-3._AI_Harness_Terminology_Explained.md
```

Whatever string you pass is run through the same Windows-safe sanitizer as auto-extracted titles (invalid chars → `_`, length cap at 80, reserved-name protection). When `--slug` is omitted, the tool falls back to the page-extracted title, then to `untitled` if nothing usable is available. `--slug` is ignored when `-o` is given (an explicit output path takes precedence over any auto-naming).

## Arguments

```text
positional:
  url                      Share URL (Claude, Gemini, ChatGPT, or Google AI Mode)

optional:
  -V, --version            Print installed version and description, then exit
  -o, --output PATH        Output file path. If omitted, the tool auto-names
                           the file from the chat title and date (see "Output").
  -f, --format FORMAT      markdown (default) or pdf
  -w, --work-dir PATH      Working directory for intermediate files
                           (only created when needed)
  --keep-artifacts         Save individual artifact files to work dir
  --keep-html              Save intermediate HTML to work dir
  --keep-diagrams          Save ChatGPT drawings as .svg next to the markdown
  --provider {claude,gemini,chatgpt,aimode}
                           AI provider (auto-detected from URL hostname)
  --slug TEXT              Override the title portion of the auto-generated
                           filename (sanitized for Windows). Ignored if -o is given.
```

## Requirements

- Python 3.8+
- Chrome browser (installed on your system)
- Patchright (stealth Playwright fork, installed automatically as dependency)

## Troubleshooting

| Symptom | Cause | Fix |
| ------- | ----- | --- |
| Stuck on "Performing security verification" forever | Tainted browser profile or Cloudflare rate limit | Delete `~/.claude-chat-extractor/browser_profile/` and retry |
| Yellow warning bar in Chrome | Patchright stealth flag (expected) | Ignore it — this is a feature, not a bug |
| Chrome doesn't launch | Chrome not installed or not found | Install Chrome, or check it's on your PATH |
| `patchright` import error | Package not installed | Run `pip install patchright && patchright install chromium` |

## License

MIT
