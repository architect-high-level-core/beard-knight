#!/usr/bin/env python3
"""
make_audio.py - generate a read-aloud MP3 for Jekyll posts with free edge-tts.

USAGE (run from the repo root; paths are resolved relative to the repo):

    # one post (the daily routine uses this for each new post, always with --chapters)
    /workspace/.venv-tts/bin/python scripts/make_audio.py --chapters _posts/2026-11-03-my-post.md

    # German audio for a post that has a German voice script (writes assets/audio/<slug>-de.mp3)
    /workspace/.venv-tts/bin/python scripts/make_audio.py --chapters --lang de _posts/2026-11-03-my-post.md
    # ... or with an explicit script file
    /workspace/.venv-tts/bin/python scripts/make_audio.py --chapters --lang de --script path/to/my-post.voice-de.txt _posts/2026-11-03-my-post.md

    # options
    --lang en|de     en (default): normal audio -> assets/audio/<slug>.mp3, front matter audio*.
                     de: German audio -> assets/audio/<slug>-de.mp3, front matter audio_de, audio_de_voice,
                     audio_de_duration, audio_de_chapters; voice Conrad (de-DE-ConradNeural); needs a German voice script
                     (--script or <slug>.voice-de.txt), posts without one are skipped.
    --script FILE    voice script = the spoken text instead of the post body (see VOICE SCRIPTS below)
    --force          regenerate even if the post already has `audio:` (`audio_de:`) and the MP3 exists
    --voice NAME     force a voice (Andrew | Guy | Ryan | Conrad | Killian); default: Andrew (en), Conrad (de).
                     Re-running an English post with --chapters keeps the voice recorded in its `audio_voice`.
    --text-only      only print the spoken text (no TTS, no file changes); add --chapters to see the sections
    --edge-tts PATH  edge-tts binary (default: /workspace/.venv-tts/bin/edge-tts or $EDGE_TTS)
    --chapters       (use for every post) synthesize section by section, join the parts, measure each section's exact
                     start time and write it to front matter as `audio_chapters:` (list of {t: seconds, title: "..."}).
                     Without this flag no chapters are written (and a stale `audio_chapters` is removed when audio is
                     regenerated). Sections under 60 s are merged into the previous chapter, at most 10 chapters.

SPOKEN TEXT (all new audio): only the pure article text.
  * Left out: "Sources" / "References" sections and "Original article(s):" / "Sources:" lines (and the list under a
    bare "Sources" label), all image captions and credits (alt text, `*Photo: ...*`, `Image credit: ...`,
    italic caption under an image, <figcaption>), footnotes, link-only lines, URLs, Liquid, HTML.
  * A closing sentence is appended: "This brings us to the end of the article." (German:
    "Damit sind wir am Ende des Artikels angekommen."). It is not added twice if the script already ends with it.

VOICE SCRIPTS: if a file <slug>.voice-en.txt (German: <slug>.voice-de.txt) exists in /workspace/blog-handover/beard-knight/,
  posts-en/voice/, posts-en/published/ or posts-en/published/voice/ (or $HANDOVER_DIR), or --script FILE is given, its text is
  spoken instead of the post body. Plain UTF-8 text, paragraphs separated by blank lines, spoken exactly as written
  (the article title is NOT added automatically). Chapters come from the lines starting with `## ` (the heading is
  spoken and becomes the chapter title; text before the first `## ` line is the "Intro" / "Einleitung" chapter). Without
  `## ` lines the English chapters are matched from the post's H2 headings by text position as best as possible
  (German: proportional position, generic titles "Teil 2", ...), so keep `## Heading` lines in scripts.

WHAT IT DOES for each post file:
  1. Builds the spoken text/sections (post body or voice script, see above).
  2. Runs edge-tts (pitch -5Hz, rate -10% = speed 0.9) in ~6000-char paragraph chunks, retrying each
     chunk up to 3 times on errors (then paragraph by paragraph as a fallback), joins them losslessly with ffmpeg, and writes
     assets/audio/<slug>.mp3 (<slug>-de.mp3) as mono ~48 kbps (24 kHz).
  3. Adds/updates the front matter keys (audio* or audio_de*) incl. duration (m:ss) and chapters,
     leaving every other front matter line (dates etc.) byte-for-byte unchanged. The English and German keys never
     touch each other.

After running: git add assets/audio _posts && git commit && git push.
Only free services are used. Exit code is non-zero if any post failed.
"""
import argparse, html, os, random, re, shutil, subprocess, sys, tempfile, time, json
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
POSTS = REPO / "_posts"
AUDIO_DIR = REPO / "assets" / "audio"
VOICES = {"Guy": "en-US-GuyNeural", "Andrew": "en-US-AndrewNeural", "Ryan": "en-GB-RyanNeural"}
# Opt-in only (never picked at random): German male voice for German-language posts
EXTRA_VOICES = {"Conrad": "de-DE-ConradNeural", "Killian": "de-DE-KillianNeural"}
ALL_VOICES = {**VOICES, **EXTRA_VOICES}
PITCH, RATE = "-5Hz", "-10%"
EDGE_TTS = os.environ.get("EDGE_TTS", "/workspace/.venv-tts/bin/edge-tts")

