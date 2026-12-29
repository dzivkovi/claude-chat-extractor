#!/usr/bin/env python3
"""
Claude Chat Extractor - Fetch and consolidate shared Claude chats

This tool extracts conversations and artifacts from Claude shared chat URLs,
with smart defaults for minimal, clean output optimized for LLM consumption.

Usage:
    claude-chat-extractor <CHAT_URL>
    claude-chat-extractor <CHAT_URL> --output my_chat.md
    claude-chat-extractor <CHAT_URL> --format pdf
"""

try:
    from patchright.sync_api import sync_playwright
    USING_PATCHRIGHT = True
except ImportError:
    from playwright.sync_api import sync_playwright
    USING_PATCHRIGHT = False
import argparse
import json
import re
import shutil
import time
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlparse
from xml.etree import ElementTree

# Single source of truth: pyproject.toml. importlib.metadata reads the
# installed package's metadata (populated by setuptools at build/install
# time). Fallback covers running extractor.py directly without install.
try:
    from importlib.metadata import PackageNotFoundError, metadata as _pkg_metadata

    _pkg_meta = _pkg_metadata("claude-chat-extractor")
    __version__ = _pkg_meta["Version"]
    __description__ = _pkg_meta["Summary"]
except (ImportError, PackageNotFoundError):
    __version__ = "1.10.0"
    __description__ = (
        "Extract and consolidate shared Claude, Gemini, ChatGPT, "
        "and Google AI Mode conversations"
    )


RESUME_PROMPT = (
    "Continuing from previous session. "
    "Context attached. "
    "Continue from where we left off."
)


# Windows-invalid path characters: < > : " / \ | ? * and control chars (0x00-0x1F).
# Trailing dots and spaces are also forbidden on NTFS, handled by .strip() below.
_WIN_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Reserved device names — case-insensitive, with or without extension.
_WIN_RESERVED_NAMES = (
    {'CON', 'PRN', 'AUX', 'NUL'}
    | {f'COM{i}' for i in range(1, 10)}
    | {f'LPT{i}' for i in range(1, 10)}
)

# Tombstone strings that providers leave inline where artifacts have
# been redacted from a share view. Claude's known phrasing is
# "Files hidden in shared chats" — we scan extracted message text for
# any of these and surface a warning so readers (and downstream LLMs)
# know to download attachments out-of-band.
_HIDDEN_FILES_TOMBSTONES = (
    'Files hidden in shared chats',
    'File hidden in shared chats',
)


def _detect_hidden_files(messages):
    """Return True if any extracted message contains an artifact-redacted
    tombstone string. Conservative literal match — no regex — to avoid
    false positives from messages that happen to discuss the topic."""
    if not messages:
        return False
    return any(
        any(t in (m.get('content') or '') for t in _HIDDEN_FILES_TOMBSTONES)
        for m in messages
    )


# Months for parsing Gemini's "Created with Pro April 8, 2026 at 07:24 PM"
_MONTH_NAMES = {
    'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5,
    'june': 6, 'july': 7, 'august': 8, 'september': 9, 'october': 10,
    'november': 11, 'december': 12,
}


def _windows_safe_slug(text, max_len=80):
    """Slugify a chat title into a filename component safe on Windows.

    Replaces invalid characters with underscores, collapses whitespace
    runs, strips leading/trailing punctuation that NTFS rejects, caps
    length, and avoids reserved device names like CON/PRN/COM1.
    """
    if not text:
        return ''
    s = _WIN_INVALID_CHARS_RE.sub('_', text)
    s = re.sub(r'\s+', '_', s.strip())
    # Collapse runs of underscores so we don't get ugly "Title__Subtitle"
    # when an invalid character sat next to a space.
    s = re.sub(r'_+', '_', s)
    # NTFS forbids trailing dots/spaces, and leading/trailing dashes
    # or underscores look ugly. Also strip leading/trailing "+" — Daniel
    # uses "+" as a personal importance marker on chat titles; it stays
    # in the metadata title but is dropped from the filename ("less is
    # more"). Only strips at the boundaries — a "+" mid-title (e.g.
    # "C++") is preserved.
    s = s.strip('._- +')
    if len(s) > max_len:
        s = s[:max_len].rstrip('._- ')
    # Reserved-name protection. The check is on the part before any dot
    # since "CON.md" is also reserved.
    base = s.split('.', 1)[0].upper()
    if base in _WIN_RESERVED_NAMES:
        s = '_' + s
    return s


def _gemini_iso_date_from_text(text):
    """Parse 'April 8, 2026 at 07:24 PM' (or similar) into 'YYYY-MM-DD'.

    Returns None if the text doesn't contain a recognizable English-month
    + day + year triple. Locale-sensitive by design — Gemini renders
    these in the user's UI language.
    """
    if not text:
        return None
    m = re.search(r'\b(\w+)\s+(\d{1,2}),?\s+(\d{4})\b', text)
    if not m:
        return None
    month = _MONTH_NAMES.get(m.group(1).lower())
    if not month:
        return None
    try:
        return f"{int(m.group(3)):04d}-{month:02d}-{int(m.group(2)):02d}"
    except ValueError:
        return None


def _provider_label_from_url(url):
    """Derive the filename's provider component from a URL hostname.

    Rule: take the leftmost label of the hostname, lowercased. Leading
    'www.' and 'share.' labels are stripped first — 'share' is a
    link-shortener subdomain (Gemini's short links live at
    share.gemini.google), not a provider name. So:
        https://claude.ai/share/...          -> 'claude'
        https://chatgpt.com/share/...        -> 'chatgpt'
        https://gemini.google.com/share/..   -> 'gemini'
        https://share.gemini.google/<id>     -> 'gemini'

    This decouples the filename from the PROVIDERS registry key, so a
    ChatGPT URL run with the (current, fallback) Claude extractor still
    gets filed under 'chatgpt' in the filename — matching the URL the
    user actually pointed at.
    """
    if not url:
        return None
    try:
        host = (urlparse(url).hostname or '').lower()
    except (ValueError, AttributeError):
        return None
    if host.startswith('www.'):
        host = host[4:]
    labels = host.split('.')
    if labels and labels[0] == 'share' and len(labels) > 1:
        labels = labels[1:]
    if not labels:
        return None
    return labels[0] or None


# Display capitalization for provider names with non-trivial casing.
# Anything not in this dict gets `.title()`-cased — fine for 'claude',
# 'gemini', and any single-word provider, wrong for 'chatgpt' which
# would otherwise become 'Chatgpt'.
_PROVIDER_DISPLAY_LABELS = {
    'claude': 'Claude',
    'chatgpt': 'ChatGPT',
    'gemini': 'Gemini',
    # share.google/aimode/... -> hostname label 'google'. Gemini share
    # links keep their own 'gemini' label (share.gemini.google strips
    # only the leading 'share'), so this entry is AI Mode's alone.
    'google': 'Google AI Mode',
}


def _provider_display_label_from_url(url, fallback='AI'):
    """Human-friendly provider name for headers and role markers.

    Same source-of-truth as the filename label (URL hostname), but
    capitalized for places it shows up in prose: the markdown header's
    'Assistant:' field, the per-message '🤖 **{name}**' role marker,
    and the 'Provider:' line printed at the start of a run.
    """
    key = _provider_label_from_url(url)
    if not key:
        return fallback
    return _PROVIDER_DISPLAY_LABELS.get(key, key.title())


def _chatgpt_iso_date_from_url(url):
    """Decode the chat-creation date from a ChatGPT share URL.

    ChatGPT share IDs are UUID v8: the first 8 hex chars are the
    Unix timestamp (seconds, big-endian) of when the share link was
    created, which is approximately the chat-end time for short
    chats. Returns None if the URL doesn't match the share pattern.
    """
    if not url:
        return None
    m = re.search(r'/share/([0-9a-f]{8})', url)
    if not m:
        return None
    try:
        ts = int(m.group(1), 16)
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d')
    except (ValueError, OSError, OverflowError):
        return None


def _extract_chat_metadata_claude(page):
    """Extract chat title (and shared-by name, if visible) from Claude.

    Claude share pages render the chat title as the text inside
    <div class="truncate text-text-300">, prefixed with a leading
    "+" UI artifact that we strip. There is no chat-creation date
    available on the share page — Anthropic strips it.
    """
    return page.evaluate("""
        () => {
            const titleEl = document.querySelector('div.truncate.text-text-300');
            let title = titleEl ? (titleEl.innerText || '').trim() : '';
            // NOTE: a leading "+" is intentionally preserved — Daniel uses it
            // as a personal importance marker on chat titles. Do not strip.
            if (!title) {
                const h1 = document.querySelector('h1');
                title = h1 ? (h1.innerText || '').trim() : '';
            }
            const sharedByMatch = (document.body.innerText || '').match(/Shared by\\s+([^\\n]+)/);
            return {
                title: title,
                sharedBy: sharedByMatch ? sharedByMatch[1].trim() : null,
                createdRaw: null,
            };
        }
    """)


def _extract_chat_metadata_gemini(page):
    """Extract chat title and creation date from a Gemini share page.

    The conversation <header> (Dec 2026 layout; <.share-title-section>
    before that) contains the title, the share URL, then two date lines:
      "Created with [tier] April 8, 2026 at 07:24 PM"
      "Published April 11, 2026 at 07:02 PM"
    The tier can be several words ("Deeper analysis"), and the second
    line can start with a bullet.
    We capture the raw "Created" text and parse to ISO Python-side.
    """
    return page.evaluate("""
        () => {
            const section = document.querySelector(
                '[data-share-viewer-island-root] article header, .share-title-section');
            let title = '';
            let createdRaw = null;
            let publishedRaw = null;
            if (section) {
                const strongEl = section.querySelector('h1')
                    || section.querySelector('strong');
                title = strongEl ? strongEl.textContent.trim() : '';
                const lines = section.innerText.split('\\n').map(s => s.trim()).filter(Boolean);
                for (const line of lines) {
                    const cm = line.match(/^\\W*Created\\b.*?(\\w+\\s+\\d{1,2},?\\s+\\d{4}.*)$/);
                    if (cm) createdRaw = cm[1].trim();
                    const pm = line.match(/^\\W*Published\\s+(.+)$/);
                    if (pm) publishedRaw = pm[1].trim();
                }
            }
            if (!title) {
                const h1 = document.querySelector('h1');
                title = h1 ? (h1.innerText || '').trim() : '';
            }
            // NOTE: a leading "+" is intentionally preserved — Daniel uses it
            // as a personal importance marker on chat titles. Do not strip.
            return {
                title: title,
                createdRaw: createdRaw,
                publishedRaw: publishedRaw,
            };
        }
    """)


def _extract_chat_metadata_chatgpt(page):
    """Extract chat title from a ChatGPT share page.

    ChatGPT stamps the chat name into <title> as 'ChatGPT - <name>',
    so document.title is a clean source. The leading 'ChatGPT - '
    prefix (separator can be hyphen, en-dash, or em-dash depending on
    locale) is stripped so the title slug doesn't carry it.
    The chat-creation date is decoded from the URL hex prefix in
    _enrich_metadata — see _chatgpt_iso_date_from_url.
    """
    return page.evaluate("""
        () => {
            let title = (document.title || '').trim();
            // Strip "ChatGPT - " (or - or –) prefix if present
            title = title.replace(/^ChatGPT\\s*[-\\u2013\\u2014]\\s*/, '').trim();
            return {
                title: title,
                createdRaw: null,
            };
        }
    """)