SKIP_HEADING = re.compile(r"^(sources?|references?|further reading|links?|original articles?|credits?|image credits?|photo credits?|image sources?|footnotes?|notes|bibliography|quellen(?:angaben)?|bildnachweis|weiterf\u00fchrende links|weiterlesen|literatur)\b", re.I)
SKIP_LINE = re.compile(r"^(original (?:articles?|sources?)|sources?|source links?|image|image credit|image source|photo|photo credit|header image|credit|illustration|links?|picture|photograph|screenshot|chart|graphic|diagram|quelle|quellen|bild|foto|bildnachweis)\s*:|^(photo|image|picture|illustration|photograph)\s+(by|via|courtesy of|credit)\b", re.I)
SOURCE_LABEL = re.compile(r"^(original (?:articles?|sources?)|sources?|source links?|references?|further reading|links?|quellen)\s*:?$", re.I)
CAPTION_HINT = re.compile(r"(?<![\w-])(photos?|photographs?|images?|pictures?|illustrations?|charts?|graphics?|diagrams?|maps?|screenshots?|figures?|credits?|courtesy|sources?)\s*:|\b(CC[ -]BY|CC0|public domain|Wikimedia Commons|Unsplash|Pixabay|Pexels|Getty|licen[cs]ed? under)\b", re.I)
IMAGE_LINE = re.compile(r"^\[?!\[[^\]]*\]\([^)]*\)(?:\]\([^)]*\))?\s*(?:\{:[^}]*\})?$")

# Spoken-text language tables. `lang` of a track: "en" (the normal audio) or "de" (German audio, voice script required)
LANGS = {
    "en": dict(voice="Andrew", closing="This brings us to the end of the article.", intro="Intro", part="Part",
               num="number ", gt="more than ", lt="less than ", km2=" square kilometres", m2=" square metres",
               amp=" and ", approx="about ", to=" to ", frm=" from "),
    "de": dict(voice="Conrad", closing="Damit sind wir am Ende des Artikels angekommen.", intro="Einleitung", part="Teil",
               num="Nummer ", gt="mehr als ", lt="weniger als ", km2=" Quadratkilometer", m2=" Quadratmeter",
               amp=" und ", approx="etwa ", to=" zu ", frm=" von "),
}
HANDOVER_DIR = Path(os.environ.get("HANDOVER_DIR", "/workspace/blog-handover/beard-knight"))
# where `<slug>.voice-<lang>.txt` is looked up when --script is not given (first hit wins)
SCRIPT_DIRS = [HANDOVER_DIR, HANDOVER_DIR / "voice", HANDOVER_DIR / "published", HANDOVER_DIR / "published" / "voice"]


# ---------------------------------------------------------------- front matter
def split_front_matter(raw):
    m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", raw, re.S)
    if not m:
        raise ValueError("no YAML front matter")
    return m.group(1), raw[m.end():]


def fm_get(fm, key):
    m = re.search(r"^" + re.escape(key) + r":[ \t]*(.*)$", fm, re.M)
    if not m:
        return None
    v = m.group(1).strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
        v = v.replace('\\"', '"') if m.group(1).strip()[0] == '"' else v.replace("''", "'")
    return v


def slug_of(path, fm):
    s = fm_get(fm, "slug")
    if s:
        return s
    return re.sub(r"^\d{4}-\d{2}-\d{2}-", "", path.stem)


def yaml_str(t):
    return '"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"'


def set_audio_front_matter(path, slug, voice_short, duration, chapters=None, lang="en"):
    """Write audio keys. lang="en": audio, audio_voice, audio_duration, audio_chapters.
    lang="de": audio_de, audio_de_voice, audio_de_duration, audio_de_chapters (English keys stay untouched)."""
    pre = "audio" if lang == "en" else "audio_" + lang
    suffix = "" if lang == "en" else "-" + lang
    raw = path.read_text(encoding="utf-8")
    m = re.match(r"^(---[ \t]*\r?\n)(.*?)(\r?\n---[ \t]*\r?\n?)", raw, re.S)
    head, fm, tail = m.group(1), m.group(2), m.group(3)
    lines, skipping = [], False
    for l in fm.split("\n"):
        if re.match(r"^" + pre + r"_chapters:", l):       # block list: drop it and its indented items
            skipping = True; continue
        if skipping and re.match(r"^\s+\S|^-\s", l):
            continue
        skipping = False
        if not re.match(r"^(" + pre + "|" + pre + "_voice|" + pre + "_duration):", l):
            lines.append(l)
    lines += [f"{pre}: /assets/audio/{slug}{suffix}.mp3", f"{pre}_voice: {voice_short}", f'{pre}_duration: "{duration}"']
    if chapters:
        lines.append(f"{pre}_chapters:")
        lines += [f"  - {{t: {c['t']}, title: {yaml_str(c['title'])}}}" for c in chapters]
    path.write_text(head + "\n".join(lines) + tail + raw[m.end():], encoding="utf-8")


# ---------------------------------------------------------------- text extraction
def inline_clean(s, lang="en"):
    L = LANGS.get(lang, LANGS["en"])
    s = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", " ", s)                 # liquid
    s = re.sub(r"\{:[^}]*\}", " ", s)                              # kramdown attrs
    s = re.sub(r"\[\^[^\]]+\]", "", s)                             # footnote refs
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)                    # images
    s = re.sub(r"!\[[^\]]*\]\[[^\]]*\]", " ", s)
    s = re.sub(r"<https?://[^>]+>", " ", s)                        # autolinks
    s = re.sub(r"\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)", r"\1", s)  # [text](url)
    s = re.sub(r"\[([^\]]+)\]\[[^\]]*\]", r"\1", s)                # [text][ref]
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>", ". ", s, flags=re.I)
    s = re.sub(r"</?[A-Za-z][^>]*>", " ", s)                       # html tags
    s = re.sub(r"\bhttps?://\S+|\bwww\.\S+", " ", s)               # bare urls
    s = re.sub(r"`([^`]*)`", r"\1", s)                             # inline code
    s = re.sub(r"(\*\*|__)(.+?)\1", r"\2", s)                      # bold
    s = re.sub(r"(?<![\w*])[*_](?!\s)(.+?)(?<!\s)[*_](?![\w*])", r"\1", s)  # italic
    s = s.replace("**", "").replace("~~", "")
    s = re.sub(r"\((?:original )?sources?:[^)]*\)\.?", " ", s, flags=re.I)      # "(Sources: ...)"
    s = re.sub(r"(?<=[.!?])\s+(?:original )?sources?:[^\n]*$", " ", s, flags=re.I)  # trailing "Sources: a; b."
    s = re.sub(r"(?<!\w)\*+(?=\w)|(?<=[\w.%)])\*+(?!\w)", "", s)              # stray asterisks (footnote marks)
    s = re.sub(r"#(\d)", lambda m: L["num"] + m.group(1), s)
    s = re.sub(r"(^|\s)>\s?(?=\d)", lambda m: m.group(1) + L["gt"], s)
    s = re.sub(r"(^|\s)<\s?(?=\d)", lambda m: m.group(1) + L["lt"], s)
    s = html.unescape(s)
    s = re.sub(r"(?<=\w)\s?km²", L["km2"], s)                      # spoken units
    s = re.sub(r"(?<=\w)\s?m²", L["m2"], s)
    s = (s.replace("→", L["to"]).replace("←", L["frm"]).replace("·", ",").replace("•", ",")
          .replace("&", L["amp"]).replace("≈", L["approx"]).replace("~", L["approx"])
          .replace("–", ", ").replace("—", ", ").replace("|", ", "))
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    s = re.sub(r"([,;:])\s*(?=[,.;:])", "", s)
    s = re.sub(r"\(\s*[,.;:]?\s*\)", "", s)                        # empty parens after url removal
    s = re.sub(r"\s{2,}", " ", s).strip(" ,;")
    return s