def _enrich_metadata(provider, url, raw):
    """Normalize per-provider raw metadata into a unified shape.

    Returns: {'title': str, 'created_date': 'YYYY-MM-DD' or None, ...}
    The created_date is the chat-creation date when we can determine
    it (Gemini page header, ChatGPT URL hex), else None.

    ChatGPT date decoding follows the URL hostname rather than the
    registry key — same philosophy as the v1.4 label fix. So a
    chatgpt.com URL handled by the fallback Claude extractor still
    gets a correct chat-creation date in the filename.
    """
    raw = raw or {}
    title = (raw.get('title') or '').strip()
    created_date = None
    if provider == 'gemini':
        created_date = _gemini_iso_date_from_text(raw.get('createdRaw'))
    if not created_date and _provider_label_from_url(url) == 'chatgpt':
        created_date = _chatgpt_iso_date_from_url(url)
    return {
        'title': title,
        'created_date': created_date,
        'shared_by': raw.get('sharedBy'),
        'created_raw': raw.get('createdRaw'),
        'published_raw': raw.get('publishedRaw'),
    }


def _compute_auto_filename(
    provider, url, chat_metadata, format_type, output_dir,
    title_override=None,
):
    """Build a Windows-safe filename from chat metadata.

    Pattern: consolidated_chat-YYYY-MM-DD-<provider>-<title-slug>.<ext>
    Date precedence:
      1. chat_metadata['created_date'] if present (Gemini, ChatGPT)
      2. today's local date (Claude, or providers where date is missing)
    Title precedence:
      1. title_override (from --slug CLI flag) if non-empty — runs
         through the same Windows-safe slug sanitizer as extracted titles
      2. chat_metadata['title'] if non-empty (extracted from share page)
      3. literal "untitled" — keeps the filename parseable for
         downstream tools and grep
    Adds _1, _2, ... suffix on collision so parallel runs of
    different chats won't overwrite each other.
    """
    date = (chat_metadata or {}).get('created_date') or datetime.now().strftime('%Y-%m-%d')
    if title_override:
        title_slug = _windows_safe_slug(title_override) or 'untitled'
    else:
        title = (chat_metadata or {}).get('title') or ''
        title_slug = _windows_safe_slug(title) or 'untitled'
    ext = 'pdf' if format_type == 'pdf' else 'md'
    # Filename's provider component comes from the URL hostname, not
    # the PROVIDERS registry key — so a ChatGPT URL handled by the
    # fallback Claude extractor still files under 'chatgpt'.
    label = _provider_label_from_url(url) or provider
    base = f'consolidated_chat-{date}-{label}-{title_slug}'
    candidate = output_dir / f'{base}.{ext}'
    if not candidate.exists():
        return candidate
    for i in range(1, 1000):
        candidate = output_dir / f'{base}_{i}.{ext}'
        if not candidate.exists():
            return candidate
    return output_dir / f'{base}.{ext}'  # last-resort overwrite


def _launch_browser(p):
    """Launch a persistent browser context with stealth settings."""
    profile_dir = (
        Path.home() / ".claude-chat-extractor" / "browser_profile"
    )
    profile_dir.mkdir(parents=True, exist_ok=True)

    launch_kwargs = dict(
        user_data_dir=str(profile_dir),
        headless=False,
        no_viewport=True,
        chromium_sandbox=True,
    )
    if USING_PATCHRIGHT:
        launch_kwargs["channel"] = "chrome"

    context = p.chromium.launch_persistent_context(**launch_kwargs)
    page = (
        context.pages[0] if context.pages else context.new_page()
    )
    return context, page


def _wait_for_cloudflare(page):
    """Auto-detect and wait for Cloudflare challenge to resolve."""
    try:
        for _attempt in range(3):
            cf_challenge = (
                "challenges.cloudflare.com" in page.url
                or page.locator(
                    "text=Verifying you are human"
                ).count() > 0
            )
            if cf_challenge:
                print("   Cloudflare challenge detected, "
                      "waiting for resolution...")
                page.wait_for_url(
                    "**/share/**", timeout=120000
                )
                break
            page.wait_for_timeout(2000)
    except Exception:
        pass  # Fall through to manual prompt


def _extract_messages_claude(page):
    """Extract conversation messages from a Claude share page."""
    return page.evaluate("""
        () => {
            const messages = [];
            const messageContainers = document.querySelectorAll('[data-test-render-count]');

            messageContainers.forEach((el, i) => {
                const text = el.innerText || el.textContent;
                if (text && text.length > 10) {
                    let role = 'assistant';
                    if (el.className.includes('user') || el.querySelector('.font-user-message')) {
                        role = 'user';
                    }

                    messages.push({
                        index: i,
                        role: role,
                        content: text.trim()
                    });
                }
            });

            return messages;
        }
    """)