def end_punct(s):
    s = s.rstrip()
    if s and s[-1] not in ".!?:;\"'”’)":
        s += "."
    elif s and s[-1] == ":":
        s = s[:-1] + "."
    return s


def is_link_only(s):
    """True for a line that consists only of links / URLs (and separators), e.g. '- [Reuters](https://...)'."""
    t = s
    had = bool(re.search(r"\]\(|\]\[|https?://|www\.", t))
    if not had:
        return False
    t = re.sub(r"!?\[[^\]]*\]\((?:[^()]|\([^)]*\))*\)", "", t)
    t = re.sub(r"!?\[[^\]]*\]\[[^\]]*\]", "", t)
    t = re.sub(r"<https?://[^>]+>|\bhttps?://\S+|\bwww\.\S+", "", t)
    t = re.sub(r"\{:[^}]*\}", "", t)
    t = re.sub(r"[\s·•|,;:–—\-()*_>`/\[\]]+", "", t)
    return t == ""


def _walk(body, split_level=None, lang="en"):
    """Walk markdown-ish text and return (entries, marks, split_level). `entries` is the list of spoken
    paragraphs / headings / list items; `marks` is [(index into entries, heading text)] for every
    heading of `split_level` (2 if the text has `##` headings, else 3 when split_level is None)."""
    body = re.sub(r"<!--.*?-->", " ", body, flags=re.S)
    body = re.sub(r"\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}", " ", body, flags=re.S)
    body = re.sub(r"<figure\b.*?</figure>", " ", body, flags=re.S | re.I)          # figures with captions
    body = re.sub(r"<figcaption\b.*?</figcaption>", " ", body, flags=re.S | re.I)
    out, para = [], []
    skip_level = None      # inside a "Sources"-type section until a heading of same/higher level
    skip_items = False     # after a bare "Sources:" label: skip the list that follows
    prev_image = False     # the previous non-blank line was an image (a caption may follow)
    in_code = False
    if split_level is None:
        split_level = 2 if re.search(r"^##\s+\S", body, re.M) else 3
    marks = []             # (index into `out`, heading text) where a chapter starts

    def flush():
        if para:
            t = inline_clean(" ".join(para), lang)
            if re.search(r"[A-Za-zÄÖÜäöüß]{2}", t):
                out.append(end_punct(t))
            para.clear()

    for line in body.split("\n"):
        st = line.strip()
        if re.match(r"^(```|~~~)", st):
            in_code = not in_code; flush(); continue
        if in_code:
            continue
        h = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", st)
        if h:
            flush()
            level, text = len(h.group(1)), inline_clean(h.group(2), lang)
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if skip_level is None and SKIP_HEADING.match(text):
                skip_level = level
            if skip_level is None and text:
                skip_items = False
                if level == split_level:
                    marks.append((len(out), text))
                out.append(end_punct(text))
            prev_image = False
            continue
        if skip_level is not None:
            continue
        if not st:
            flush(); continue
        was_image, prev_image = prev_image, bool(IMAGE_LINE.match(st))
        if re.match(r"^\[\^[^\]]+\]:", st) or re.match(r"^\[[^\]]+\]:\s*\S+", st):   # footnote / link defs
            flush(); continue
        if re.match(r"^([-*_]\s*){3,}$", st):                                     # hr
            flush(); continue
        if re.match(r"^\|?\s*:?-{2,}", st) and set(st) <= set("|:- "):              # table separator
            continue
        plain = re.sub(r"^[>\s]*", "", st)
        plain = re.sub(r"^([-*+]|\d+[.)])\s+", "", plain)
        probe = re.sub(r"[*_]", "", plain).strip()
        if skip_items:
            if re.match(r"^\s*([-*+]|\d+[.)])\s+", line) or is_link_only(plain):
                flush(); continue
            skip_items = False
        if SKIP_LINE.match(probe):                                              # "Original article: ...", credits
            if SOURCE_LABEL.match(probe):
                skip_items = True
            flush(); continue
        if SOURCE_LABEL.match(probe):                                           # bare "**Sources**" label
            skip_items = True; flush(); continue
        if re.match(r"^[*_].*[*_]$", st) and (CAPTION_HINT.search(st) or (was_image and len(st) <= 300)):
            flush(); continue                                                   # italic image caption / credit
        if is_link_only(plain):                                                 # link-only line
            flush(); continue
        if not re.search(r"[A-Za-zÄÖÜäöüß]{2}", inline_clean(plain, lang)):
            flush(); continue
        if st.startswith("|"):                                                  # table row -> sentence
            flush()
            cells = [inline_clean(c, lang) for c in st.strip("|").split("|")]
            cells = [c for c in cells if c]
            if cells:
                out.append(end_punct(", ".join(cells)))
            continue
        if re.match(r"^\s*([-*+]|\d+[.)])\s+", line):                         # list item = own sentence
            flush()
            t = inline_clean(plain, lang)
            if re.search(r"[A-Za-zÄÖÜäöüß]{2}", t):
                out.append(end_punct(t))
            continue
        para.append(plain)
    flush()
    return out, marks, split_level