def _extract_messages_gemini(page):
    """Extract conversation messages from a Gemini share page.

    Since Dec 2026 a share page is a list of <section> elements marked
    data-test-id="user-query" / "model-response". Every class name is a
    build artifact, so only data-* attributes, roles and tag names are
    used. Gemini marks its own UI bits (list markers, menus, table
    dividers) with data-hide-from-message-actions, which keeps them out
    of its "Copy response" button; we skip the same elements.

    The previous layout (<share-turn-viewer> holding <user-query-content>
    and <message-content>) is still read when no such section exists, in
    case Google serves it again. There, "You said" is an a11y label
    concatenated into innerText — strip it.

    Responses are serialized DOM -> markdown rather than read via innerText:
    innerText flattens headings/lists/bold to plain text, drops code-fence
    languages, and leaks UI noise (source-citation chips, "Copy code"
    buttons, follow-up suggestion pills) into the transcript. The
    serializer walks the message DOM, emits markdown for the structural
    tags Gemini uses (h1-h6, p, ul/ol, blockquote, table, <code-block>
    with its language label, inline code, links, bold/italic), and skips
    Gemini's decoration elements entirely.

    User-side file attachments are surfaced as
    an "[Attachment: name]" / "[Attached image: url]" manifest appended to
    the user message — the share page doesn't expose file contents, but
    the image URLs (lh3.googleusercontent.com) remain fetchable and named
    file chips keep their filename.
    """
    return page.evaluate("""
        () => {
            // Gemini UI elements that must not leak into the transcript.
            const SKIP_TAGS = new Set([
                'sources-carousel-inline', 'source-footnote',
                'source-inline-chip', 'follow-up', 'elicitations',
                'tts-control-v2', 'button', 'mat-icon', 'gem-icon',
                'gem-icon-button', 'style', 'script', 'link-block',
                'chat-loading-animation', 'processing-state',
            ]);

            const fenceLang = (raw) => {
                const s = (raw || '').trim().toLowerCase().replace(/\\s+/g, '');
                return /^[a-z0-9_+#.-]{1,20}$/.test(s) ? s : '';
            };

            // The language name ("Bash", "Python") is the first bare text
            // node in the code-block header, outside <pre>.
            const codeBlockLabel = (cb) => {
                const walker = document.createTreeWalker(cb, NodeFilter.SHOW_ELEMENT);
                let el;
                while ((el = walker.nextNode())) {
                    if (el.closest('pre')) continue;
                    if (SKIP_TAGS.has(el.tagName.toLowerCase())) continue;
                    const own = [...el.childNodes]
                        .filter(n => n.nodeType === 3)
                        .map(n => n.textContent.trim())
                        .join('');
                    if (own) return fenceLang(own);
                }
                return '';
            };

            // Dec 2026 code block: one or more <pre>, each inside a region
            // whose aria-label is the language ("Python"). Blocks Gemini
            // ran itself carry a second <pre> with the program output.
            const islandCodeToMd = (cb) =>
                [...cb.querySelectorAll('pre')].map(pre => {
                    const isOutput = !!pre.querySelector('[data-testid^="code-output"]');
                    const region = pre.closest('[role="region"]');
                    const label = region ? region.getAttribute('aria-label') : '';
                    // "Code snippet" is Gemini's label for "no language".
                    const lang = isOutput || label === 'Code snippet'
                        ? '' : fenceLang(label);
                    return (isOutput ? '\\nCode output:\\n' : '')
                        + '\\n```' + lang + '\\n'
                        + pre.textContent.replace(/\\n+$/, '') + '\\n```\\n';
                }).join('');

            const codeBlockToMd = (cb) => {
                const pre = cb.querySelector('pre');
                const code = (pre ? pre.textContent : cb.textContent) || '';
                return '\\n```' + codeBlockLabel(cb) + '\\n'
                    + code.replace(/\\n+$/, '') + '\\n```\\n';
            };

            const tableToMd = (tbl) => {
                const rows = [...tbl.querySelectorAll('tr')].map(tr =>
                    [...tr.querySelectorAll('th,td')].map(c =>
                        serializeChildren(c).trim()
                            .replace(/\\|/g, '\\\\|')
                            .replace(/\\s*\\n\\s*/g, ' ')
                    )
                );
                if (!rows.length) return '';
                const lines = [
                    '| ' + rows[0].join(' | ') + ' |',
                    '| ' + rows[0].map(() => '---').join(' | ') + ' |',
                ];
                rows.slice(1).forEach(r => lines.push('| ' + r.join(' | ') + ' |'));
                return '\\n' + lines.join('\\n') + '\\n';
            };

            function serializeChildren(node) {
                return [...node.childNodes].map(serialize).join('');
            }

            function serialize(node) {
                if (node.nodeType === 3) {
                    return node.textContent.replace(/\\s+/g, ' ');
                }
                if (node.nodeType !== 1) return '';
                const tag = node.tagName.toLowerCase();
                if (SKIP_TAGS.has(tag)) return '';
                if (node.hasAttribute('data-hide-from-message-actions')) return '';
                // An SVG with several labels is a drawing; fewer is an icon.
                if (tag === 'svg') {
                    const texts = [...node.querySelectorAll('text, foreignObject')]
                        .map(t => t.textContent.replace(/\\s+/g, ' ').trim()).filter(Boolean);
                    return texts.length > 1
                        ? '\\n[Diagram: ' + texts.join(' | ') + ']\\n' : '';
                }
                if (['canvas', 'iframe', 'video', 'audio'].includes(tag)) {
                    return '\\n[Not exported: ' + tag + ']\\n';
                }
                // KaTeX renders each formula twice (MathML + visual HTML);
                // data-math holds the original LaTeX once.
                if (node.hasAttribute('data-math')) {
                    const tex = node.getAttribute('data-math').trim();
                    return tag === 'div'
                        ? '\\n$$\\n' + tex + '\\n$$\\n' : '$' + tex + '$';
                }
                if (node.dataset.testid === 'code-block') return islandCodeToMd(node);
                // Some answers are only a generated image; without this
                // line the whole turn would vanish from the export.
                if (node.dataset.testid === 'image-media-container') {
                    const img = node.querySelector('img');
                    const alt = img ? (img.getAttribute('alt') || '').trim() : '';
                    return '\\n[Image' + (alt ? ': ' + alt.replace(/\\s+/g, ' ') : '') + ']\\n';
                }
                if (tag === 'code-block') return codeBlockToMd(node);
                if (tag === 'table') return tableToMd(node);
                if (tag === 'br') return '\\n';
                if (tag === 'hr') return '\\n---\\n';
                if (tag === 'img') return '';

                const kids = () => serializeChildren(node);

                if (/^h[1-6]$/.test(tag)) {
                    const level = parseInt(tag[1], 10);
                    return '\\n' + '#'.repeat(level) + ' ' + kids().trim() + '\\n';
                }
                if (tag === 'p') return '\\n' + kids().trim() + '\\n';
                // A div holding bare text (an image caption) is its own block.
                if (tag === 'div' && [...node.childNodes].some(
                        n => n.nodeType === 3 && n.textContent.trim())) {
                    return '\\n' + kids().trim() + '\\n';
                }
                if (tag === 'blockquote') {
                    const inner = kids().trim().split('\\n')
                        .map(l => '> ' + l).join('\\n');
                    return '\\n' + inner + '\\n';
                }
                if (tag === 'ul' || tag === 'ol') {
                    const items = [...node.children]
                        .filter(c => c.tagName.toLowerCase() === 'li');
                    const first = tag === 'ol' ? node.start : 0;
                    // Continuation lines (nested lists included) are padded
                    // by the marker width at each level.
                    const lines = items.map((li, idx) => {
                        const marker = tag === 'ol' ? `${first + idx}. ` : '- ';
                        const pad = ' '.repeat(marker.length);
                        return marker + serializeChildren(li).trim()
                            .replace(/\\n{2,}(?=\\s*(?:-|\\d+\\.) )/g, '\\n')
                            .split('\\n')
                            .map((l, j) => j && l ? pad + l : l)
                            .join('\\n');
                    });
                    return '\\n' + lines.join('\\n') + '\\n';
                }
                if (tag === 'pre') {
                    return '\\n```\\n'
                        + (node.textContent || '').replace(/\\n+$/, '')
                        + '\\n```\\n';
                }
                if (tag === 'code') {
                    const t = (node.textContent || '').trim();
                    return t ? '`' + t + '`' : '';
                }
                if (tag === 'a') {
                    const href = node.getAttribute('href') || '';
                    const t = kids().trim();
                    if (!t) return '';
                    return href.startsWith('http') ? `[${t}](${href})` : t;
                }
                if (tag === 'b' || tag === 'strong') {
                    const t = kids().trim();
                    return t ? `**${t}**` : '';
                }
                if (tag === 'i' || tag === 'em') {
                    const t = kids().trim();
                    return t ? `*${t}*` : '';
                }
                return kids();
            }

            const toMarkdown = (root) =>
                serializeChildren(root)
                    .replace(/[ \\t]+\\n/g, '\\n')
                    .replace(/\\n{3,}/g, '\\n\\n')
                    .trim();

            const messages = [];

            // Uploads sit next to the prompt bubble: images as <img>, files
            // as a name plus an optional status ("This file has been removed").
            const attachmentLines = (section) => {
                const bubble = section.querySelector('[data-testid="user-prompt-bubble"]');
                const actions = section.querySelector('[data-testid="user-turn-actions"]');
                const anchor = bubble || actions;
                const row = anchor ? anchor.parentElement : section;
                const lines = [];
                for (const el of row.children) {
                    if (el === bubble || el === actions) continue;
                    const imgs = [...el.querySelectorAll('img')];
                    imgs.forEach(img => lines.push(
                        '[Attached image: ' + (img.getAttribute('src') || '') + ']'));
                    const parts = [];
                    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                    let n;
                    while ((n = walker.nextNode())) {
                        const t = n.textContent.trim();
                        if (t && !n.parentElement.closest('[aria-hidden="true"],style')) {
                            parts.push(t);
                        }
                    }
                    if (parts.length) {
                        lines.push('[Attachment: ' + parts.join(' - ') + ']');
                    }
                }
                return lines;
            };

            const sections = document.querySelectorAll(
                '[data-test-id="user-query"], [data-test-id="model-response"]');
            sections.forEach((section, i) => {
                const isUser = section.dataset.testId === 'user-query';
                let text;
                if (isUser) {
                    const el = section.querySelector('[data-testid="user-prompt-content"]');
                    text = [
                        el ? (el.innerText || '').replace(/\\n{3,}/g, '\\n\\n').trim() : '',
                        attachmentLines(section).join('\\n'),
                    ].filter(Boolean).join('\\n\\n');
                } else {
                    text = toMarkdown(
                        section.querySelector('[data-model-response-turn-id]') || section);
                }
                if (text) {
                    messages.push({
                        index: i,
                        role: isUser ? 'user' : 'assistant',
                        content: text,
                    });
                }
            });
            if (sections.length) return messages;

            // Layout before Dec 2026.
            const turns = document.querySelectorAll('share-turn-viewer');

            turns.forEach((turn, i) => {
                const userEl = turn.querySelector('user-query-content');
                if (userEl) {
                    let text = (userEl.innerText || '')
                        .replace(/^You said\\s+/, '')
                        .trim();
                    const attachments =
                        [...turn.querySelectorAll('user-query-file-preview')]
                        .map(p => {
                            const chip = (p.innerText || '').trim();
                            if (chip) {
                                return '[Attachment: '
                                    + chip.replace(/\\n+/g, ' - ') + ']';
                            }
                            const img = p.querySelector('img');
                            const src = img ? (img.getAttribute('src') || '') : '';
                            return src
                                ? '[Attached image: ' + src + ']'
                                : '[Attachment]';
                        });
                    if (attachments.length) {
                        text = (text ? text + '\\n\\n' : '')
                            + attachments.join('\\n');
                    }
                    if (text && text.length > 10) {
                        messages.push({
                            index: i * 2,
                            role: 'user',
                            content: text
                        });
                    }
                }

                const modelEl = turn.querySelector('response-container message-content');
                if (modelEl) {
                    const text = toMarkdown(modelEl);
                    if (text && text.length > 10) {
                        messages.push({
                            index: i * 2 + 1,
                            role: 'assistant',
                            content: text
                        });
                    }
                }
            });

            return messages;
        }
    """)


def _extract_messages_chatgpt(page):
    """Extract conversation messages from a ChatGPT share page.

    Since Dec 2026 the page is an <ol data-conversation-transcript> with
    one <li data-message-role="user|assistant"> per message. Answers come
    in two forms that share the same serializer:
      - plain HTML (p, strong, h2, ul, table, pre);
      - "DIL" components: the same tags plus data-d-component wrappers
        (card, row, badge, checkbox, svg diagram), where bold is only a
        CSS class, so it is read from the computed font weight.
    Class names are build artifacts and are never used.

    The page also embeds the conversation as JSON
    (script#octane-conversation-transcript). It is used only for what the
    visible page leaves out: citation chips have no link, and their URLs
    are in the JSON in the same order. The JSON's own fallbackMarkdown is
    not used as the text, because it loses links inside tables,
    checklists and diagrams.

    Before that, every message carried [data-message-author-role]; that
    layout is still read when the new list is absent. There, assistant
    innerText can be '' while textContent is correct, hence the fallback.
    """
    return page.evaluate(r"""
        () => {
            const items = document.querySelectorAll(
                'ol[data-conversation-transcript] > li[data-message-role]');
            if (!items.length) {
                const messages = [];
                document.querySelectorAll('[data-message-author-role]').forEach((el, i) => {
                    const role = el.getAttribute('data-message-author-role');
                    if (role !== 'user' && role !== 'assistant') return;
                    let text = (el.innerText || '').trim();
                    if (!text) text = (el.textContent || '').trim();
                    if (text.length < 10) return;
                    messages.push({index: i, role: role, content: text});
                });
                return messages;
            }

            const rows = {};
            try {
                const data = JSON.parse(document.getElementById(
                    'octane-conversation-transcript').textContent);
                for (const row of data.rows || []) rows[row.key] = row;
            } catch (e) { /* links and attachment names are lost, text is not */ }

            // http(s) only, no characters that can end a markdown link, and
            // without the tracking tag ChatGPT adds to every link.
            const safeUrl = (raw) => {
                let u;
                try { u = new URL(raw); } catch (e) { return ''; }
                if (u.protocol !== 'https:' && u.protocol !== 'http:') return '';
                return u.href
                    .replace(/([?&])utm_source=chatgpt\.com(&|(?=#)|$)/,
                        (m, pre, post) => post === '&' ? pre : '')
                    .replace(/[()\[\]<>"'\\`\s]/g,
                        c => '%' + c.charCodeAt(0).toString(16).toUpperCase().padStart(2, '0'));
            };
            const label = (s) => (s || '').replace(/\s+/g, ' ').trim()
                .replace(/\[/g, '(').replace(/\]/g, ')')
                .replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/`/g, "'");

            // One entry per citation chip, in page order:
            // [{label, title, url}, ...]
            const citationsOf = (source) => {
                if (!source) return [];
                const norm = (list) => (list || []).map(x => ({
                    label: x.source_label || x.attribution || x.title || '',
                    title: x.title || x.source_label || x.attribution || '',
                    url: safeUrl(x.url),
                })).filter(x => x.url);
                const results = (((source.dil || {}).appData || {}).opGenui || {})
                    .componentResults;
                if (results) {
                    const constants = source.dil.constants || {};
                    return Object.keys(constants)
                        .sort((a, b) => a - b)
                        .map(k => results[constants[k]])
                        .filter(r => r && r.componentName === 'Cite')
                        .map(r => norm((r.state || {}).items));
                }
                return (source.references || [])
                    .filter(r => r.type === 'grouped_webpages' && !r.isHidden)
                    .map(r => {
                        const out = [];
                        for (const it of (r.data || {}).items || []) {
                            out.push(...norm([it]), ...norm(it.supporting_websites));
                        }
                        return out;
                    });
            };

            const CHIP = '[aria-label="Sources"][role="group"], '
                + '[role="button"][data-d-component="popover-trigger"]';

            const serializer = (cites, used, codes, diagrams) => {
                let chip = 0;
                const kids = (node) => [...node.childNodes].map(serialize).join('');
                const block = (t) => t.trim() ? '\n' + t.trim() + '\n' : '';
                const wrap = (t, mark) => {
                    const m = t.match(/^(\s*)([\s\S]*?)(\s*)$/);
                    return m[2] ? m[1] + mark + m[2] + mark + m[3] : t;
                };

                const citation = (node) => {
                    const spans = [...node.querySelectorAll('span')]
                        .filter(s => !s.children.length && s.textContent.trim());
                    const name = spans.length ? spans[0].textContent.trim()
                        : node.textContent.trim();
                    const group = cites[chip++] || [];
                    // A chip whose name does not match keeps its name but
                    // gets no link: a missing link beats a wrong one.
                    const first = group.find(x => x.label === name || x.title === name);
                    if (!first) return name ? ' (' + label(name) + ')' : '';
                    group.forEach(x => {
                        if (!used.some(y => y.url === x.url)) used.push(x);
                    });
                    const more = group.length > 1 ? ' +' + (group.length - 1) : '';
                    return ' [' + label(name) + '](' + first.url + ')' + more;
                };

                // An SVG with several labels is a drawing; fewer is an icon.
                const cards = new Set();
                const drawing = (svg, xml) => {
                    const texts = [...svg.querySelectorAll('text, foreignObject')]
                        .map(t => label(t.textContent)).filter(Boolean);
                    if (texts.length < 2) return '';
                    const line = '[Diagram: ' + texts.join(' | ') + ']';
                    diagrams.push({line: line, svg: xml});
                    return '\n' + line + '\n';
                };

                // Diagrams are images whose data: URI holds the SVG source.
                const diagram = (img) => {
                    const src = img.getAttribute('src') || '';
                    const comma = src.indexOf(',');
                    if (!src.startsWith('data:image/svg+xml') || comma < 0) return '';
                    let xml = src.slice(comma + 1);
                    try {
                        xml = src.slice(0, comma).includes('base64')
                            ? atob(xml) : decodeURIComponent(xml);
                    } catch (e) { return ''; }
                    const svg = new DOMParser().parseFromString(xml, 'text/html')
                        .querySelector('svg');
                    if (!svg) return '';
                    const drawn = drawing(svg, xml);
                    if (drawn) return drawn;
                    // Lines only: they connect the boxes of a card. Say so
                    // once per card.
                    const card = img.closest('[data-d-component="card"]') || img;
                    if (cards.has(card)) return '';
                    cards.add(card);
                    return '\n[Diagram: connecting lines not exported]\n';
                };

                const table = (tbl) => {
                    const lines = [...tbl.querySelectorAll('tr')].map(tr =>
                        '| ' + [...tr.querySelectorAll('th,td')].map(c =>
                            kids(c).trim().replace(/\|/g, '\\|').replace(/\s+/g, ' ')
                        ).join(' | ') + ' |');
                    if (!lines.length) return '';
                    const cols = tbl.querySelector('tr').querySelectorAll('th,td').length;
                    lines.splice(1, 0, '| ' + Array(cols).fill('---').join(' | ') + ' |');
                    return '\n' + lines.join('\n') + '\n';
                };

                function serialize(node) {
                    if (node.nodeType === 3) return node.textContent.replace(/\s+/g, ' ');
                    if (node.nodeType !== 1) return '';
                    const tag = node.tagName.toLowerCase();
                    const comp = node.getAttribute('data-d-component');

                    if (node.matches(CHIP)) return citation(node);
                    if (node.matches('.katex, .katex-display')) {
                        const tex = node.querySelector('annotation[encoding="application/x-tex"]');
                        if (tex) {
                            const t = tex.textContent.trim();
                            return node.matches('.katex-display')
                                ? '\n$$\n' + t + '\n$$\n' : '$' + t + '$';
                        }
                    }
                    if (tag === 'svg') {
                        return drawing(node, new XMLSerializer().serializeToString(node));
                    }
                    if (['canvas', 'iframe', 'video', 'audio'].includes(tag) && !node.hidden) {
                        return '\n[Not exported: ' + tag + ']\n';
                    }
                    if (['button', 'style', 'script', 'template'].includes(tag)
                        || node.hidden
                        || node.getAttribute('aria-hidden') === 'true'
                        || node.getAttribute('role') === 'status'
                        || node.matches('[data-assistant-reasoning-summary], '
                            + '[data-conversation-part="header"], '
                            + '[data-conversation-part="controls"], '
                            + '[data-message-content-controls]')) return '';
                    // Code and table frames repeat the language and hold copy
                    // buttons; only the <pre> or <table> inside is content.
                    if (node.querySelector(':scope > [data-message-content-controls]')) {
                        const inner = node.querySelectorAll('pre, table');
                        if (inner.length === 1) return serialize(inner[0]);
                    }

                    if (tag === 'br') return '\n';
                    if (tag === 'hr') return '\n---\n';
                    if (tag === 'table') return table(node);
                    if (comp === 'svg') return diagram(node);
                    if (comp === 'image' || tag === 'img') {
                        const img = tag === 'img' ? node : node.querySelector('img');
                        const alt = img ? label(img.getAttribute('alt')) : '';
                        return alt ? '\n[Image: ' + alt + ']\n' : '';
                    }
                    if (tag === 'pre') {
                        const code = node.querySelector('code') || node;
                        const lang = (code.getAttribute('data-code-language') || '').toLowerCase();
                        const text = node.textContent.replace(/\n+$/, '');
                        const longest = Math.max(2, ...(text.match(/`{3,}/g) || []).map(x => x.length));
                        const fence = '`'.repeat(longest + 1);
                        // Kept aside so whitespace cleanup never edits code.
                        codes.push(fence + (/^[a-z0-9_+#.-]{1,20}$/.test(lang) ? lang : '')
                            + '\n' + text + '\n' + fence);
                        return '\n\u0000' + (codes.length - 1) + '\u0000\n';
                    }
                    if (tag === 'code') {
                        const t = node.textContent.trim();
                        return t ? '`' + t + '`' : '';
                    }
                    if (/^h[1-6]$/.test(tag)) {
                        const t = kids(node).trim();
                        return t ? '\n' + '#'.repeat(+tag[1]) + ' ' + t + '\n' : '';
                    }
                    if (tag === 'blockquote') {
                        const t = kids(node).replace(/\n{3,}/g, '\n\n').trim();
                        return '\n' + t.split('\n').map(l => ('> ' + l).trim()).join('\n') + '\n';
                    }
                    if (tag === 'ul' || tag === 'ol') {
                        const first = tag === 'ol' ? node.start : 0;
                        const lines = [...node.children]
                            .filter(c => c.tagName === 'LI')
                            .map(li => kids(li).trim())
                            .filter(Boolean)
                            .map((t, i) => {
                                const marker = tag === 'ol' ? `${first + i}. ` : '- ';
                                const pad = ' '.repeat(marker.length);
                                return marker + t
                                    .replace(/\n{2,}(?=\s*(?:-|\d+\.) )/g, '\n')
                                    .split('\n')
                                    .map((l, j) => j && l ? pad + l : l).join('\n');
                            });
                        return lines.length ? '\n' + lines.join('\n') + '\n' : '';
                    }
                    if (tag === 'input') {
                        return node.type === 'checkbox'
                            ? '\n- [' + (node.checked ? 'x' : ' ') + '] ' : '';
                    }
                    if (tag === 'label') return kids(node).trim() + '\n';
                    if (tag === 'a') {
                        const t = kids(node).trim();
                        const url = safeUrl(node.getAttribute('href') || '');
                        return t ? (url ? '[' + t + '](' + url + ')' : t) : '';
                    }
                    if (tag === 'b' || tag === 'strong') return wrap(kids(node), '**');
                    if (tag === 'i' || tag === 'em') return wrap(kids(node), '*');
                    if (tag === 'span' && node.hasAttribute('data-d-inline')) {
                        const own = getComputedStyle(node);
                        const up = getComputedStyle(node.parentElement);
                        let t = kids(node);
                        if (own.fontStyle === 'italic' && up.fontStyle !== 'italic') t = wrap(t, '*');
                        // Bold is 600 in text and 500 in table cells, over 400.
                        if (+own.fontWeight >= 500 && +own.fontWeight > +up.fontWeight) {
                            t = wrap(t, '**');
                        }
                        return t;
                    }
                    if (comp === 'row' && node.children.length > 1
                        && [...node.children].every(
                            c => c.getAttribute('data-d-component') === 'badge')) {
                        return block([...node.children].map(c => kids(c).trim()).join(' | '));
                    }
                    if (tag === 'p') {
                        return '\n' + kids(node).trim().replace(/ {2,}/g, ' ') + '\n';
                    }
                    if (tag === 'div' || tag === 'section'
                        || comp === 'caption') return '\n' + kids(node).trim() + '\n';
                    return kids(node);
                }
                return serialize;
            };

            const attachmentLines = (frame) =>
                [...(frame.attachments || []), ...(frame.fileAttachments || [])].map(a => {
                    const name = label(a.name || a.fileName || a.filename || a.title || a.alt);
                    return name ? '[Attachment: ' + name + ']' : '[Attachment]';
                });

            const messages = [];
            items.forEach((li, i) => {
                const role = li.getAttribute('data-message-role');
                if (role !== 'user' && role !== 'assistant') return;
                const row = rows[li.id] || {};
                let text;
                const diagrams = [];
                if (role === 'user') {
                    const el = li.querySelector('[data-user-message-copy]')
                        || li.querySelector('[data-user-message-bubble]');
                    text = [
                        el ? (el.innerText || el.textContent || '').trim() : '',
                        attachmentLines(row.frame || {}).join('\n'),
                    ].filter(Boolean).join('\n\n');
                } else {
                    const used = [], codes = [];
                    const root = li.querySelector('[data-assistant-markdown]') || li;
                    text = serializer(citationsOf(row.source), used, codes, diagrams)(root)
                        .replace(/[ \t]+\n/g, '\n')
                        .replace(/\n{3,}/g, '\n\n')
                        .replace(/^(- \[[ x]\] .*)\n+(?=- \[[ x]\] )/gm, '$1\n')
                        .trim();
                    // Suggestions ChatGPT adds for whoever opens the link
                    // ("If you want, I can: ...") are not part of the chat.
                    const extras = ((row.source || {}).references || [])
                        .map(r => r.data || {})
                        .filter(d => (d.source || '').startsWith('receiver_followups'));
                    const lead = extras.map(d => (d.receiver_followup_section_prefix || '')
                        .replace(/^[\s-]+|[\s-]+$/g, '')).find(Boolean);
                    const at = lead ? text.lastIndexOf('\n' + lead) : -1;
                    if (at >= 0) {
                        let rest = text.slice(at + 1 + lead.length);
                        extras.forEach(d => { rest = rest.replace(d.alt || '', ''); });
                        if (!rest.replace(/[\s-]/g, '')) {
                            text = text.slice(0, at).replace(/\n+---\s*$/, '').trim();
                        }
                    }
                    // Put code back, padded like the line it sits on.
                    text = text.replace(/^(.*)\u0000(\d+)\u0000/gm, (m, pre, n) =>
                        codes[+n].split('\n').map((l, j) =>
                            (j ? pre.replace(/[^>\s]/g, ' ') : pre) + l).join('\n'));
                    if (used.length) {
                        text += '\n\n**Sources:**\n\n' + used.map((s, n) =>
                            `${n + 1}. [${label(s.title)}](${s.url})`
                            + (s.label && s.label !== s.title ? ' - ' + label(s.label) : '')
                        ).join('\n');
                    }
                }
                if (text) {
                    messages.push({index: i, role: role, content: text, diagrams: diagrams});
                }
            });
            return messages;
        }
    """)