def _norm(s):
    return re.sub(r"[^a-zäöüß0-9]+", " ", s.lower()).strip()


def _sections(out, marks, head, intro_name):
    """Cut `out` at the mark positions: [(chapter_name, text), ...]. The first entry is the intro
    (head + text before the first mark); empty chunks are dropped."""
    bounds = [0] + [i for i, _ in marks] + [len(out)]
    names = [intro_name] + [t for _, t in marks]
    res = []
    for k, name in enumerate(names):
        chunk = "\n\n".join(out[bounds[k]:bounds[k + 1]])
        if k == 0 and head:
            chunk = head + ("\n\n" + chunk if chunk else "")
        if chunk.strip():
            res.append((name, chunk + "\n"))
    return res


def extract_text(raw, sections=False, lang=None, closing=True):
    """Spoken text of a post. Only the pure article text: title, then the body as prose. Sources lists,
    "Original article" lines, image captions / credits and link-only lines are left out, and a closing
    sentence is appended (closing=True). With sections=True returns [(chapter_title, text), ...]:
    the first entry is the intro (title + text before the first split heading), then one per H2
    (H3 if the post has no H2). `lang` is the language of the text (default: front matter `lang`, else en)."""
    fm, body = split_front_matter(raw)
    lang = lang or ("de" if (fm_get(fm, "lang") or "").lower() == "de" else "en")
    title = fm_get(fm, "title") or ""
    out, marks, _ = _walk(body, None, lang)
    head = end_punct(inline_clean(title, lang))
    if closing:
        out.append(LANGS[lang]["closing"])
    if sections:
        return _sections(out, marks, head, LANGS[lang]["intro"])
    return head + "\n\n" + "\n\n".join(out) + "\n"


# ---------------------------------------------------------------- voice scripts
def find_script(slug, post_path, lang):
    """Voice script next to the handover .md: <slug>.voice-<lang>.txt (also <date>-<slug>.voice-<lang>.txt)
    in HANDOVER_DIR, HANDOVER_DIR/voice, HANDOVER_DIR/published or HANDOVER_DIR/published/voice."""
    for d in SCRIPT_DIRS:
        for stem in (slug, post_path.stem):
            f = d / f"{stem}.voice-{lang}.txt"
            if f.is_file():
                return f
    return None


def _tokens(s):
    return set(re.findall(r"[a-zäöüß0-9]{4,}", s.lower()))