def _extract_artifacts(page):
    """Extract code artifacts from the page.

    Fence language detection, in order:
      1. a 'language-<name>' class token on the <code> element
         (Claude, ChatGPT, most highlighters);
      2. Gemini's label: the aria-label of the region around the <pre>
         (Dec 2026 layout), or the <code-block> header text before that;
      3. 'text'.
    The result is validated against a conservative charset so the
    markdown fence never inherits framework class soup like
    'code-container formatted ng-tns-c...'.
    """
    return page.evaluate("""
        () => {
            const codeBlocks = document.querySelectorAll('pre code');
            const artifacts = [];

            const validLang = (s) => {
                s = (s || '').trim().toLowerCase().replace(/\\s+/g, '');
                return /^[a-z0-9_+#.-]{1,20}$/.test(s) ? s : null;
            };

            codeBlocks.forEach((block, i) => {
                // Program output Gemini shows under code it ran itself.
                if ((block.dataset.testid || '').startsWith('code-output')) return;
                const code = block.textContent;
                if (code && code.length > 50) {
                    let language = null;
                    const m = (block.className || '').toString()
                        .match(/language-([A-Za-z0-9_+#.-]{1,20})/);
                    if (m) language = validLang(m[1]);
                    // ChatGPT since Dec 2026.
                    if (!language) language = validLang(block.dataset.codeLanguage);
                    if (!language && block.closest('[data-testid="code-block"]')) {
                        const region = block.closest('[role="region"]');
                        const label = region ? region.getAttribute('aria-label') : '';
                        if (label !== 'Code snippet') language = validLang(label);
                    }
                    if (!language) {
                        const cb = block.closest('code-block');
                        if (cb) {
                            const walker = document.createTreeWalker(
                                cb, NodeFilter.SHOW_ELEMENT);
                            let el;
                            while ((el = walker.nextNode())) {
                                if (el.closest('pre')) continue;
                                const own = [...el.childNodes]
                                    .filter(n => n.nodeType === 3)
                                    .map(n => n.textContent.trim())
                                    .join('');
                                if (own) {
                                    language = validLang(own);
                                    break;
                                }
                            }
                        }
                    }
                    artifacts.push({
                        index: i,
                        content: code,
                        language: language || 'text'
                    });
                }
            });

            return artifacts;
        }
    """)


def _extract_messages_aimode(page):
    """Extract conversation messages from a Google AI Mode share page.

    A share.google/aimode/<id> link 302-redirects to a normal
    google.com/search?...&udm=50 result page, so there is no bespoke
    share DOM the way Claude/Gemini/ChatGPT have one. The turn
    structure is carried by two markers that alternate in document
    order, one pair per exchange:

      - user turn:      <h2> whose text is "You said: <query>"
                        (an a11y heading; the "You said: " prefix is
                        stripped the same way Gemini's is)
      - assistant turn: <div data-subtree="aimc">  ("AI Mode content")

    Responses are serialized DOM -> markdown rather than read via
    innerText: AI Mode answers carry real <table>, <ul>/<li>, <strong>
    and <a> markup that innerText flattens, and they embed live UI that
    innerText would leak into the transcript - inline citation chips
    (a <button aria-label="Related results"> plus icon-only <a> links),
    and a per-answer share widget (a role="dialog" subtree with a
    "Share public link" heading, a copy <textarea>, and an <aside>
    reading "Cannot copy the link right now").

    The skip rules are deliberately semantic (tag name, role=dialog,
    aria-hidden) rather than class-based: every class on this page is
    an obfuscated Google build artifact ("n6owBd awi2gc") that rotates
    without notice.

    Note <span data-subtree="aimfl"> is NOT skipped - despite looking
    like a wrapper it holds the answer's real first line.
    """
    return page.evaluate("""
        () => {
            const SKIP_TAGS = new Set([
                'button', 'svg', 'path', 'textarea', 'input', 'select',
                'form', 'aside', 'style', 'script', 'noscript', 'img',
                'g-dialog', 'g-dialog-content', 'template',
            ]);

            const skipEl = (el) => {
                const tag = el.tagName.toLowerCase();
                if (SKIP_TAGS.has(tag)) return true;
                // The per-answer share widget and any other overlay.
                if (el.getAttribute('role') === 'dialog') return true;
                if (el.getAttribute('aria-hidden') === 'true') return true;
                // Collapsed UI that a DOM walk sees but a reader never
                // does: the thumbs-up/down feedback panel with its rating
                // chips and privacy blurb, and "Show all" toggles. Tested
                // per-element rather than via checkVisibility() because
                // Chrome reports display:contents elements as invisible,
                // and Google wraps real answer content in those.
                const cs = getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden') {
                    return true;
                }
                // Screen-reader-only text (the "visually hidden" clip
                // pattern): Google wraps its highlighted direct answer in
                // "[Highlight start]" / "[Highlight end]" spans that are
                // clipped to 0x0 on screen. A reader never sees them.
                if (cs.position === 'absolute'
                    && (/rect\\(0(px)?,? 0(px)?,? 0(px)?,? 0(px)?\\)/
                            .test(cs.clip)
                        || (parseFloat(cs.width) <= 1
                            && parseFloat(cs.height) <= 1
                            && cs.overflow === 'hidden'))) {
                    return true;
                }
                // Non-<button> buttons: the "N sites" source-count pill
                // that otherwise leaks a bare "+3" into the transcript.
                if (el.getAttribute('role') === 'button') return true;
                return false;
            };

            // Third-party text used as a markdown link label (cited page
            // titles, chip names). Same rules as the Python _md_text:
            // one line, no brackets, no raw HTML, no code spans.
            const mdText = (t) => t.replace(/\\s+/g, ' ').trim()
                .replace(/\\[/g, '(').replace(/\\]/g, ')')
                .replace(/</g, '&lt;').replace(/>/g, '&gt;')
                .replace(/`/g, "'");

            // Absolute URL of a link. AI Mode hands logged-out viewers
            // relative "/goto?url=<opaque token>" redirectors instead of
            // the real destination; a.href makes them absolute so they
            // stay clickable, and the Python side then resolves them to
            // the real URL (see _resolve_aimode_links).
            // Allowlist on the normalised URL, so "JavaScript:", data:
            // and other schemes can never reach the markdown.
            const absHref = (a) => {
                const raw = a.getAttribute('href') || '';
                if (!raw || raw.startsWith('#')) return '';
                try {
                    const u = new URL(a.href);
                    if (u.protocol !== 'http:' && u.protocol !== 'https:') {
                        return '';
                    }
                    // Characters that could end or reshape a markdown
                    // link are percent-encoded (same set as the Python
                    // _safe_href).
                    return u.href.replace(/[()\\[\\]<>\\s"\\\\`]/g,
                        c => '%' + c.charCodeAt(0).toString(16)
                            .toUpperCase().padStart(2, '0'));
                } catch (e) {
                    return '';
                }
            };

            const tableToMd = (tbl) => {
                const rows = [...tbl.querySelectorAll('tr')].map(tr =>
                    [...tr.querySelectorAll('th,td')].map(c =>
                        (c.innerText || '').trim()
                            .replace(/\\|/g, '\\\\|')
                            .replace(/\\n+/g, ' ')
                    )
                );
                if (!rows.length) return '';
                const lines = [
                    '| ' + rows[0].join(' | ') + ' |',
                    '| ' + rows[0].map(() => '---').join(' | ') + ' |',
                ];
                rows.slice(1).forEach(r => lines.push('| ' + r.join(' | ') + ' |'));
                return '\\n' + lines.join('\\n') + '\\n';
            };

            function serializeChildren(node, ctx) {
                return [...node.childNodes].map(n => serialize(n, ctx)).join('');
            }

            function serialize(node, ctx) {
                if (node.nodeType === 3) {
                    return node.textContent.replace(/\\s+/g, ' ');
                }
                if (node.nodeType !== 1) return '';
                if (skipEl(node)) return '';
                const tag = node.tagName.toLowerCase();
                if (tag === 'table') return tableToMd(node);
                if (tag === 'br') return '\\n';
                if (tag === 'hr') return '\\n---\\n';

                const kids = () => serializeChildren(node, ctx);

                if (/^h[1-6]$/.test(tag)) {
                    const t = kids().trim();
                    if (!t) return '';
                    return '\\n' + '#'.repeat(parseInt(tag[1], 10)) + ' ' + t + '\\n';
                }
                // AI Mode's section titles are ARIA headings, not <h*>:
                // <div role="heading" aria-level="3">. Without this they
                // land in the transcript as bare paragraphs.
                if (node.getAttribute('role') === 'heading') {
                    const t = kids().trim();
                    if (!t) return '';
                    const lvl = Math.min(6, Math.max(1,
                        parseInt(node.getAttribute('aria-level'), 10) || 3));
                    return '\\n' + '#'.repeat(lvl) + ' ' + t + '\\n';
                }
                if (tag === 'p') return '\\n' + kids().trim() + '\\n';
                if (tag === 'blockquote') {
                    const inner = kids().trim().split('\\n')
                        .map(l => '> ' + l).join('\\n');
                    return '\\n' + inner + '\\n';
                }
                if (tag === 'ul' || tag === 'ol') {
                    const items = [...node.children]
                        .filter(c => c.tagName.toLowerCase() === 'li');
                    const indent = '  '.repeat(ctx.listDepth);
                    // Empty <li> (a placeholder Google renders around
                    // chips) would otherwise print as a bare "-".
                    const bodies = items
                        .filter(li => !skipEl(li))
                        .map(li => serializeChildren(
                            li, {listDepth: ctx.listDepth + 1}).trim())
                        .filter(b => b);
                    const lines = bodies.map((body, idx) => {
                        const marker = tag === 'ol' ? `${idx + 1}. ` : '- ';
                        return body.split('\\n')
                            .map((l, j) => j === 0
                                ? indent + marker + l
                                : indent + '  ' + l)
                            .join('\\n');
                    });
                    return lines.length ? '\\n' + lines.join('\\n') + '\\n' : '';
                }
                if (tag === 'pre') {
                    return '\\n```\\n'
                        + (node.textContent || '').replace(/\\n+$/, '')
                        + '\\n```\\n';
                }
                if (tag === 'code') {
                    const t = (node.textContent || '').trim();
                    return t ? '`' + t + '`' : '';
                }
                if (tag === 'a') {
                    const href = absHref(node);
                    const t = kids().trim();
                    if (t) return href ? `[${t}](${href})` : t;
                    // Inline citation chip: an icon-only <a> whose only
                    // name is its aria-label ("Medium · Sanjeeb Panda").
                    // Its sibling <button> says how many more sources the
                    // chip folds away ("... (+2) - Related results");
                    // those land in the per-answer Sources list.
                    const label = (node.getAttribute('aria-label') || '')
                        .trim();
                    if (!label || !href) return '';
                    let more = '';
                    const sib = node.nextElementSibling;
                    if (sib) {
                        const m = (sib.getAttribute('aria-label') || '')
                            .match(/\\(\\+(\\d+)\\)/);
                        if (m) more = ` +${m[1]}`;
                    }
                    return ` [${mdText(label)}](${href})${more}`;
                }
                if (tag === 'b' || tag === 'strong') {
                    const t = kids().trim();
                    return t ? `**${t}**` : '';
                }
                if (tag === 'i' || tag === 'em') {
                    const t = kids().trim();
                    return t ? `*${t}*` : '';
                }
                // AI Mode has no <p>: paragraphs are bare text runs inside
                // nested <div>s, so block-level containers must force a
                // break or the whole answer collapses into one line.
                if (tag === 'div' || tag === 'section' || tag === 'article') {
                    const t = kids();
                    return t.trim() ? '\\n' + t.trim() + '\\n' : '';
                }
                return kids();
            }

            const toMarkdown = (root) =>
                serializeChildren(root, {listDepth: 0})
                    .replace(/\\u00a0/g, ' ')
                    .replace(/[ \\t]+\\n/g, '\\n')
                    .replace(/\\n{3,}/g, '\\n\\n')
                    .replace(/(\\s*---)+\\s*$/, '')
                    .trim();

            // Google sometimes renders an answer twice back to back in
            // the same turn (seen on the first answer of a share page,
            // both copies visible). Collapse an exact X + X repeat.
            const dedupeRepeat = (t) => {
                let i = t.indexOf('\\n\\n');
                while (i !== -1) {
                    if (t.slice(0, i).trim() === t.slice(i + 2).trim()) {
                        return t.slice(0, i).trim();
                    }
                    i = t.indexOf('\\n\\n', i + 2);
                }
                return t;
            };

            // Every source Google cited for one answer. The right-hand
            // "rhs-col" carousel holds all of them - including the cards
            // folded behind "Show all", which are display:none but still
            // in the DOM, so this read deliberately ignores visibility.
            // Each card's <a> carries the page title in aria-label. Inline
            // chip links from the answer body are merged in, in case a
            // cited page is missing from the carousel.
            const collectSources = (el, main) => {
                const seen = new Set();
                const out = [];
                const add = (a, fallbackTitle) => {
                    const href = absHref(a);
                    if (!href || seen.has(href)) return;
                    const title = ((a.getAttribute('aria-label') || '')
                        .trim() || fallbackTitle || '').replace(/\\s+/g, ' ');
                    if (!title) return;
                    seen.add(href);
                    out.push({title: title, href: href});
                };
                const rhs = el.querySelector('[data-container-id="rhs-col"]');
                if (rhs) rhs.querySelectorAll('a[href]').forEach(a => add(a));
                if (main) {
                    main.querySelectorAll('a[href][aria-label]').forEach(a => {
                        if (!(a.innerText || '').trim()) add(a);
                    });
                }
                return out;
            };

            const messages = [];
            // h2 (user) and [data-subtree=aimc] (assistant) alternate in
            // document order; reading them together preserves the turn
            // sequence without relying on a per-turn wrapper element.
            const nodes = document.querySelectorAll('h2, [data-subtree="aimc"]');

            nodes.forEach((el, i) => {
                if (el.tagName === 'H2') {
                    const raw = (el.innerText || '').trim();
                    const m = raw.match(/^You said:\\s*([\\s\\S]+)$/);
                    if (!m) return;
                    const text = m[1].trim();
                    if (text.length > 10) {
                        messages.push({index: i, role: 'user', content: text});
                    }
                } else {
                    // The answer lives in the "main-col" container; the
                    // sibling "rhs-col" holds the sources carousel (cards
                    // of truncated snippets), which is UI, not transcript.
                    const main =
                        el.querySelector('[data-container-id="main-col"]');
                    const text = dedupeRepeat(toMarkdown(main || el));
                    if (text.length > 10) {
                        messages.push({
                            index: i, role: 'assistant', content: text,
                            sources: collectSources(el, main),
                        });
                    }
                }
            });

            return messages;
        }
    """)


def _extract_chat_metadata_aimode(page):
    """Extract the chat title from a Google AI Mode share page.

    Google stamps the shared conversation's <h1> as
    "AI Mode Conversation: <first query>". The wrapper prefix is
    stripped so the filename slug is the query itself - the provider
    is already carried by the "google" label in the filename. There is
    no chat-creation date anywhere on the page, so created_date stays
    None and the filename falls back to today's date.
    """
    return page.evaluate("""
        () => {
            const h1 = document.querySelector('h1');
            let title = h1 ? (h1.innerText || '').trim() : '';
            if (!title) {
                title = (document.title || '')
                    .replace(/\\s*-\\s*Google Search\\s*$/, '').trim();
            }
            title = title.replace(/^AI Mode Conversation:\\s*/i, '').trim();
            return {title: title, createdRaw: null};
        }
    """)


# Google's outbound-link redirectors. "/goto?url=<token>" carries an
# opaque, server-side token (introduced late 2026 for AI Mode; logged-out
# viewers get it on almost every citation), so only Google can say where
# it points. "/url?q=<real url>" is the older form and decodes locally.
_GOOGLE_REDIRECT_RE = re.compile(
    r'https://www\.google\.[a-z.]+/(?:goto|url)\?[^)\s]+'
)
# The regex only finds candidates; _is_google_redirect is the gate before
# any request. The host must be shaped like a Google search host AND be
# exactly the host of the page being extracted (www.google.com, or the
# country domain Google served), so neither a lookalike such as
# www.google.evil.com nor a Google-shaped domain Google does not own is
# ever contacted.
_GOOGLE_HOST_RE = re.compile(r'www\.google\.(?:[a-z]{2,3}|(?:co|com)\.[a-z]{2})')


def _is_google_redirect(href, page_host):
    """True only for https://<page_host>/goto or /url, page_host being Google."""
    try:
        parsed = urlparse(href)
    except ValueError:
        return False
    return (parsed.scheme == 'https'
            and _GOOGLE_HOST_RE.fullmatch(page_host or '') is not None
            and parsed.hostname == page_host
            and parsed.port is None
            and parsed.path in ('/goto', '/url'))


_MD_URL_UNSAFE = re.compile(r'[()\[\]<>\s"\\`]')


def _safe_href(href):
    """Return href ready for a markdown link target, or '' if unsafe.

    Only http(s) URLs with a hostname pass. Characters that can end or
    reshape a markdown link - ( ) [ ] < > quotes, backslash, backtick and
    whitespace - are percent-encoded, so a URL such as
    "https://a.b/x)[y](javascript:...)" cannot smuggle a second link in.
    Encoded URLs still open the same page.
    """
    try:
        parsed = urlparse(href)
    except ValueError:
        return ''
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return ''
    return _MD_URL_UNSAFE.sub(
        lambda m: ''.join(f'%{b:02X}' for b in m.group(0).encode('utf-8')),
        href,
    )


def _is_google_interstitial(url, page_host):
    """True when a redirect lands on Google itself instead of a source.

    When Google rate-limits or wants cookie consent, /goto can answer
    with its own "unusual traffic" (/sorry) or consent page. Saving that
    as the cited source would be a silent lineage error, so it counts as
    a failed lookup. Other Google sites (developers.google.com, ...) are
    real sources and pass.
    """
    parsed = urlparse(url)
    host = parsed.hostname or ''
    return (host == page_host
            or host.startswith('consent.google.')
            or parsed.path.startswith('/sorry'))


def _md_text(text):
    """Make third-party text safe as a markdown link label.

    Cited page titles come from arbitrary sites. Collapse whitespace to
    one line, turn [ ] into ( ) so the label cannot close early, and
    escape < > and backticks so no raw HTML or code span survives. Same
    rules as the page-side mdText.
    """
    text = re.sub(r'\s+', ' ', text).strip()
    text = text.replace('[', '(').replace(']', ')')
    return (text.replace('<', '&lt;').replace('>', '&gt;')
            .replace('`', "'"))


def _resolve_google_redirect(page, href):
    """Return the real destination of one Google redirect link.

    Asks Google for the redirect with following turned off and reads the
    Location header - the same answer a click gets, without visiting the
    target site. Uses the page's own request context, so it carries the
    browser profile's cookies - the same ones a click would send, and only
    ever to the Google host the page itself came from. On any failure the
    redirect URL itself is returned: it still works when clicked, so
    lineage is kept.
    """
    page_host = urlparse(page.url).hostname
    if not _is_google_redirect(href, page_host):
        return href
    params = parse_qs(urlparse(href).query)
    for key in ('q', 'url'):
        val = (params.get(key) or [''])[0]
        if _safe_href(val):
            return _safe_href(val)
    try:
        resp = page.request.get(href, max_redirects=0, timeout=15000)
        loc = resp.headers.get('location', '')
        if (resp.status in (301, 302, 303, 307, 308) and _safe_href(loc)
                and not _is_google_interstitial(loc, page_host)):
            return _safe_href(loc)
    except Exception:
        pass
    return href


_RESOLVE_BUDGET_SECS = 60


def _resolve_aimode_links(page, messages):
    """Replace Google redirect links with real URLs; add a Sources list.

    Runs after _extract_messages_aimode, while the browser is still open.
    Each distinct redirect is resolved once. The per-answer `sources`
    collected in the page are written under the answer as a numbered
    "Sources" list (title, link, site) so the export keeps the full
    citation trail Google showed, not only the chips that fit inline.
    """
    page_host = urlparse(page.url).hostname
    hrefs = set()
    for msg in messages:
        hrefs.update(h for h in _GOOGLE_REDIRECT_RE.findall(
            msg.get('content', '')) if _is_google_redirect(h, page_host))
        for src in msg.get('sources') or []:
            if _is_google_redirect(src['href'], page_host):
                hrefs.add(src['href'])
    resolved = {}
    if hrefs:
        print(f"   Resolving {len(hrefs)} Google redirect links...")
        # Bounded: a dead network or a throttled session must not hold
        # the run for 15 s per link. Stop after 3 failures in a row or
        # once the overall budget is spent; the rest stay as redirects.
        deadline = time.monotonic() + _RESOLVE_BUDGET_SECS
        fails_in_row = 0
        for h in sorted(hrefs):
            if fails_in_row >= 3 or time.monotonic() > deadline:
                resolved[h] = h
                continue
            resolved[h] = _resolve_google_redirect(page, h)
            fails_in_row = fails_in_row + 1 if resolved[h] == h else 0
        failed = sum(1 for h, r in resolved.items() if h == r)
        if failed:
            print(f"   ⚠️  {failed} links kept as Google redirects "
                  "(could not resolve; they still work when clicked)")

    def fix(text):
        return _GOOGLE_REDIRECT_RE.sub(
            lambda m: resolved.get(m.group(0), m.group(0)), text
        )

    for msg in messages:
        msg['content'] = fix(msg.get('content', ''))
        sources = []
        for src in msg.get('sources') or []:
            href = _safe_href(resolved.get(src['href'], src['href']))
            if href:
                sources.append({'title': src['title'], 'href': href})
        msg['sources'] = sources
        if sources:
            lines = ['', '**Sources**', '']
            for n, src in enumerate(sources, 1):
                site = urlparse(src['href']).netloc
                site = site[4:] if site.startswith('www.') else site
                title = _md_text(src['title'])
                lines.append(f"{n}. [{title}]({src['href']}) - {site}")
            msg['content'] = msg['content'].rstrip() + '\n' + '\n'.join(lines)
    return messages