def match_post_chapters(out, post_raw, lang):
    """The script has no `## ` lines: place the chapter starts of the post's H2s (H3 if no H2) in the script
    by text position. English: best word overlap of the heading + first two paragraphs of the post section
    with the script (in order), else proportional position. German (other language than the post): proportional
    position and generic titles "Teil 2", "Teil 3", ... Returns [(entry index, title)]."""
    _, body = split_front_matter(post_raw)
    pout, pmarks, _ = _walk(body, None, "en")
    if not pmarks or not out:
        return []
    wc = lambda e: len(e.split())
    p_total = max(1, sum(wc(e) for e in pout))
    s_cum, c = [], 0
    for e in out:
        s_cum.append(c); c += wc(e)
    s_total = max(1, c)
    res, prev = [], 0
    for k, (pi, title) in enumerate(pmarks):
        f = sum(wc(e) for e in pout[:pi]) / p_total
        idx = None
        if lang == "en":
            A = _tokens(" ".join(pout[pi:pi + 3]))
            best, best_i = 0.0, None
            for i in range(prev + 1, len(out)):
                own = A & _tokens(out[i])           # the chapter start itself counts double
                rest = (A & _tokens(" ".join(out[i + 1:i + 3]))) - own
                sc = (2 * len(own) + len(rest)) / max(1, 2 * len(A))
                if sc > best + 1e-9:
                    best, best_i = sc, i
            if best_i is not None and best >= 0.25:
                idx = best_i
        if idx is None:
            idx = next((i for i in range(len(out)) if s_cum[i] >= f * s_total), len(out))
            idx = max(idx, prev + 1)
        if idx >= len(out):
            break
        name = title if lang == "en" else f"{LANGS[lang]['part']} {len(res) + 2}"
        res.append((idx, name)); prev = idx
    return res


def extract_script(text, lang="en", post_raw=None, closing=True):
    """Spoken sections [(chapter_name, text)] from a voice script. The script is spoken as written
    (headings included, the article title is NOT added). Chapters = lines starting with `## `; text before
    the first one is the intro. Without any `## ` line the chapters are derived from the post's H2s
    (match_post_chapters). Sources/caption/link-only lines are filtered like in a post."""
    text = text.replace("\r\n", "\n").lstrip("\ufeff")
    out, marks, _ = _walk(text, 2, lang)
    guessed = False
    if not marks and post_raw is not None:
        marks = match_post_chapters(out, post_raw, lang); guessed = bool(marks)
    if closing and not (out and _norm(out[-1]) == _norm(LANGS[lang]["closing"])):
        out.append(LANGS[lang]["closing"])
    return _sections(out, marks, "", LANGS[lang]["intro"]), guessed


# ---------------------------------------------------------------- audio
def probe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration,bit_rate:stream=channels,sample_rate",
                        "-of", "json", str(path)], capture_output=True, text=True, check=True)
    j = json.loads(r.stdout)
    st = j["streams"][0]
    return float(j["format"]["duration"]), int(st.get("channels", 1)), int(j["format"].get("bit_rate", 0))


def fmt_dur(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def chunks_of(text, limit=6000):
    """Split at paragraph boundaries into pieces of at most ~limit chars (long single
    requests sometimes fail with NoAudioReceived; small pieces are reliable)."""
    out, cur = [], ""
    for para in [p for p in text.split("\n\n") if p.strip()]:
        if cur and len(cur) + len(para) + 2 > limit:
            out.append(cur); cur = ""
        cur = (cur + "\n\n" + para) if cur else para
    if cur:
        out.append(cur)
    return out


def tts_piece(text, voice, dst, tries=3):
    tf = dst.with_suffix(".txt"); tf.write_text(text, encoding="utf-8")
    last = ""
    for i in range(1, tries + 1):
        try:
            r = subprocess.run([EDGE_TTS, "--voice", voice, f"--pitch={PITCH}", f"--rate={RATE}", "-f", str(tf),
                                "--write-media", str(dst)], capture_output=True, text=True,
                               timeout=120 + len(text) // 20)
            if r.returncode == 0 and dst.exists() and dst.stat().st_size > 1000:
                return
            last = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
            last = last[0][-300:]
        except subprocess.TimeoutExpired:
            last = "timeout"
        print(f"  edge-tts attempt {i}/{tries} failed: {last}", file=sys.stderr)
        time.sleep(5 * i)
    raise RuntimeError("edge-tts failed after %d attempts: %s" % (tries, last))


def tts(text, voice, out, tries=3):
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        parts = []
        for n, piece in enumerate(chunks_of(text)):
            dst = td / f"part{n:03d}.mp3"
            try:
                tts_piece(piece, voice, dst, tries)
                parts.append(dst)
                continue
            except RuntimeError:
                print(f"  chunk {n} failed; retrying paragraph by paragraph", file=sys.stderr)
            # fallback: one request per paragraph; a paragraph that still fails is retried
            # once more with only letters, digits and basic punctuation
            for k, para in enumerate(p for p in piece.split("\n\n") if p.strip()):
                pd = td / f"part{n:03d}_{k:03d}.mp3"
                try:
                    tts_piece(para, voice, pd, 2)
                except RuntimeError:
                    clean = re.sub(r"[^A-Za-z0-9 .,;:!?'()%-]+", " ", para)
                    clean = re.sub(r"\s{2,}", " ", clean).strip()
                    tts_piece(clean, voice, pd, tries)
                parts.append(pd)
        lst = td / "list.txt"
        lst.write_text("".join(f"file '{p}'\n" for p in parts))
        joined = td / "joined.mp3"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)], check=True)
        dur, ch, br = probe(joined)
        if ch != 1 or br > 56000:
            enc = td / "e.mp3"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(joined), "-ac", "1", "-b:a", "48k", str(enc)], check=True)
            joined = enc
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(joined), out)
    return probe(out)[0]


def short_title(h, limit=40):
    """'4. Why would Tesla build it? Purposes and motives' -> 'Why would Tesla build it?'"""
    t = re.sub(r"^\d+(\.\d+)*[.)]?\s+", "", h).strip()
    for sep in ("? ", ": ", ". ", " - "):
        i = t.find(sep)
        if 8 <= i:
            t = t[:i + (1 if sep == "? " else 0)]
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return t


def merge_chapters(chs, min_len=60, max_n=10):
    """Keep only main chapters: a section shorter than `min_len` seconds is merged into the
    previous chapter, and if more than `max_n` remain the shortest ones are merged away."""
    chs = [dict(c) for c in chs]
    def drop(i):
        chs[i - 1]["d"] += chs[i]["d"]; del chs[i]
    i = 1
    while i < len(chs):
        if chs[i]["d"] < min_len: drop(i)
        else: i += 1
    while len(chs) > max_n:
        i = min(range(1, len(chs)), key=lambda k: chs[k]["d"]); drop(i)
    return [{"t": c["t"], "title": c["title"]} for c in chs]