# url_prefixes is a tuple because one provider can own several share
# domains: Gemini's in-app "Copy link" now hands out short links on
# share.gemini.google that 302-redirect to gemini.google.com/share/<id>.
# Both must route to the Gemini extractor — an unrecognized prefix
# silently falls back to the Claude extractor, which finds none of
# Gemini's DOM and returns 0 messages.
PROVIDERS = {
    "claude": {
        "url_prefixes": ("https://claude.ai/share/",),
        "extract_messages": _extract_messages_claude,
        "extract_metadata": _extract_chat_metadata_claude,
        "label": "Claude",
    },
    "gemini": {
        "url_prefixes": (
            "https://gemini.google.com/share/",
            "https://share.gemini.google/",
        ),
        "extract_messages": _extract_messages_gemini,
        "extract_metadata": _extract_chat_metadata_gemini,
        "label": "Gemini",
    },
    "chatgpt": {
        "url_prefixes": ("https://chatgpt.com/share/",),
        "extract_messages": _extract_messages_chatgpt,
        "extract_metadata": _extract_chat_metadata_chatgpt,
        "label": "ChatGPT",
    },
    # Google AI Mode. The share link 302-redirects to a plain
    # google.com/search?...&udm=50 page, so only the share.google form
    # is prefix-matchable — a pasted post-redirect search URL carries
    # its mode in a query param and must use --provider aimode.
    "aimode": {
        "url_prefixes": ("https://share.google/aimode/",),
        "extract_messages": _extract_messages_aimode,
        "extract_metadata": _extract_chat_metadata_aimode,
        "label": "Google AI Mode",
        # Runs while the browser is still open: resolves /goto redirect
        # links to real URLs and appends each answer's Sources list.
        "postprocess": _resolve_aimode_links,
    },
}


def _url_matches_provider(url, cfg):
    """True if the URL starts with any of the provider's share prefixes."""
    return any(url.startswith(p) for p in cfg["url_prefixes"])


_SVG_NS = 'http://www.w3.org/2000/svg'
_SVG_TAGS = {
    'svg', 'g', 'path', 'rect', 'circle', 'ellipse', 'line', 'polyline',
    'polygon', 'text', 'tspan', 'defs', 'marker', 'linearGradient',
    'radialGradient', 'stop', 'clipPath', 'title', 'desc',
}
_SVG_ATTRS = {
    'width', 'height', 'viewBox', 'preserveAspectRatio', 'x', 'y', 'dx',
    'dy', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy', 'r', 'rx', 'ry', 'd',
    'points', 'transform', 'id', 'fill', 'fill-opacity', 'fill-rule',
    'stroke', 'stroke-width', 'stroke-opacity', 'stroke-dasharray',
    'stroke-linecap', 'stroke-linejoin', 'opacity', 'font-family',
    'font-size', 'font-weight', 'font-style', 'text-anchor',
    'dominant-baseline', 'offset', 'stop-color', 'stop-opacity',
    'marker-start', 'marker-mid', 'marker-end', 'markerWidth',
    'markerHeight', 'refX', 'refY', 'orient', 'markerUnits', 'clip-path',
    'gradientUnits', 'gradientTransform',
}


def _clean_svg(source):
    """Rebuild a drawing from allowed elements and attributes only.

    The SVG comes from a page someone else shared, and a browser runs
    scripts in an .svg file it opens. Anything not listed above is
    dropped. Returns '' when the source is not a plain SVG document.
    """
    if re.search(r'<!(DOCTYPE|ENTITY)', source, re.I):
        return ''
    try:
        root = ElementTree.fromstring(source)
    except (ElementTree.ParseError, ValueError):
        return ''

    def rebuild(node):
        if not isinstance(node.tag, str):
            return None
        ns, _, name = node.tag.rpartition('}')
        if ns != '{' + _SVG_NS or name not in _SVG_TAGS:
            return None
        attrs = {
            k: v for k, v in node.attrib.items()
            if k in _SVG_ATTRS and '\\' not in v
            and not re.search(r'url\s*\((?!#[\w-]+\))', v, re.I)
        }
        copy = ElementTree.Element(node.tag, attrs)
        copy.text, copy.tail = node.text, node.tail
        for child in node:
            kept = rebuild(child)
            if kept is not None:
                copy.append(kept)
        return copy

    clean = rebuild(root)
    if clean is None or not root.tag.endswith('}svg'):
        return ''
    ElementTree.register_namespace('', _SVG_NS)
    return ElementTree.tostring(clean, encoding='unicode')


def _save_diagrams(messages, output_file):
    """Save each drawing as an .svg next to output_file and link it.

    Returns the number saved. Each drawing goes through _clean_svg first.
    """
    text = output_file.read_text(encoding='utf-8')
    saved = pos = 0
    for diagram in (d for m in messages for d in m.get('diagrams') or []):
        at = text.find(diagram['line'], pos)
        svg = _clean_svg(diagram['svg'])
        if at < 0 or not svg:
            continue
        saved += 1
        path = output_file.with_name(
            f"{output_file.stem}-diagram-{saved}.svg")
        path.write_text(svg, encoding='utf-8')
        end = at + len(diagram['line'])
        link = f"\n\n![Diagram {saved}]({quote(path.name)})"
        text = text[:end] + link + text[end:]
        pos = end + len(link)
    if saved:
        output_file.write_text(text, encoding='utf-8')
    return saved


def _incomplete_parts(messages, saved_diagrams=0):
    """List what the export holds only in part, for a warning.

    The extractors leave a bracketed line where the page had something
    that is not text; this counts those lines, outside code blocks.
    """
    text = '\n'.join(m.get('content') or '' for m in messages)
    text = re.sub(r'^([ >]*)(`{3,})[^\n]*\n.*?^[ >]*\2[ \t]*$', '', text,
                  flags=re.M | re.S)

    def count(pattern):
        return len(re.findall(r'^[ >*-]*\[' + pattern, text, flags=re.M))

    lines_only = count(r'Diagram: connecting lines not exported\]')
    drawings = count(r'Diagram: ') - lines_only - saved_diagrams
    can_save = any(m.get('diagrams') for m in messages)
    found = [
        (drawings, 'drawing(s): only the labels are in the file'
         + ('. Add --keep-diagrams to save the pictures'
            if can_save and not saved_diagrams else '')),
        (lines_only, 'diagram(s) made of page boxes: the text is in the '
                     'file, the connecting lines are not'),
        (count(r'(?:Image\b|Attached image\b)'),
         'image(s): only a description or link is in the file'),
        (count(r'Attachment\b'),
         'uploaded file(s): only the name is in the file'),
        (count(r'Not exported: '),
         'embedded item(s), such as video or an interactive view'),
    ]
    return [f"{n} {what}" for n, what in found if n > 0]


def _build_markdown(url, messages, artifacts, assistant_label='Claude'):
    """Build consolidated markdown from extracted data.

    assistant_label is the human-readable name shown for assistant
    turns (e.g. 'Claude' or 'Gemini'). The export header stays
    Claude-branded since the tool is called claude-chat-extractor.
    """
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    has_hidden_files = _detect_hidden_files(messages)

    lines = [
        "# Claude Chat Export - Consolidated",
        "",
        f"**Exported**: {now}",
        f"**Source**: {url}",
        f"**Assistant**: {assistant_label}",
        f"**Messages**: {len(messages)}",
        f"**Artifacts**: {len(artifacts)}",
    ]
    if has_hidden_files:
        lines.append(
            "**⚠️ Hidden files**: this shared chat contains file "
            "attachments that the share page does not expose. Download "
            "them from your authenticated chat session if you need full "
            "context — the conversation text below references them but "
            "their content is not included here."
        )
    lines.extend([
        "",
        "---",
        ""
    ])

    # Table of contents for artifacts
    if artifacts:
        lines.extend(["## 📦 Code Artifacts", ""])
        for art in artifacts:
            lines.append(
                f"- [Artifact {art['index']}]"
                f"(#artifact-{art['index']})"
            )
        lines.extend(["", "---", ""])

    # Conversation
    lines.extend(["## 💬 Conversation", ""])

    for msg in messages:
        if msg['role'] == 'user':
            role = "👤 **User**"
        else:
            role = f"🤖 **{assistant_label}**"
        lines.extend([f"### {role}", "", msg['content'], "", "---", ""])

    # Artifacts section
    if artifacts:
        lines.extend(["", "## 📝 Code Artifacts - Full Content", ""])

        for art in artifacts:
            lang = art.get('language', 'text')
            lines.extend([
                f"### Artifact {art['index']}",
                "",
                f"```{lang}",
                art['content'],
                "```",
                ""
            ])

    # Footer
    lines.extend([
        "---",
        "",
        "*This document was automatically generated "
        "from a Claude chat export.*",
        "*Ready to use as context in your next "
        "Claude conversation.*",
        ""
    ])

    return '\n'.join(lines)


def fetch_chat(url, format_type='markdown', work_dir=None,
               keep_html=False, provider='claude'):
    """
    Fetch shared chat content using browser automation.

    Args:
        url: Share URL (Claude or Gemini)
        format_type: Output format ('markdown' or 'pdf')
        work_dir: Directory for intermediate files (only needed
                  for pdf or --keep-* flags)
        keep_html: Whether to save HTML file
        provider: Key into PROVIDERS ('claude' or 'gemini')

    Returns:
        dict with keys: messages, artifacts, metadata,
              and optionally pdf_path
    """
    if provider not in PROVIDERS:
        raise ValueError(
            f"Unknown provider {provider!r}. "
            f"Expected one of: {list(PROVIDERS)}"
        )
    extract_messages = PROVIDERS[provider]["extract_messages"]
    extract_metadata = PROVIDERS[provider]["extract_metadata"]

    print(f"🌐 Fetching chat from: {url}")

    with sync_playwright() as p:
        context, page = _launch_browser(p)

        try:
            page.goto(url, timeout=60000)
        except Exception as e:
            print(f"⚠️  Navigation warning: {e}")

        _wait_for_cloudflare(page)

        print("\n⏳ Waiting for page to load...")
        print("   If you see a CAPTCHA or verification, "
              "please complete it.")
        input("   Press Enter once the chat content is "
              "fully loaded... ")

        print("📄 Extracting content...")

        # Scroll to load lazy content
        page.evaluate(
            "window.scrollTo(0, document.body.scrollHeight);"
        )
        page.wait_for_timeout(2000)

        # Save HTML if requested
        if keep_html:
            if work_dir:
                work_dir.mkdir(exist_ok=True)
                html_path = work_dir / "chat_complete.html"
                html_path.write_text(
                    page.content(), encoding='utf-8'
                )
                print(f"   Saved HTML: {html_path}")

        # Generate PDF if requested
        pdf_path = None
        if format_type == 'pdf':
            if work_dir:
                work_dir.mkdir(exist_ok=True)
            pdf_path = (work_dir or Path('.')) / "chat.pdf"
            page.pdf(
                path=str(pdf_path),
                format='A4',
                print_background=True
            )
            print(f"✅ PDF saved: {pdf_path}")

        # Extract data
        messages = extract_messages(page)
        postprocess = PROVIDERS[provider].get("postprocess")
        # PDF output is already written above and never uses the
        # messages, so the link step would only add network time.
        if postprocess and format_type != 'pdf':
            messages = postprocess(page, messages)
        print("📦 Extracting artifacts...")
        artifacts = _extract_artifacts(page)
        print(f"   Found {len(artifacts)} code artifacts")

        # Extract chat-level metadata (title, dates, etc.) — best-effort.
        # Failures here must not crash the run; we fall back to defaults.
        try:
            raw_metadata = extract_metadata(page)
        except Exception as e:
            print(f"   ⚠️  Metadata extraction failed: {e}")
            raw_metadata = {}
        chat_metadata = _enrich_metadata(provider, url, raw_metadata)
        if chat_metadata.get('title'):
            print(f"   Chat title: {chat_metadata['title']}")
        if chat_metadata.get('created_date'):
            print(f"   Chat created: {chat_metadata['created_date']}")
        if _detect_hidden_files(messages):
            print("   ⚠️  Hidden file attachments detected — share page "
                  "redacts file content; download separately if needed.")

        # Shown when nothing was extracted, e.g. "This shared link isn't
        # available", so a dead link is not mistaken for a layout change.
        page_text = ''
        if not messages:
            page_text = ' '.join(page.evaluate(
                "document.title + ' - ' + (document.body.innerText || '')"
            ).split())[:200]

        context.close()

        metadata = {
            'url': url,
            'extracted_at': datetime.now().isoformat(),
            'message_count': len(messages),
            'artifact_count': len(artifacts),
        }

        return {
            'messages': messages,
            'artifacts': artifacts,
            'metadata': metadata,
            'chat_metadata': chat_metadata,
            'pdf_path': pdf_path,
            'page_text': page_text,
        }