def tts_chapters(sections, voice, out):
    """Synthesize every section separately, join losslessly, return (duration, chapters).
    Start times are the cumulative durations of the parts measured with ffprobe."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        parts, chapters, t = [], [], 0.0
        for n, (name, text) in enumerate(sections):
            dst = td / f"sec{n:02d}.mp3"
            d = tts(text, voice, dst)
            chapters.append({"t": int(round(t)), "title": short_title(name), "d": d})
            parts.append(dst); t += d
            print(f"  section {n}: start {fmt_dur(chapters[-1]['t'])} ({d:.0f}s) {chapters[-1]['title']}", file=sys.stderr)
        chapters = merge_chapters(chapters)
        lst = td / "list.txt"
        lst.write_text("".join(f"file '{p}'\n" for p in parts))
        joined = td / "joined.mp3"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)], check=True)
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(joined), out)
    total = probe(out)[0]
    print(f"  sum of parts {t:.1f}s, joined file {total:.1f}s", file=sys.stderr)
    return total, chapters


def pick_voice(slug, forced=None, lang="en"):
    return forced or LANGS[lang]["voice"]


def process(path, force=False, voice=None, text_only=False, chapters=False, lang="en", script=None):
    """lang="en": the normal read-aloud track (assets/audio/<slug>.mp3, keys audio*). Spoken text = the post body
    or, if a voice script exists (--script FILE, or <slug>.voice-en.txt in the handover folders), that script.
    lang="de": German track (assets/audio/<slug>-de.mp3, keys audio_de*), needs a German voice script."""
    raw = path.read_text(encoding="utf-8")
    fm, _ = split_front_matter(raw)
    if (fm_get(fm, "published") or "").lower() == "false":
        print(f"skip (unpublished): {path.name}"); return None
    slug = slug_of(path, fm)
    de = lang == "de"
    key = "audio_de" if de else "audio"
    script_file = Path(script).resolve() if script else find_script(slug, path, lang)
    if de and not script_file:
        print(f"skip (no German voice script {slug}.voice-de.txt): {path.name}"); return None
    if script_file:
        if not script_file.is_file():
            raise FileNotFoundError(f"voice script not found: {script_file}")
        sections, guessed = extract_script(script_file.read_text(encoding="utf-8"), lang, raw)
        print(f"  voice script: {script_file}" + ("  (no '## ' lines: chapters guessed from the post's H2s)" if guessed else ""), file=sys.stderr)
        if de and len(sections) > 1 and not any(re.match(r"^## \S", l) for l in script_file.read_text(encoding="utf-8").split("\n")):
            print("  WARNING: German script has no '## Heading' lines; chapters are generic 'Teil n'. Add '## ' headings.", file=sys.stderr)
    else:
        sections = extract_text(raw, sections=True)
    text = "\n\n".join(t.strip() for _, t in sections) + "\n"
    if text_only:
        if chapters:
            for name, t in sections:
                print(f"===== [{name}] =====\n{t}")
        else:
            print(text)
        return None
    out = AUDIO_DIR / f"{slug}{'-de' if de else ''}.mp3"
    if not force and fm_get(fm, key) and out.exists():
        print(f"skip (has {key}): {path.name}"); return None
    if de:
        v = voice or LANGS["de"]["voice"]
    else:
        v = voice or (fm_get(fm, "audio_voice") if chapters else None) or pick_voice(slug, None, lang)
    t0 = time.time()
    chs = None
    if chapters:
        dur, chs = tts_chapters(sections, ALL_VOICES[v], out)
    else:
        dur = tts(text, ALL_VOICES[v], out)
    set_audio_front_matter(path, slug, v, fmt_dur(dur), chs, lang)
    print(f"ok  {path.name}  lang={lang}  voice={v}  dur={fmt_dur(dur)}  size={out.stat().st_size//1024} KB  ({time.time()-t0:.0f}s)")
    return v


def post_sort_key(p):
    fm, _ = split_front_matter(p.read_text(encoding="utf-8"))
    return (p.name[:10], fm_get(fm, "date") or "", p.name)


def main():
    global EDGE_TTS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("posts", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--voice", choices=sorted(ALL_VOICES))
    ap.add_argument("--text-only", action="store_true")
    ap.add_argument("--chapters", action="store_true")
    ap.add_argument("--lang", choices=sorted(LANGS), default="en",
                    help="en (default): normal audio -> <slug>.mp3, keys audio*; de: German audio -> <slug>-de.mp3, keys audio_de*")
    ap.add_argument("--script", metavar="FILE", help="voice script used as the spoken text instead of the post body")
    ap.add_argument("--edge-tts", default=EDGE_TTS)
    a = ap.parse_args()
    EDGE_TTS = a.edge_tts
    files = [Path(p).resolve() for p in a.posts]
    if a.all:
        files = sorted(POSTS.glob("*.md"), key=post_sort_key, reverse=True)
    if not files:
        ap.error("give post files or --all")
    if a.script and len(files) != 1:
        ap.error("--script needs exactly one post file")
    failed = []
    for f in files:
        try:
            process(f, a.force, a.voice, a.text_only, a.chapters, a.lang, a.script)
        except Exception as e:
            failed.append(f.name); print(f"FAIL {f.name}: {e}", file=sys.stderr)
    if failed:
        print("failed:", ", ".join(failed), file=sys.stderr); sys.exit(1)


if __name__ == "__main__":
    main()