def consolidate_markdown(url, messages, artifacts,
                         output_file, assistant_label='Claude'):
    """Build and write consolidated markdown file."""
    print(f"\n📝 Writing: {output_file}")

    content = _build_markdown(
        url, messages, artifacts, assistant_label=assistant_label
    )
    output_file.write_text(content, encoding='utf-8')

    size_kb = output_file.stat().st_size / 1024
    print(f"✅ Created: {size_kb:.1f} KB, "
          f"{len(messages)} messages, "
          f"{len(artifacts)} artifacts")


def main():
    """Main entry point with CLI."""
    parser = argparse.ArgumentParser(
        description=__description__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Basic usage - creates consolidated_chat.md
  claude-chat-extractor https://claude.ai/share/CHAT_ID

  # Custom output file
  claude-chat-extractor CHAT_URL --output my_summary.md

  # Generate PDF instead of markdown
  claude-chat-extractor CHAT_URL --format pdf

  # Keep intermediate files for debugging
  claude-chat-extractor CHAT_URL --keep-artifacts --keep-html
        """
    )

    parser.add_argument(
        '--version', '-V',
        action='version',
        version=f'%(prog)s {__version__}\n{__description__}',
    )

    parser.add_argument(
        'url',
        help=('Share URL (Claude: https://claude.ai/share/..., '
              'Gemini: https://gemini.google.com/share/... or '
              'https://share.gemini.google/..., '
              'ChatGPT: https://chatgpt.com/share/...)')
    )

    parser.add_argument(
        '--output', '-o',
        type=Path,
        help=('Output file path. If omitted, the file is auto-named '
              'consolidated_chat-<date>-<provider>-<title>.md|pdf')
    )

    parser.add_argument(
        '--work-dir', '-w',
        type=Path,
        default=None,
        help=('Working directory for intermediate files '
              '(only created when needed)')
    )

    parser.add_argument(
        '--format', '-f',
        choices=['markdown', 'pdf'],
        default='markdown',
        help='Output format (default: markdown)'
    )

    parser.add_argument(
        '--keep-artifacts',
        action='store_true',
        help='Save individual artifact files to work dir'
    )

    parser.add_argument(
        '--keep-html',
        action='store_true',
        help='Save intermediate HTML file to work dir'
    )

    parser.add_argument(
        '--keep-diagrams',
        action='store_true',
        help=('Save drawings (ChatGPT) as .svg files next to the '
              'markdown and link them there')
    )

    parser.add_argument(
        '--provider',
        choices=list(PROVIDERS.keys()),
        default=None,
        help=('AI provider to extract from. Auto-detected '
              'from URL hostname if omitted.')
    )

    parser.add_argument(
        '--slug',
        type=str,
        default=None,
        help=('Override the title portion of the auto-generated '
              'filename (e.g. --slug "3. AI Harness Terminology"). '
              'Sanitized for Windows-safe filenames. Useful when the '
              'extracted title is missing or unhelpful, or when you '
              'want a name that matches your filing scheme.')
    )

    args = parser.parse_args()

    # Track whether the user explicitly chose an output path. If they
    # did, we honor it verbatim; if not, we'll auto-name the file from
    # the chat metadata so parallel extractions don't overwrite each
    # other in the same folder.
    user_specified_output = args.output is not None

    # Auto-detect provider from URL hostname if not specified.
    # Falls back to 'claude' to preserve pre-v1.2.0 default behavior.
    if args.provider is None:
        args.provider = next(
            (
                name for name, cfg in PROVIDERS.items()
                if _url_matches_provider(args.url, cfg)
            ),
            'claude',
        )

    # Set default output paths
    if args.output is None:
        if args.format == 'pdf':
            args.output = Path('chat.pdf')
        else:
            args.output = Path('consolidated_chat.md')

    # Work dir only needed for pdf, keep-artifacts, or keep-html
    needs_work_dir = (
        args.format == 'pdf'
        or args.keep_artifacts
        or args.keep_html
    )
    if args.work_dir is None and needs_work_dir:
        args.work_dir = Path('consolidated_chat')

    # Validate URL against ALL known share-link prefixes. The warning
    # only fires when the URL doesn't match any registered provider —
    # so a claude.ai, gemini.google.com, or chatgpt.com URL passes
    # through silently regardless of which one --provider selected.
    registry_label = PROVIDERS[args.provider]["label"]
    # Display label comes from the URL hostname when possible, so a
    # chatgpt.com URL handled by the fallback Claude extractor is still
    # labeled "ChatGPT" in headers (filename, markdown, console).
    display_label = _provider_display_label_from_url(
        args.url, fallback=registry_label
    )
    recognized = any(
        _url_matches_provider(args.url, cfg)
        for cfg in PROVIDERS.values()
    )
    if not recognized:
        print("⚠️  Warning: URL doesn't match any known "
              "share-link pattern")
        print("   Recognized:")
        for cfg in PROVIDERS.values():
            for prefix in cfg["url_prefixes"]:
                print(f"     {prefix}...")
        print(f"   Got: {args.url}")
        response = input("   Continue anyway? (y/N): ")
        if response.lower() != 'y':
            print("❌ Cancelled")
            return 1

    print("=" * 70)
    print("Claude Chat Extractor")
    print("=" * 70)
    print(f"URL:        {args.url}")
    print(f"Provider:   {display_label}")
    print(f"Format:     {args.format}")
    print(f"Output:     {args.output}")
    print("=" * 70)
    print()

    try:
        result = fetch_chat(
            url=args.url,
            format_type=args.format,
            work_dir=args.work_dir,
            keep_html=args.keep_html,
            provider=args.provider,
        )

        if args.format == 'markdown':
            # An empty export must not look like a success.
            if not result['messages']:
                print("\n❌ No messages found, so no file was written.")
                if result.get('page_text'):
                    print(f"   The page says: {result['page_text']}")
                print("   If the chat was visible in the browser, the "
                      "provider has changed its page layout and the "
                      "extractor needs an update. Re-run with --keep-html "
                      "and use the saved page to fix it.")
                return 1

            consolidate_markdown(
                url=args.url,
                messages=result['messages'],
                artifacts=result['artifacts'],
                output_file=args.output,
                assistant_label=display_label,
            )

            # Auto-rename when -o was not given. Pattern:
            #   consolidated_chat-YYYY-MM-DD-<provider>-<title-slug>.md
            # Skips on collision with _N suffix so parallel runs of
            # different chats land in unique files.
            if not user_specified_output:
                auto = _compute_auto_filename(
                    provider=args.provider,
                    url=args.url,
                    chat_metadata=result.get('chat_metadata'),
                    format_type=args.format,
                    output_dir=args.output.parent,
                    title_override=args.slug,
                )
                if auto != args.output:
                    args.output.rename(auto)
                    args.output = auto

            saved_diagrams = 0
            if args.keep_diagrams:
                saved_diagrams = _save_diagrams(
                    result['messages'], args.output)
                print(f"   Saved {saved_diagrams} drawing(s) as .svg "
                      "next to the markdown file")

            # Save individual artifacts if requested
            if args.keep_artifacts and args.work_dir:
                args.work_dir.mkdir(exist_ok=True)
                for art in result['artifacts']:
                    ext = art.get('language', 'txt')
                    path = (args.work_dir /
                            f"artifact_code_{art['index']}.{ext}")
                    path.write_text(
                        art['content'], encoding='utf-8'
                    )
                print(f"   Saved {len(result['artifacts'])} "
                      f"artifact files to {args.work_dir}/")

            # Save JSON if work dir exists
            if args.work_dir and args.work_dir.exists():
                json_path = args.work_dir / "conversation.json"
                json_path.write_text(json.dumps({
                    'metadata': result['metadata'],
                    'chat_metadata': result.get('chat_metadata'),
                    'messages': result['messages'],
                }, indent=2), encoding='utf-8')

            print(f"\n🎉 Success! "
                  f"{args.output.absolute()}")
            incomplete = _incomplete_parts(
                result['messages'], saved_diagrams)
            if incomplete:
                print("\n⚠️  Some parts of this chat are not fully "
                      "in the file:")
                for item in incomplete:
                    print(f"   - {item}")
                print("   To keep a full copy of the page as a backup, "
                      "re-run with --keep-html")
            print("\n" + "=" * 70)
            print("📋 To continue this conversation:")
            print("   1. Open a new Claude Desktop chat")
            print(f"   2. Attach {args.output}")
            print("   3. Paste this prompt:")
            print()
            print(f'   "{RESUME_PROMPT}"')
            print("=" * 70)

        else:  # PDF
            pdf_source = result['pdf_path']
            if pdf_source and pdf_source != args.output:
                shutil.move(str(pdf_source), str(args.output))

            if not user_specified_output:
                auto = _compute_auto_filename(
                    provider=args.provider,
                    url=args.url,
                    chat_metadata=result.get('chat_metadata'),
                    format_type=args.format,
                    output_dir=args.output.parent,
                    title_override=args.slug,
                )
                if auto != args.output:
                    args.output.rename(auto)
                    args.output = auto

            print(f"\n🎉 Success! PDF created:")
            print(f"   {args.output.absolute()}")

        # Clean up empty work dir
        if (args.work_dir and args.work_dir.exists()
                and not any(args.work_dir.iterdir())):
            args.work_dir.rmdir()

        print()
        return 0

    except KeyboardInterrupt:
        print("\n\n❌ Cancelled by user")
        return 1

    except Exception as e:
        print(f"\n❌ Error: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    exit(main())
