#!/usr/bin/env python3
"""
Read-Along EPUB Automation Tool

Automates the tedious process of enabling read-along (media overlays) in EPUB 3.0 files.

Steps automated:
  1. Unpack EPUB
  2. Wrap words in <span> tags with unique IDs
  3. Generate word-level timestamps via WhisperX (or import Audacity labels)
  4. Generate SMIL files from timestamps
  5. Update content.opf with media overlay metadata
  6. Update HTML declarations for read-along namespaces
  7. Add media overlay CSS
  8. Repack EPUB

Usage:
  python readalong.py prepare <epub_file> --narration audio.mp3  # Unpack + inject audio
  python readalong.py wrap <epub_dir> [--exclude ...]             # Wrap words in spans
  python readalong.py narrate <epub_dir> [--engine edge|elevenlabs|openai]  # Generate narration
  python readalong.py align <epub_dir> [--method whisperx|audacity]  # Generate timestamps
  python readalong.py smil <epub_dir>                             # Generate SMIL files
  python readalong.py finalize <epub_dir> [--overlaycolor yellow] # Update OPF, HTML, CSS
  python readalong.py pack <epub_dir>                             # Repack into EPUB
  python readalong.py auto <epub_file> [--narrate --engine edge]  # Run full pipeline
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

NAMESPACES = {
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
    "smil": "http://www.w3.org/ns/SMIL",
    "xhtml": "http://www.w3.org/1999/xhtml",
}

# Register namespaces so ET doesn't mangle prefixes
for prefix, uri in NAMESPACES.items():
    ET.register_namespace(prefix if prefix != "opf" else "", uri)
ET.register_namespace("dc", NAMESPACES["dc"])

DEFAULT_OVERLAY_COLOR = "yellow"

def media_overlay_css(color: str = DEFAULT_OVERLAY_COLOR) -> str:
    """Generate media overlay CSS with the given highlight color."""
    return f"""
/* Read-along media overlay highlight */
.-epub-media-overlay-active {{
    color: red !important;
    background-color: {color};
}}
"""

SMIL_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"
profile="http://www.idpf.org/epub/30/profile/content/">
<body>
{pars}
</body>
</smil>
"""

PAR_TEMPLATE = """<par id="par{par_id}">
<text src="{xhtml_ref}#{word_id}" />
<audio src="{audio_ref}" clipBegin="{begin}s" clipEnd="{end}s" />
</par>"""

READ_ALONG_HTML_NS = (
    'xmlns:ibooks="http://apple.com/ibooks/html-extensions" '
    'xmlns:epub="http://www.idpf.org/2007/ops"'
)

# State file stored in the unpacked EPUB directory
STATE_FILE = ".readalong_state.json"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_FFMPEG_PATH_READY = False


def _ensure_portable_ffmpeg() -> None:
    """Ensure a cross-platform ffmpeg binary is on PATH for WhisperX.

    WhisperX's load_audio shells out to `ffmpeg`. On machines without a
    system ffmpeg (common on Windows and fresh macOS installs), we fall
    back to the static binary shipped by the `imageio-ffmpeg` pip package.
    """
    global _FFMPEG_PATH_READY
    if _FFMPEG_PATH_READY:
        return
    try:
        import imageio_ffmpeg
    except ImportError:
        _FFMPEG_PATH_READY = True
        return
    ffmpeg_dir = os.path.dirname(imageio_ffmpeg.get_ffmpeg_exe())
    current = os.environ.get("PATH", "")
    if ffmpeg_dir not in current.split(os.pathsep):
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + current
    _FFMPEG_PATH_READY = True


def find_oebps_dir(epub_dir: Path) -> Path:
    """Locate the OEBPS (or equivalent) content directory."""
    container_xml = epub_dir / "META-INF" / "container.xml"
    if container_xml.exists():
        tree = ET.parse(container_xml)
        root = tree.getroot()
        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rootfile = root.find(".//c:rootfile", ns)
        if rootfile is not None:
            opf_path = rootfile.get("full-path", "")
            return epub_dir / Path(opf_path).parent
    # Fallback: look for common names
    for name in ["OEBPS", "OPS", "EPUB", "Content"]:
        candidate = epub_dir / name
        if candidate.is_dir():
            return candidate
    return epub_dir


def find_content_opf(epub_dir: Path) -> Path:
    """Find the content.opf file."""
    container_xml = epub_dir / "META-INF" / "container.xml"
    if container_xml.exists():
        tree = ET.parse(container_xml)
        root = tree.getroot()
        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rootfile = root.find(".//c:rootfile", ns)
        if rootfile is not None:
            return epub_dir / rootfile.get("full-path", "")
    # Fallback
    for opf in epub_dir.rglob("*.opf"):
        return opf
    raise FileNotFoundError("Cannot find content.opf in the EPUB directory")


def working_dir_for(epub_dir: Path) -> Path:
    """Return the _working sibling directory for an unpacked EPUB directory."""
    return epub_dir.parent / f"{epub_dir.name}_working"


def load_state(epub_dir: Path) -> dict:
    """Load processing state from the working directory."""
    # Try _working directory first, fall back to epub_dir for backwards compat
    for base in [working_dir_for(epub_dir), epub_dir]:
        state_path = base / STATE_FILE
        if state_path.exists():
            return json.loads(state_path.read_text())
    return {}


def save_state(epub_dir: Path, state: dict):
    """Save processing state to the working directory."""
    work_dir = working_dir_for(epub_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    state_path = work_dir / STATE_FILE
    state_path.write_text(json.dumps(state, indent=2))


def seconds_to_smil_clock(seconds: float) -> str:
    """Convert seconds to SMIL clock value H:MM:SS.mmm."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:06.3f}"


def get_audio_duration(audio_path: Path) -> str:
    """Get audio duration as H:MM:SS.mmm. Tries ffprobe, then mutagen."""
    # Try ffprobe first
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
            capture_output=True, text=True, check=True,
        )
        return seconds_to_smil_clock(float(result.stdout.strip()))
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        pass

    # Try mutagen (pure Python)
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(str(audio_path))
        if audio and audio.info:
            return seconds_to_smil_clock(audio.info.length)
    except ImportError:
        pass
    except Exception:
        pass

    return "0:00:00.000"


def extract_text_from_xhtml(xhtml_path: Path) -> list[str]:
    """Extract visible text words from an XHTML file, preserving order."""
    content = xhtml_path.read_text(encoding="utf-8")
    # Parse the body content
    # Remove XML declaration and DOCTYPE to simplify parsing
    body_match = re.search(r"<body[^>]*>(.*?)</body>", content, re.DOTALL)
    if not body_match:
        return []
    body_html = body_match.group(1)
    # Strip HTML tags
    text = re.sub(r"<[^>]+>", " ", body_html)
    # Decode common entities
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&#x27A4;", "").replace("&#x2716;", "").replace("&#x2735;", "")
    text = re.sub(r"&#x[0-9a-fA-F]+;", "", text)
    text = re.sub(r"&#\d+;", "", text)
    text = text.replace("&nbsp;", " ")
    # Split into words
    words = text.split()
    return [w for w in words if w.strip()]


def generate_script(oebps: Path, xhtml_files: list[str], book_name: str,
                    working_dir: Path, exclude: set[str] | None = None) -> int:
    """Generate narration scripts (HTML + TXT) listing all text to be recorded.

    Creates two files in working_dir:
      - {book_name}_script.html  (preserves bold/italic/headings for dubbing talent)
      - {book_name}_script.txt   (plain text for TTS engines)

    Returns the number of pages included.
    """
    exclude = exclude or set()
    # Allowed inline tags to keep in the HTML version
    KEEP_TAGS = {"b", "i", "em", "strong", "br"}

    txt_lines = []
    html_parts = [
        "<!DOCTYPE html>",
        "<html><head>",
        f"<meta charset='utf-8'><title>{book_name} — Narration Script</title>",
        "<style>",
        "body { font-family: Georgia, serif; max-width: 700px; margin: 2em auto; "
        "line-height: 1.6; color: #222; }",
        "h2 { color: #555; border-bottom: 1px solid #ccc; padding-bottom: 4px; "
        "margin-top: 2em; }",
        "p { margin: 0.4em 0; }",
        ".page-info { font-size: 0.85em; color: #888; }",
        "</style>",
        "</head><body>",
        f"<h1>{book_name} — Narration Script</h1>",
    ]

    page_num = 0
    for xhtml_rel in xhtml_files:
        xhtml_name = Path(xhtml_rel).name
        if xhtml_name in exclude:
            continue
        xhtml_path = oebps / xhtml_rel
        if not xhtml_path.exists():
            continue
        words = extract_text_from_xhtml(xhtml_path)
        if not words:
            continue
        page_num += 1

        txt_lines.append(f"--- Page {page_num}: {xhtml_name} ---")
        html_parts.append(f'<h2>Page {page_num} <span class="page-info">({xhtml_name})</span></h2>')

        content = xhtml_path.read_text(encoding="utf-8")
        body_match = re.search(r"<body[^>]*>(.*?)</body>", content, re.DOTALL)
        if body_match:
            body = body_match.group(1)
            # Extract each <p> and <h1>-<h6>
            elements = re.findall(r"<(p|h[1-6])\b[^>]*>(.*?)</\1>", body, re.DOTALL)
            for tag, inner in elements:
                # Plain text version: strip all tags
                text = re.sub(r"<[^>]+>", " ", inner).strip()
                text = re.sub(r"\s+", " ", text)
                text = re.sub(r"&#x[0-9a-fA-F]+;", "", text).strip()
                if not text:
                    continue
                txt_lines.append(text)

                # HTML version: keep allowed inline tags, strip the rest
                def _strip_tag(m):
                    full = m.group(0)
                    tag_name = re.match(r"</?(\w+)", full)
                    if tag_name and tag_name.group(1).lower() in KEEP_TAGS:
                        return full
                    return " "
                rich = re.sub(r"<[^>]+>", _strip_tag, inner).strip()
                rich = re.sub(r"&#x[0-9a-fA-F]+;", "", rich).strip()
                rich = re.sub(r"\s+", " ", rich)
                if tag.startswith("h"):
                    html_parts.append(f"<{tag}>{rich}</{tag}>")
                else:
                    html_parts.append(f"<p>{rich}</p>")
        else:
            txt_lines.append(" ".join(words))
            html_parts.append(f"<p>{' '.join(words)}</p>")

        txt_lines.append("")

    html_parts.append("</body></html>")

    working_dir.mkdir(parents=True, exist_ok=True)
    txt_path = working_dir / f"{book_name}_script.txt"
    html_path = working_dir / f"{book_name}_script.html"
    txt_path.write_text("\n".join(txt_lines) + "\n", encoding="utf-8")
    html_path.write_text("\n".join(html_parts) + "\n", encoding="utf-8")

    return page_num


def is_already_wrapped(xhtml_path: Path, level: str = "word") -> bool:
    """Check if content is already wrapped in span tags with IDs."""
    content = xhtml_path.read_text(encoding="utf-8")
    if level == "sentence":
        return bool(re.search(r'<span\s+id="S\d+">', content))
    return bool(re.search(r'<span\s+id="W\d+">', content))


# ---------------------------------------------------------------------------
# Step 1: Prepare (Unpack)
# ---------------------------------------------------------------------------

AUDIO_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}


def inject_audio_into_epub(audio_src: Path, oebps: Path, opf_path: Path,
                           item_id: str, role: str = "narration") -> str:
    """Copy an external audio file into OEBPS/audio/ and register it in the OPF manifest.

    Returns the href relative to OEBPS (e.g., 'audio/narration.mp3').
    """
    audio_dir = oebps / "audio"
    audio_dir.mkdir(exist_ok=True)

    dest = audio_dir / audio_src.name
    if not dest.exists():
        shutil.copy2(audio_src, dest)
        print(f"  Copied {audio_src.name} -> {dest.relative_to(oebps)}")
    else:
        print(f"  {dest.relative_to(oebps)} already exists, skipping copy")

    href = f"audio/{audio_src.name}"
    suffix = audio_src.suffix.lower()
    media_type = AUDIO_MEDIA_TYPES.get(suffix, "audio/mpeg")

    # Add to OPF manifest if not already present
    opf_content = opf_path.read_text(encoding="utf-8")
    if href not in opf_content:
        new_item = f'<item id="{item_id}" href="{href}" media-type="{media_type}"/>'
        manifest_match = re.search(r"(<manifest[^>]*>)", opf_content)
        if manifest_match:
            insert_pos = manifest_match.end()
            opf_content = (opf_content[:insert_pos]
                           + f"\n<!--{role}-->\n{new_item}"
                           + opf_content[insert_pos:])
            opf_path.write_text(opf_content, encoding="utf-8")
            print(f"  Registered {href} in manifest as '{item_id}' ({media_type})")
    else:
        print(f"  {href} already in manifest")

    return href


def inject_background_music_into_xhtml(oebps: Path, xhtml_files: list[str],
                                        music_href: str):
    """Add an <audio epub:type="ibooks:soundtrack"> element to each XHTML body.

    This enables background music playback in iBooks-compatible readers.
    """
    for xhtml_rel in xhtml_files:
        xhtml_path = oebps / xhtml_rel
        if not xhtml_path.exists():
            continue
        content = xhtml_path.read_text(encoding="utf-8")
        if "ibooks:soundtrack" in content:
            continue  # Already has background music

        # Insert after <body...>
        body_match = re.search(r"(<body[^>]*>)", content)
        if body_match:
            audio_tag = (f'\n<audio epub:type="ibooks:soundtrack" '
                         f'src="{music_href}"></audio>')
            insert_pos = body_match.end()
            content = content[:insert_pos] + audio_tag + content[insert_pos:]
            xhtml_path.write_text(content, encoding="utf-8")

    print(f"  Added background music ({music_href}) to {len(xhtml_files)} XHTML files")


def find_cover_xhtml(oebps: Path, xhtml_files: list[str]) -> Path | None:
    """Find the cover XHTML file. Tries common names, then the first XHTML in the spine."""
    for xhtml_rel in xhtml_files:
        if "cover" in Path(xhtml_rel).stem.lower():
            p = oebps / xhtml_rel
            if p.exists():
                return p
    # Fall back to the first XHTML file
    if xhtml_files:
        p = oebps / xhtml_files[0]
        if p.exists():
            return p
    return None


def find_cover_image(oebps: Path, opf_path: Path) -> Path | None:
    """Find the cover image referenced in the OPF or in cover.xhtml."""
    # Check OPF for <meta name="cover" content="..."> -> manifest item
    opf_content = opf_path.read_text(encoding="utf-8")
    cover_id_match = re.search(r'<meta\s+name="cover"\s+content="([^"]+)"', opf_content)
    if cover_id_match:
        cover_id = cover_id_match.group(1)
        # Find the manifest item with this id
        item_match = re.search(
            rf'<item\s[^>]*id="{re.escape(cover_id)}"[^>]*href="([^"]+)"', opf_content)
        if item_match:
            cover_path = oebps / item_match.group(1)
            if cover_path.exists():
                return cover_path

    # Fall back: parse cover.xhtml and find the first <img>
    for name in ["cover.xhtml", "cover.html", "titlepage.xhtml"]:
        for path in oebps.rglob(name):
            content = path.read_text(encoding="utf-8")
            img_match = re.search(r'<img\s[^>]*src="([^"]+)"', content)
            if img_match:
                src = img_match.group(1)
                # Resolve relative path
                cover_path = (path.parent / src).resolve()
                if cover_path.exists():
                    return cover_path
    return None


def replace_cover_image(oebps: Path, opf_path: Path, new_cover: Path) -> bool:
    """Replace the cover image with a new one. Preserves the original filename."""
    existing = find_cover_image(oebps, opf_path)
    if not existing:
        print(f"  Warning: Could not locate the cover image to replace")
        return False

    shutil.copy2(new_cover, existing)
    print(f"  Replaced cover: {existing.relative_to(oebps)} <- {new_cover.name}")
    return True


def add_readaloud_to_cover(oebps: Path, xhtml_files: list[str]) -> bool:
    """Add ibooks:readaloud="startstop" to the cover image so tapping it starts read-along.

    Modifies the first <img> tag inside <div id="cover"> or the first <img> in cover.xhtml.
    """
    cover_xhtml = find_cover_xhtml(oebps, xhtml_files)
    if not cover_xhtml:
        return False

    content = cover_xhtml.read_text(encoding="utf-8")

    if "ibooks:readaloud" in content:
        # Already has readaloud somewhere
        return False

    # Try to match the <img> inside <div id="cover">
    pattern = re.compile(
        r'(<div\s+id="cover">\s*<img\s[^>]*?)(/?>)',
        re.DOTALL,
    )
    match = pattern.search(content)
    if not match:
        # Fall back to the first <img> in the file
        pattern = re.compile(r'(<img\s[^>]*?)(/?>)', re.DOTALL)
        match = pattern.search(content)
        if not match:
            return False

    new_tag = (match.group(1)
               + ' ibooks:readaloud="startstop" ibooks:readaloud-turn-style="automatic"'
               + match.group(2))
    content = content[:match.start()] + new_tag + content[match.end():]

    # Make sure the ibooks namespace is declared
    if "xmlns:ibooks" not in content:
        content = re.sub(
            r'<html\b([^>]*)>',
            r'<html\1 xmlns:ibooks="http://apple.com/ibooks/html-extensions">',
            content, count=1)

    cover_xhtml.write_text(content, encoding="utf-8")
    print(f"  Added readaloud start/stop to {cover_xhtml.name}")
    return True


def cmd_prepare(args):
    """Unpack an EPUB file, inject audio assets, and analyze its structure."""
    epub_path = Path(args.epub_file)
    if not epub_path.exists():
        print(f"Error: {epub_path} not found")
        return 1

    # Determine output directory
    out_dir = epub_path.with_suffix("")
    if args.output:
        out_dir = Path(args.output)

    if out_dir.exists():
        print(f"Directory {out_dir} already exists. Use it as-is or remove it first.")
    else:
        print(f"Unpacking {epub_path} to {out_dir}...")
        with zipfile.ZipFile(epub_path, "r") as zf:
            zf.extractall(out_dir)

    # Analyze structure
    oebps = find_oebps_dir(out_dir)
    opf_path = find_content_opf(out_dir)

    print(f"\nContent directory: {oebps.relative_to(out_dir)}")
    print(f"OPF file: {opf_path.relative_to(out_dir)}")

    # --- Inject narration audio if provided ---
    narration_href = None
    narration_src = getattr(args, "narration", None)
    if narration_src:
        narration_path = Path(narration_src)
        if not narration_path.exists():
            print(f"Error: Narration file not found: {narration_path}")
            return 1
        print(f"\nInjecting narration audio...")
        narration_href = inject_audio_into_epub(
            narration_path, oebps, opf_path,
            item_id="narration", role="narration",
        )

    # --- Inject background music if provided ---
    bgm_href = None
    bgm_src = getattr(args, "backgroundmusic", None)
    if bgm_src:
        bgm_path = Path(bgm_src)
        if not bgm_path.exists():
            print(f"Error: Background music file not found: {bgm_path}")
            return 1
        print(f"\nInjecting background music...")
        bgm_href = inject_audio_into_epub(
            bgm_path, oebps, opf_path,
            item_id="soundtrack", role="background music",
        )

    # Find XHTML files from the manifest
    tree = ET.parse(opf_path)
    root = tree.getroot()
    ns = {"opf": "http://www.idpf.org/2007/opf"}
    manifest = root.find(".//opf:manifest", ns)
    if manifest is None:
        manifest = root.find(".//{http://www.idpf.org/2007/opf}manifest")

    xhtml_files = []
    audio_files = []
    if manifest is not None:
        for item in manifest:
            mt = item.get("media-type", "")
            href = item.get("href", "")
            if "xhtml" in mt or "html" in mt:
                xhtml_files.append(href)
            if "audio" in mt:
                audio_files.append(href)

    # Inject background music <audio> tags into XHTML files
    if bgm_href and xhtml_files:
        inject_background_music_into_xhtml(oebps, xhtml_files, bgm_href)

    print(f"\nXHTML files ({len(xhtml_files)}):")
    for f in xhtml_files:
        full_path = oebps / f
        words = extract_text_from_xhtml(full_path) if full_path.exists() else []
        wrapped = is_already_wrapped(full_path) if full_path.exists() else False
        status = " [already wrapped]" if wrapped else ""
        print(f"  {f} ({len(words)} words){status}")

    print(f"\nAudio files ({len(audio_files)}):")
    for f in audio_files:
        print(f"  {f}")

    # Create working directory
    work_dir = working_dir_for(out_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    book_name = out_dir.name

    # Determine exclude list from args
    exclude = set(args.exclude or [])

    # Generate narration script (HTML + TXT)
    page_count = generate_script(oebps, xhtml_files, book_name, work_dir, exclude)
    print(f"\nGenerated narration scripts in {work_dir.name}/:")
    print(f"  {book_name}_script.html  (formatted for dubbing talent)")
    print(f"  {book_name}_script.txt   (plain text for TTS)")
    print(f"  ({page_count} pages)")

    # Generate audio_map.json in working directory
    audio_map_path = work_dir / "audio_map.json"
    if not audio_map_path.exists():
        audio_map_template = {}
        for f in xhtml_files:
            xhtml_name = Path(f).name
            xhtml_stem = Path(f).stem
            matched = ""
            for audio_rel in audio_files:
                if Path(audio_rel).stem.lower() == xhtml_stem.lower():
                    matched = audio_rel
                    break
            if not matched and narration_href:
                matched = narration_href
            audio_map_template[xhtml_name] = matched
        audio_map_path.write_text(
            json.dumps(audio_map_template, indent=2) + "\n", encoding="utf-8"
        )
        print(f"\nGenerated audio_map.json")

    # Save state in working directory
    state = load_state(out_dir)
    state["oebps_rel"] = str(oebps.relative_to(out_dir))
    state["opf_rel"] = str(opf_path.relative_to(out_dir))
    state["xhtml_files"] = xhtml_files
    state["audio_files"] = audio_files
    if narration_href:
        state["narration_href"] = narration_href
    if bgm_href:
        state["bgm_href"] = bgm_href
    save_state(out_dir, state)

    print(f"\nNext steps:")
    print(f"  1. python readalong.py wrap {out_dir} --exclude copyright.xhtml")
    print(f"  2. python readalong.py align {out_dir}")
    print(f"  3. python readalong.py smil {out_dir}")
    print(f"  4. python readalong.py finalize {out_dir}")
    print(f"  5. python readalong.py pack {out_dir}")
    return 0


# ---------------------------------------------------------------------------
# Step 2: Wrap words in <span> tags
# ---------------------------------------------------------------------------

def wrap_words_in_xhtml(xhtml_path: Path) -> int:
    """Wrap each visible word in the body with <span id="WN">word</span>.

    Returns the number of words wrapped.

    This works by regex on the raw XHTML text, carefully avoiding HTML tags,
    attributes, scripts, and style content. Words already inside span tags
    with IDs are left as-is.
    """
    content = xhtml_path.read_text(encoding="utf-8")

    if is_already_wrapped(xhtml_path):
        # Count existing spans
        count = len(re.findall(r'<span\s+id="W\d+">', content))
        print(f"  {xhtml_path.name}: already wrapped ({count} words)")
        return count

    # Strategy: parse the body, find text nodes, wrap words
    body_match = re.search(r"(<body[^>]*>)(.*?)(</body>)", content, re.DOTALL)
    if not body_match:
        print(f"  {xhtml_path.name}: no <body> found, skipping")
        return 0

    before_body = content[:body_match.start()] + body_match.group(1)
    body_content = body_match.group(2)
    after_body = body_match.group(3) + content[body_match.end():]

    word_counter = [0]

    def wrap_text_node(text: str) -> str:
        """Wrap individual words in a text segment."""
        if not text.strip():
            return text

        def replace_word(m):
            word = m.group(0)
            word_counter[0] += 1
            return f'<span id="W{word_counter[0]}">{word}</span>'

        # Match words (sequences of non-whitespace)
        result = re.sub(r"\S+", replace_word, text)
        return result

    # Split body into tags and text segments
    # This regex splits on HTML tags, keeping them
    parts = re.split(r"(<[^>]+>)", body_content)

    new_parts = []
    in_skip_element = 0  # nesting depth of elements to skip (script, style, audio)
    skip_tags = {"script", "style", "audio"}

    for part in parts:
        if re.match(r"<(script|style|audio)\b", part, re.IGNORECASE):
            in_skip_element += 1
            new_parts.append(part)
        elif re.match(r"</(script|style|audio)>", part, re.IGNORECASE):
            in_skip_element = max(0, in_skip_element - 1)
            new_parts.append(part)
        elif part.startswith("<"):
            # It's an HTML tag — preserve it
            new_parts.append(part)
        elif in_skip_element > 0:
            # Inside script/style/audio — don't touch
            new_parts.append(part)
        else:
            # It's a text node — wrap words
            new_parts.append(wrap_text_node(part))

    new_body = "".join(new_parts)
    new_content = before_body + new_body + after_body

    xhtml_path.write_text(new_content, encoding="utf-8")
    print(f"  {xhtml_path.name}: wrapped {word_counter[0]} words")
    return word_counter[0]


def wrap_sentences_in_xhtml(xhtml_path: Path) -> int:
    """Wrap each sentence (text within a <p> tag) with <span id="SN">...</span>.

    Returns the number of sentences wrapped.

    A "sentence" is the text content of each <p> element. This is ideal for
    books where each paragraph is a single sentence (common in children's books).
    """
    content = xhtml_path.read_text(encoding="utf-8")

    if is_already_wrapped(xhtml_path, level="sentence"):
        count = len(re.findall(r'<span\s+id="S\d+">', content))
        print(f"  {xhtml_path.name}: already wrapped ({count} sentences)")
        return count

    sentence_counter = [0]

    def wrap_p_content(m):
        """Wrap the text content inside a <p> tag with a sentence span."""
        p_open = m.group(1)
        inner = m.group(2)
        p_close = m.group(3)

        # Skip if the paragraph has no visible text
        text_only = re.sub(r"<[^>]+>", "", inner).strip()
        # Remove entities that are UI controls (play/stop buttons)
        text_only = re.sub(r"&#x[0-9a-fA-F]+;", "", text_only).strip()
        if not text_only:
            return m.group(0)

        sentence_counter[0] += 1
        return f'{p_open}<span id="S{sentence_counter[0]}">{inner}</span>{p_close}'

    # Match <p ...>content</p>, capturing the opening tag, inner content, and closing tag
    new_content = re.sub(
        r"(<p\b[^>]*>)(.*?)(</p>)",
        wrap_p_content,
        content,
        flags=re.DOTALL,
    )

    if sentence_counter[0] == 0:
        print(f"  {xhtml_path.name}: no paragraphs found, skipping")
        return 0

    xhtml_path.write_text(new_content, encoding="utf-8")
    print(f"  {xhtml_path.name}: wrapped {sentence_counter[0]} sentences")
    return sentence_counter[0]


def cmd_wrap(args):
    """Wrap words or sentences in span tags across XHTML files."""
    epub_dir = Path(args.epub_dir)
    state = load_state(epub_dir)
    oebps = epub_dir / state.get("oebps_rel", "OEBPS")
    exclude = set(args.exclude or [])
    level = getattr(args, "level", "word")

    xhtml_files = state.get("xhtml_files", [])
    if not xhtml_files:
        # Discover from filesystem
        xhtml_files = [f.name for f in oebps.glob("*.xhtml")]

    unit = "sentences" if level == "sentence" else "words"
    print(f"Wrapping {unit} in XHTML files...")
    word_map = {}  # filename -> count (words or sentences)

    for xhtml_rel in xhtml_files:
        xhtml_name = Path(xhtml_rel).name
        if xhtml_name in exclude:
            print(f"  {xhtml_name}: excluded")
            continue

        xhtml_path = oebps / xhtml_rel
        if not xhtml_path.exists():
            print(f"  {xhtml_name}: not found, skipping")
            continue

        if level == "sentence":
            count = wrap_sentences_in_xhtml(xhtml_path)
        else:
            count = wrap_words_in_xhtml(xhtml_path)
        word_map[xhtml_rel] = count

    state["word_map"] = word_map
    state["exclude"] = list(exclude)
    state["level"] = level
    save_state(epub_dir, state)

    total = sum(word_map.values())
    print(f"\nTotal: {total} {unit} across {len(word_map)} files")
    return 0


# ---------------------------------------------------------------------------
# Step 2.5: Narrate — generate narration audio from text
# ---------------------------------------------------------------------------

TTS_ENGINES = ["edge", "elevenlabs", "openai"]


def narrate_with_edge(text: str, output_path: Path, voice: str = "en-US-AndrewMultilingualNeural",
                      rate: str = "-10%") -> bool:
    """Generate narration using Microsoft Edge TTS (free, no API key).

    Requires: pip install edge-tts
    """
    try:
        import edge_tts
        import asyncio
    except ImportError:
        print("Error: edge-tts is not installed.")
        print("Install with: pip install edge-tts")
        print("List voices with: edge-tts --list-voices")
        return False

    async def _generate():
        communicate = edge_tts.Communicate(text, voice, rate=rate)
        await communicate.save(str(output_path))

    try:
        # If there's already a running event loop (e.g., inside a GUI),
        # we need a new loop in a separate thread
        asyncio.get_running_loop()
        # We're inside an existing loop — run in a new thread
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            pool.submit(asyncio.run, _generate()).result()
    except RuntimeError:
        # No running loop — safe to use asyncio.run directly
        asyncio.run(_generate())

    return output_path.exists() and output_path.stat().st_size > 0


def narrate_with_elevenlabs(text: str, output_path: Path, voice: str = "Rachel",
                             model: str = "eleven_multilingual_v2") -> bool:
    """Generate narration using ElevenLabs API (high quality).

    Requires: pip install elevenlabs
    Set ELEVENLABS_API_KEY environment variable.
    """
    try:
        from elevenlabs import ElevenLabs
    except ImportError:
        print("Error: elevenlabs is not installed.")
        print("Install with: pip install elevenlabs")
        return False

    api_key = os.environ.get("ELEVENLABS_API_KEY")
    if not api_key:
        print("Error: ELEVENLABS_API_KEY environment variable not set.")
        print("Get your API key at https://elevenlabs.io")
        return False

    client = ElevenLabs(api_key=api_key)
    audio_generator = client.text_to_speech.convert(
        text=text,
        voice_id=voice,
        model_id=model,
        output_format="mp3_44100_128",
    )

    with open(output_path, "wb") as f:
        for chunk in audio_generator:
            f.write(chunk)

    return output_path.exists() and output_path.stat().st_size > 0


def narrate_with_openai(text: str, output_path: Path, voice: str = "alloy",
                         model: str = "tts-1-hd") -> bool:
    """Generate narration using OpenAI TTS API.

    Requires: pip install openai
    Set OPENAI_API_KEY environment variable.
    """
    try:
        from openai import OpenAI
    except ImportError:
        print("Error: openai is not installed.")
        print("Install with: pip install openai")
        return False

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("Error: OPENAI_API_KEY environment variable not set.")
        return False

    client = OpenAI(api_key=api_key)

    # OpenAI TTS has a 4096 character limit per request — split if needed
    max_chars = 4096
    chunks = []
    if len(text) <= max_chars:
        chunks = [text]
    else:
        # Split on sentence boundaries
        sentences = re.split(r'(?<=[.!?])\s+', text)
        current_chunk = ""
        for sentence in sentences:
            if len(current_chunk) + len(sentence) + 1 > max_chars:
                if current_chunk:
                    chunks.append(current_chunk)
                current_chunk = sentence
            else:
                current_chunk = (current_chunk + " " + sentence).strip()
        if current_chunk:
            chunks.append(current_chunk)

    if len(chunks) == 1:
        response = client.audio.speech.create(model=model, voice=voice, input=chunks[0])
        response.stream_to_file(str(output_path))
    else:
        # Generate chunks and concatenate
        import tempfile
        chunk_files = []
        for i, chunk in enumerate(chunks):
            chunk_path = output_path.parent / f".tts_chunk_{i}.mp3"
            response = client.audio.speech.create(model=model, voice=voice, input=chunk)
            response.stream_to_file(str(chunk_path))
            chunk_files.append(chunk_path)
            print(f"    Chunk {i + 1}/{len(chunks)} generated")

        # Concatenate with ffmpeg if available, otherwise just use the first chunk
        try:
            list_file = output_path.parent / ".tts_concat_list.txt"
            list_file.write_text(
                "\n".join(f"file '{f.name}'" for f in chunk_files),
                encoding="utf-8",
            )
            subprocess.run(
                ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                 "-i", str(list_file), "-c", "copy", str(output_path)],
                capture_output=True, check=True,
            )
            list_file.unlink(missing_ok=True)
        except (subprocess.CalledProcessError, FileNotFoundError):
            # Fallback: concatenate raw bytes (works for mp3)
            with open(output_path, "wb") as out_f:
                for cf in chunk_files:
                    out_f.write(cf.read_bytes())

        for cf in chunk_files:
            cf.unlink(missing_ok=True)

    return output_path.exists() and output_path.stat().st_size > 0


NARRATE_ENGINES = {
    "edge": narrate_with_edge,
    "elevenlabs": narrate_with_elevenlabs,
    "openai": narrate_with_openai,
}


def cmd_narrate(args):
    """Generate narration audio from XHTML text using a TTS engine."""
    epub_dir = Path(args.epub_dir)
    state = load_state(epub_dir)
    oebps = epub_dir / state.get("oebps_rel", "OEBPS")
    opf_path = epub_dir / state.get("opf_rel", "OEBPS/content.opf")
    word_map = state.get("word_map", {})
    exclude = set(state.get("exclude", []))
    engine_name = args.engine
    voice = args.voice
    per_page = args.per_page

    engine_fn = NARRATE_ENGINES.get(engine_name)
    if not engine_fn:
        print(f"Error: Unknown TTS engine '{engine_name}'")
        print(f"Available engines: {', '.join(TTS_ENGINES)}")
        return 1

    # Collect text from XHTML files
    page_texts = {}  # xhtml_rel -> text
    for xhtml_rel in word_map:
        if word_map[xhtml_rel] == 0:
            continue
        xhtml_name = Path(xhtml_rel).name
        if xhtml_name in exclude:
            continue
        xhtml_path = oebps / xhtml_rel
        words = get_words_for_xhtml(xhtml_path)
        page_texts[xhtml_rel] = " ".join(words)

    if not page_texts:
        print("Error: No text found. Run 'wrap' first.")
        return 1

    total_chars = sum(len(t) for t in page_texts.values())
    print(f"Generating narration with {engine_name} engine...")
    print(f"  Total text: {total_chars} characters across {len(page_texts)} pages")
    if voice:
        print(f"  Voice: {voice}")

    # Ensure audio directory exists
    audio_dir = oebps / "audio"
    audio_dir.mkdir(exist_ok=True)

    # Determine output format based on engine
    ext = ".mp3"

    narrate_kwargs = {}
    if voice:
        narrate_kwargs["voice"] = voice

    if per_page:
        # Generate one audio file per page
        print(f"  Mode: per-page audio")
        generated_files = []
        for xhtml_rel, text in page_texts.items():
            xhtml_stem = Path(xhtml_rel).stem
            audio_filename = f"{xhtml_stem}{ext}"
            audio_path = audio_dir / audio_filename
            audio_href = f"audio/{audio_filename}"

            if audio_path.exists():
                print(f"  {audio_filename}: already exists, skipping")
                generated_files.append((xhtml_rel, audio_href))
                continue

            print(f"  {Path(xhtml_rel).name} -> {audio_filename} ({len(text)} chars)...")
            success = engine_fn(text, audio_path, **narrate_kwargs)
            if success:
                generated_files.append((xhtml_rel, audio_href))
                print(f"    Generated ({audio_path.stat().st_size:,} bytes)")
            else:
                print(f"    FAILED")
                return 1

        # Register audio files in OPF and update audio_map
        audio_map = {}
        for xhtml_rel, audio_href in generated_files:
            xhtml_name = Path(xhtml_rel).name
            audio_name = Path(audio_href).stem
            inject_audio_into_epub(
                audio_dir / Path(audio_href).name, oebps, epub_dir / opf_path,
                item_id=f"{audio_name}_narration", role="narration",
            )
            audio_map[xhtml_name] = audio_href

        # Update audio_map.json
        audio_map_path = working_dir_for(epub_dir) / "audio_map.json"
        if audio_map_path.exists():
            existing = json.loads(audio_map_path.read_text(encoding="utf-8"))
            existing.update(audio_map)
            audio_map_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        else:
            audio_map_path.write_text(json.dumps(audio_map, indent=2) + "\n", encoding="utf-8")

    else:
        # Generate a single narration file for the whole book
        print(f"  Mode: single audio file for entire book")
        full_text = "\n\n".join(page_texts.values())
        audio_filename = f"narration{ext}"
        audio_path = audio_dir / audio_filename
        audio_href = f"audio/{audio_filename}"

        if audio_path.exists():
            print(f"  {audio_filename} already exists, skipping generation")
        else:
            print(f"  Generating {audio_filename} ({len(full_text)} chars)...")
            success = engine_fn(full_text, audio_path, **narrate_kwargs)
            if not success:
                print(f"  FAILED to generate narration")
                return 1
            print(f"  Generated ({audio_path.stat().st_size:,} bytes)")

        # Register in OPF
        inject_audio_into_epub(
            audio_path, oebps, epub_dir / opf_path,
            item_id="narration", role="narration",
        )

        # Update state so align knows about the narration file
        state["narration_href"] = audio_href

        # Re-read audio files from manifest
        tree = ET.parse(epub_dir / opf_path)
        root = tree.getroot()
        ns = {"opf": "http://www.idpf.org/2007/opf"}
        manifest = root.find(".//opf:manifest", ns)
        if manifest is None:
            manifest = root.find(".//{http://www.idpf.org/2007/opf}manifest")
        audio_files = []
        if manifest is not None:
            for item in manifest:
                if "audio" in item.get("media-type", ""):
                    audio_files.append(item.get("href", ""))
        state["audio_files"] = audio_files

        # Update audio_map.json
        audio_map = {Path(xr).name: audio_href for xr in page_texts}
        audio_map_path = working_dir_for(epub_dir) / "audio_map.json"
        if audio_map_path.exists():
            existing = json.loads(audio_map_path.read_text(encoding="utf-8"))
            existing.update(audio_map)
            audio_map_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        else:
            audio_map_path.write_text(json.dumps(audio_map, indent=2) + "\n", encoding="utf-8")

    save_state(epub_dir, state)

    print(f"\nNarration complete!")
    print(f"Next: python readalong.py align {epub_dir}")
    return 0


# ---------------------------------------------------------------------------
# Step 3: Align — generate word-level timestamps
# ---------------------------------------------------------------------------

def align_with_whisperx(audio_path: Path, words: list[str]) -> list[dict]:
    """Use WhisperX to generate word-level timestamps.

    Returns list of {word, start, end} dicts.
    """
    _ensure_portable_ffmpeg()

    import warnings
    warnings.filterwarnings("ignore", message=".*torchcodec.*")

    try:
        import whisperx
        import torch
    except ImportError:
        raise RuntimeError(
            "WhisperX is not installed.\n"
            "Install with: pip install whisperx torch torchaudio\n"
            "Or use Audacity labels for manual alignment instead."
        )

    device = "cuda" if torch.cuda.is_available() else "cpu"
    compute_type = "float16" if device == "cuda" else "int8"

    print(f"  Loading WhisperX model (device={device})...")
    model = whisperx.load_model("large-v2", device, compute_type=compute_type)

    print(f"  Transcribing {audio_path.name}...")
    audio = whisperx.load_audio(str(audio_path))
    result = model.transcribe(audio, batch_size=16)

    print(f"  Aligning words...")
    model_a, metadata = whisperx.load_align_model(
        language_code=result["language"], device=device
    )
    result = whisperx.align(
        result["segments"], model_a, metadata, audio, device,
        return_char_alignments=False,
    )

    # Extract word-level timestamps
    aligned_words = []
    for segment in result["segments"]:
        for w in segment.get("words", []):
            aligned_words.append({
                "word": w["word"],
                "start": round(w["start"], 6),
                "end": round(w["end"], 6),
            })

    return aligned_words


def parse_audacity_labels(label_path: Path) -> list[dict]:
    """Parse an Audacity label export file.

    Format: start_time\\tend_time\\tlabel (one per line)
    Labels may be empty.
    """
    labels = []
    for line in label_path.read_text().strip().splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            start = float(parts[0])
            end = float(parts[1])
            label = parts[2].strip() if len(parts) > 2 else ""
            labels.append({"start": round(start, 6), "end": round(end, 6), "label": label})
    return labels


def find_audio_for_xhtml(xhtml_rel: str, oebps: Path, audio_files: list[str],
                         narration_href: str | None = None) -> Path | None:
    """Try to find the matching audio file for an XHTML file.

    Matching rules:
      1. Same basename (e.g., foxandgrapes.xhtml -> foxandgrapes.m4a)
      2. If a single narration file was specified via --narration, use that
      3. If only one non-soundtrack audio file exists, use that
    """
    xhtml_stem = Path(xhtml_rel).stem

    for audio_rel in audio_files:
        audio_stem = Path(audio_rel).stem
        if audio_stem.lower() == xhtml_stem.lower():
            audio_path = oebps / audio_rel
            if audio_path.exists():
                return audio_path

    # Use the designated narration file if one was provided
    if narration_href:
        narration_path = oebps / narration_href
        if narration_path.exists():
            return narration_path

    # Check for audio files that aren't soundtracks
    narration_audios = [
        a for a in audio_files
        if not any(kw in a.lower() for kw in ["haydn", "soundtrack", "music", "bgm"])
    ]
    if len(narration_audios) == 1:
        return oebps / narration_audios[0]

    return None


def load_audio_map(args) -> dict[str, str]:
    """Build a unified audio map from --audio-map pairs and --file-audio-map JSON.

    Returns {xhtml_filename: audio_href_relative_to_oebps}.
    """
    mapping = {}

    # Load from JSON file first (lower priority)
    file_audio_map = getattr(args, "file_audio_map", None)
    if file_audio_map:
        fpath = Path(file_audio_map)
        if fpath.exists():
            data = json.loads(fpath.read_text(encoding="utf-8"))
            for k, v in data.items():
                if v:  # skip empty values (template placeholders)
                    mapping[k] = v
        else:
            print(f"Warning: --file-audio-map file not found: {fpath}")

    # CLI --audio-map pairs override JSON values
    audio_map = getattr(args, "audio_map", None)
    if audio_map:
        for pair in audio_map:
            if "=" in pair:
                k, v = pair.split("=", 1)
                mapping[k] = v

    return mapping


def get_words_for_xhtml(xhtml_path: Path) -> list[str]:
    """Extract words from an XHTML file, preferring wrapped spans."""
    if is_already_wrapped(xhtml_path, level="word"):
        content = xhtml_path.read_text(encoding="utf-8")
        span_words = re.findall(r'<span id="W\d+">([^<]+)</span>', content)
        if span_words:
            return span_words
    return extract_text_from_xhtml(xhtml_path)


def get_sentences_for_xhtml(xhtml_path: Path) -> list[str]:
    """Extract sentence texts from an XHTML file with sentence-level wrapping."""
    content = xhtml_path.read_text(encoding="utf-8")
    # Match sentence spans and extract their text content (strip inner HTML)
    raw_sentences = re.findall(r'<span id="S\d+">(.*?)</span>', content, re.DOTALL)
    sentences = []
    for raw in raw_sentences:
        text = re.sub(r"<[^>]+>", " ", raw).strip()
        text = re.sub(r"\s+", " ", text)
        if text:
            sentences.append(text)
    return sentences


def group_words_into_sentences(aligned_words: list[dict], sentences: list[str]) -> list[dict]:
    """Group word-level timestamps into sentence-level timestamps.

    Each sentence's start time is the first word's start, and its end time
    is the last word's end. Words are assigned to sentences by matching
    word counts from the sentence text.
    """
    result = []
    word_idx = 0
    for i, sentence in enumerate(sentences):
        # Count words in this sentence
        sent_words = sentence.split()
        n_words = len(sent_words)

        if word_idx >= len(aligned_words):
            break

        # Grab the slice of aligned words for this sentence
        end_idx = min(word_idx + n_words, len(aligned_words))
        chunk = aligned_words[word_idx:end_idx]

        if chunk:
            result.append({
                "word_id": f"S{i + 1}",
                "start": chunk[0]["start"],
                "end": chunk[-1]["end"],
            })
        word_idx = end_idx

    return close_timestamp_gaps(result)


def cmd_align(args):
    """Generate word-level or sentence-level timestamps."""
    epub_dir = Path(args.epub_dir)
    state = load_state(epub_dir)
    oebps = epub_dir / state.get("oebps_rel", "OEBPS")
    word_map = state.get("word_map", {})
    audio_files = state.get("audio_files", [])
    narration_href = state.get("narration_href")
    level = state.get("level", "word")
    method = args.method
    manual_map = load_audio_map(args)

    if method == "audacity":
        return cmd_align_audacity(args, epub_dir, state, oebps, word_map)

    # Determine if we have a single narration file covering the whole book
    # vs. per-page audio files
    narration_path = None
    if narration_href:
        narration_path = oebps / narration_href
        if not narration_path.exists():
            narration_path = None

    # Check if all pages would map to the same audio file (single-narration mode)
    per_page_audios = {}
    for xhtml_rel in word_map:
        if word_map[xhtml_rel] == 0:
            continue
        xhtml_name = Path(xhtml_rel).name
        if xhtml_name in manual_map:
            audio_path = oebps / manual_map[xhtml_name]
            if audio_path.exists():
                per_page_audios[xhtml_rel] = audio_path
                continue
        audio = find_audio_for_xhtml(xhtml_rel, oebps, audio_files, narration_href)
        if audio:
            per_page_audios[xhtml_rel] = audio

    unique_audios = set(str(a) for a in per_page_audios.values())
    single_audio_mode = len(unique_audios) == 1 and len(per_page_audios) > 1

    if single_audio_mode:
        return cmd_align_single_audio(args, epub_dir, state, oebps, word_map,
                                       per_page_audios)

    # Per-page alignment (each page has its own audio file)
    unit = "sentences" if level == "sentence" else "words"
    print(f"Aligning audio with WhisperX (per-page mode, {level} level)...")
    timestamps = {}

    for xhtml_rel, item_count in word_map.items():
        if item_count == 0:
            continue

        xhtml_path = oebps / xhtml_rel
        xhtml_name = Path(xhtml_rel).name

        # For sentence mode, we need the sentence texts and all words for WhisperX
        if level == "sentence":
            sentences = get_sentences_for_xhtml(xhtml_path)
            words = []
            for s in sentences:
                words.extend(s.split())
        else:
            words = get_words_for_xhtml(xhtml_path)

        # Try manual map first, then auto-detection
        audio_path = None
        if xhtml_name in manual_map:
            audio_path = oebps / manual_map[xhtml_name]
        if not audio_path or not audio_path.exists():
            audio_path = find_audio_for_xhtml(xhtml_rel, oebps, audio_files, narration_href)

        if not audio_path or not audio_path.exists():
            print(f"  {xhtml_name}: no matching audio found, skipping")
            print(f"    (Use --audio-map or --file-audio-map to specify)")
            continue

        print(f"  {xhtml_name} ({item_count} {unit}, {len(words)} words) <- {audio_path.name}")
        aligned = align_with_whisperx(audio_path, words)

        if len(aligned) != len(words):
            print(f"    WARNING: WhisperX found {len(aligned)} words, expected {len(words)}")
            print(f"    Will use best-effort alignment")

        if level == "sentence":
            matched = group_words_into_sentences(aligned, sentences)
        else:
            matched = match_aligned_to_spans(words, aligned, item_count)
        timestamps[xhtml_rel] = matched

    state["timestamps"] = timestamps
    save_state(epub_dir, state)

    total_aligned = sum(len(v) for v in timestamps.values())
    print(f"\nAligned {total_aligned} {unit} across {len(timestamps)} files")
    print(f"\nTimestamps saved. Next: python readalong.py smil {epub_dir}")
    return 0


def cmd_align_single_audio(args, epub_dir, state, oebps, word_map, per_page_audios):
    """Align a single narration audio file against all pages in sequence.

    WhisperX processes the entire audio once, then timestamps are split
    across pages based on word counts (or grouped into sentences).
    """
    level = state.get("level", "word")
    unit = "sentences" if level == "sentence" else "words"
    audio_path = list(per_page_audios.values())[0]
    print(f"Aligning audio with WhisperX (single-audio mode, {level} level)...")
    print(f"  Narration file: {audio_path.name}")

    # Collect all words across all pages in spine order
    # For sentence mode, we also track per-page sentence lists
    all_words = []
    page_boundaries = []  # (xhtml_rel, start_idx, end_idx)
    page_sentences = {}  # xhtml_rel -> [sentence_text, ...]
    for xhtml_rel, item_count in word_map.items():
        if item_count == 0:
            continue
        xhtml_path = oebps / xhtml_rel
        if level == "sentence":
            sentences = get_sentences_for_xhtml(xhtml_path)
            page_sentences[xhtml_rel] = sentences
            words = []
            for s in sentences:
                words.extend(s.split())
        else:
            words = get_words_for_xhtml(xhtml_path)
        start_idx = len(all_words)
        all_words.extend(words)
        page_boundaries.append((xhtml_rel, start_idx, len(all_words)))

    total_words = len(all_words)
    print(f"  Total words across {len(page_boundaries)} pages: {total_words}")

    # Run WhisperX once on the entire audio
    aligned = align_with_whisperx(audio_path, all_words)

    if len(aligned) != total_words:
        print(f"  WARNING: WhisperX found {len(aligned)} words, expected {total_words}")
        print(f"  Will use best-effort alignment")

    # Split aligned words back into per-page timestamps
    timestamps = {}
    for xhtml_rel, start_idx, end_idx in page_boundaries:
        page_word_count = end_idx - start_idx
        page_aligned = aligned[start_idx:end_idx] if end_idx <= len(aligned) else aligned[start_idx:]

        if level == "sentence":
            matched = group_words_into_sentences(page_aligned, page_sentences[xhtml_rel])
        else:
            matched = match_aligned_to_spans(
                all_words[start_idx:end_idx], page_aligned, page_word_count
            )
        timestamps[xhtml_rel] = matched
        if matched:
            print(f"  {Path(xhtml_rel).name}: {len(matched)} {unit} "
                  f"({matched[0]['start']:.1f}s - {matched[-1]['end']:.1f}s)")

    state["timestamps"] = timestamps
    save_state(epub_dir, state)

    total_aligned = sum(len(v) for v in timestamps.values())
    print(f"\nAligned {total_aligned} {unit} across {len(timestamps)} files")
    print(f"\nTimestamps saved. Next: python readalong.py smil {epub_dir}")
    return 0


def cmd_align_audacity(args, epub_dir, state, oebps, word_map):
    """Import Audacity label files for alignment."""
    labels_dir = Path(args.labels_dir) if args.labels_dir else None

    if not labels_dir:
        print("Error: --labels-dir required for Audacity method")
        print("  Provide a directory containing .txt label files named like the XHTML files")
        print("  (e.g., foxandgrapes.txt for foxandgrapes.xhtml)")
        return 1

    print("Importing Audacity labels...")
    timestamps = {}

    for xhtml_rel, word_count in word_map.items():
        if word_count == 0:
            continue

        xhtml_stem = Path(xhtml_rel).stem
        label_file = labels_dir / f"{xhtml_stem}.txt"

        if not label_file.exists():
            print(f"  {Path(xhtml_rel).name}: no label file found ({label_file.name})")
            continue

        labels = parse_audacity_labels(label_file)
        if len(labels) != word_count:
            print(f"  WARNING: {label_file.name} has {len(labels)} labels, expected {word_count}")

        # Convert labels to timestamp format
        ts = []
        for i, lbl in enumerate(labels[:word_count]):
            ts.append({
                "word_id": f"W{i + 1}",
                "start": lbl["start"],
                "end": lbl["end"],
            })

        timestamps[xhtml_rel] = ts
        print(f"  {Path(xhtml_rel).name}: imported {len(ts)} timestamps")

    state["timestamps"] = timestamps
    save_state(epub_dir, state)
    print(f"\nNext: python readalong.py smil {epub_dir}")
    return 0


def close_timestamp_gaps(timestamps: list[dict]) -> list[dict]:
    """Close gaps between consecutive timestamps for seamless read-along.

    Sets each entry's 'end' to the next entry's 'start' so highlighting
    is continuous with no silent gaps. The last entry keeps its original end.
    """
    if len(timestamps) <= 1:
        return timestamps
    for i in range(len(timestamps) - 1):
        timestamps[i]["end"] = timestamps[i + 1]["start"]
    return timestamps


def _normalize_word(w: str) -> str:
    """Normalize a word for comparison: lowercase, strip punctuation."""
    return re.sub(r"[^\w]", "", w.lower())


def match_aligned_to_spans(expected_words: list[str], aligned: list[dict], word_count: int) -> list[dict]:
    """Match WhisperX words to HTML span words using fuzzy alignment.

    Handles cases where WhisperX splits compound words (e.g., "hook-and-ladder"
    becomes ["hook", "and", "ladder"]) or merges words differently than the HTML.
    Multiple WhisperX words that correspond to a single HTML word are merged
    (start of first, end of last).
    """
    if not aligned:
        # No alignment data — generate placeholders
        return close_timestamp_gaps([
            {"word_id": f"W{i + 1}", "start": i * 0.5, "end": (i + 1) * 0.5}
            for i in range(word_count)
        ])

    result = []
    ai = 0  # index into aligned words

    for wi in range(word_count):
        expected = expected_words[wi] if wi < len(expected_words) else ""
        expected_norm = _normalize_word(expected)

        if ai >= len(aligned):
            # Ran out of aligned words — extend from last timestamp
            last_end = result[-1]["end"] if result else 0
            result.append({
                "word_id": f"W{wi + 1}",
                "start": last_end,
                "end": last_end + 0.5,
            })
            continue

        # Start with the current aligned word
        start = aligned[ai]["start"]
        end = aligned[ai]["end"]
        consumed = _normalize_word(aligned[ai].get("word", ""))
        ai += 1

        # If the expected word contains the consumed text but has more
        # (e.g., expected="hook-and-ladder", consumed="hook"),
        # keep consuming aligned words until we've covered the expected word
        if expected_norm and consumed and expected_norm != consumed:
            # Check if expected word contains hyphens, slashes, or is compound
            while ai < len(aligned) and len(consumed) < len(expected_norm):
                next_norm = _normalize_word(aligned[ai].get("word", ""))
                # Check if adding the next word gets us closer to the expected
                if next_norm and next_norm in expected_norm[len(consumed):]:
                    consumed += next_norm
                    end = aligned[ai]["end"]
                    ai += 1
                else:
                    break

        result.append({
            "word_id": f"W{wi + 1}",
            "start": start,
            "end": end,
        })

    return close_timestamp_gaps(result)


# ---------------------------------------------------------------------------
# Step 4: Generate SMIL files
# ---------------------------------------------------------------------------

def cmd_smil(args):
    """Generate SMIL files from timestamps."""
    epub_dir = Path(args.epub_dir)
    state = load_state(epub_dir)
    oebps = epub_dir / state.get("oebps_rel", "OEBPS")
    timestamps = state.get("timestamps", {})
    audio_files = state.get("audio_files", [])
    narration_href = state.get("narration_href")

    if not timestamps:
        print("Error: No timestamps found. Run 'align' first.")
        return 1

    print("Generating SMIL files...")
    smil_map = {}  # xhtml_rel -> smil_rel (relative to OEBPS)

    for xhtml_rel, word_timestamps in timestamps.items():
        if not word_timestamps:
            continue

        xhtml_stem = Path(xhtml_rel).stem
        xhtml_name = Path(xhtml_rel).name
        xhtml_dir = str(Path(xhtml_rel).parent)  # e.g., "text" or "."

        # Find the audio file for this XHTML
        audio_path = find_audio_for_xhtml(xhtml_rel, oebps, audio_files, narration_href)
        if not audio_path:
            print(f"  {xhtml_name}: no audio found, skipping SMIL generation")
            continue

        # Place the SMIL file next to its XHTML file
        smil_filename = f"{xhtml_stem}.smil"
        smil_rel = str(Path(xhtml_dir) / smil_filename) if xhtml_dir != "." else smil_filename
        smil_path = oebps / smil_rel

        # Compute audio reference relative to the SMIL file location
        audio_abs = audio_path.resolve()
        smil_dir_abs = smil_path.parent.resolve()
        audio_ref = str(os.path.relpath(audio_abs, smil_dir_abs))

        # Generate par elements
        pars = []
        for i, ts in enumerate(word_timestamps, 1):
            par = PAR_TEMPLATE.format(
                par_id=i,
                xhtml_ref=xhtml_name,
                word_id=ts["word_id"],
                audio_ref=audio_ref,
                begin=f"{ts['start']:.6f}",
                end=f"{ts['end']:.6f}",
            )
            pars.append(par)

        smil_content = SMIL_TEMPLATE.format(pars="\n".join(pars))

        smil_path.parent.mkdir(parents=True, exist_ok=True)
        smil_path.write_text(smil_content.strip() + "\n", encoding="utf-8")

        smil_map[xhtml_rel] = smil_rel
        print(f"  {smil_rel}: {len(word_timestamps)} entries")

    state["smil_map"] = smil_map
    save_state(epub_dir, state)

    print(f"\nGenerated {len(smil_map)} SMIL files")
    print(f"Next: python readalong.py finalize {epub_dir}")
    return 0


# ---------------------------------------------------------------------------
# Step 5: Finalize — update OPF, HTML namespaces, CSS
# ---------------------------------------------------------------------------

def update_content_opf(opf_path: Path, oebps: Path, smil_map: dict, audio_files: list[str]):
    """Update content.opf with media overlay declarations."""
    content = opf_path.read_text(encoding="utf-8")

    # We'll work with regex on the raw XML to preserve formatting
    # This is more reliable than ET for OPF files that may have quirky formatting

    # --- 1. Add media overlay metadata ---
    # Calculate total duration from all audio files
    total_duration = "0:00:00.000"
    for audio_rel in audio_files:
        audio_path = oebps / audio_rel
        if audio_path.exists():
            dur = get_audio_duration(audio_path)
            if dur != "0:00:00.000":
                total_duration = dur
                break

    metadata_additions = []
    if "media:duration" not in content:
        metadata_additions.append(
            f'    <meta property="media:duration">{total_duration}</meta>'
        )
    if "media:active-class" not in content:
        metadata_additions.append(
            '    <meta property="media:active-class">-epub-media-overlay-active</meta>'
        )

    if metadata_additions:
        additions_str = "\n".join(metadata_additions)
        # Insert before </metadata>
        content = content.replace("</metadata>", f"{additions_str}\n  </metadata>")

    # --- 2. Ensure version is 3.0 ---
    content = re.sub(r'version="2\.0"', 'version="3.0"', content)

    # --- 3. Add SMIL items to manifest and media-overlay attributes to XHTML items ---
    for xhtml_rel, smil_rel in smil_map.items():
        xhtml_name = Path(xhtml_rel).name
        smil_name = Path(smil_rel).name
        smil_stem = Path(smil_rel).stem
        smil_id = f"{smil_stem}smil"

        # Add SMIL item to manifest if not present
        if smil_rel not in content:
            smil_item = f'<item id="{smil_id}" href="{smil_rel}" media-type="application/smil+xml"/>'
            # Insert before the first xhtml item or at end of manifest
            manifest_match = re.search(r"(<manifest[^>]*>)", content)
            if manifest_match:
                insert_pos = manifest_match.end()
                content = content[:insert_pos] + f"\n{smil_item}" + content[insert_pos:]

        # Add media-overlay attribute to the XHTML item
        # Find the item element for this XHTML file
        xhtml_item_pattern = re.compile(
            rf'(<item\s[^>]*href="[^"]*{re.escape(xhtml_name)}"[^>]*?)(/?>)',
            re.DOTALL,
        )
        match = xhtml_item_pattern.search(content)
        if match and "media-overlay" not in match.group(0):
            new_item = match.group(1) + f' media-overlay="{smil_id}"' + match.group(2)
            content = content[:match.start()] + new_item + content[match.end():]

    opf_path.write_text(content, encoding="utf-8")
    print(f"  Updated {opf_path.name}")


def update_html_namespaces(xhtml_path: Path):
    """Add read-along namespace declarations to the <html> element."""
    content = xhtml_path.read_text(encoding="utf-8")

    # Check if already has the ibooks namespace
    if "ibooks" in content and "epub" in content:
        return  # Already has namespaces

    # Replace the <html ...> tag to include read-along namespaces
    html_pattern = re.compile(r"<html\s[^>]*>", re.DOTALL)
    match = html_pattern.search(content)
    if not match:
        return

    html_tag = match.group(0)

    # Add missing namespace declarations
    additions = []
    if "xmlns:ibooks" not in html_tag:
        additions.append('xmlns:ibooks="http://apple.com/ibooks/html-extensions"')
    if "xmlns:epub" not in html_tag:
        additions.append('xmlns:epub="http://www.idpf.org/2007/ops"')

    if not additions:
        return

    # Insert before the closing >
    new_tag = html_tag[:-1] + " " + " ".join(additions) + ">"
    content = content[:match.start()] + new_tag + content[match.end():]
    xhtml_path.write_text(content, encoding="utf-8")


def add_media_overlay_css(oebps: Path, color: str = DEFAULT_OVERLAY_COLOR):
    """Add media overlay CSS to the main stylesheet."""
    css_text = media_overlay_css(color)

    # Find CSS files
    css_files = list(oebps.rglob("*.css"))
    if not css_files:
        # Create a styles.css
        css_dir = oebps / "css"
        css_dir.mkdir(exist_ok=True)
        css_path = css_dir / "styles.css"
        css_path.write_text(css_text.strip() + "\n", encoding="utf-8")
        print(f"  Created {css_path.relative_to(oebps)} (overlay color: {color})")
        return

    # Find the main/common stylesheet (often styles.css or style.css)
    main_css = None
    for css in css_files:
        if css.stem.lower() in ("styles", "style", "main", "global"):
            main_css = css
            break
    if not main_css:
        main_css = css_files[0]

    content = main_css.read_text(encoding="utf-8")
    if "-epub-media-overlay-active" in content or "-media-overlay-active" in content:
        print(f"  {main_css.relative_to(oebps)}: media overlay CSS already present")
        return

    content += "\n" + css_text.strip() + "\n"
    main_css.write_text(content, encoding="utf-8")
    print(f"  Added media overlay CSS to {main_css.relative_to(oebps)} (overlay color: {color})")


def cmd_finalize(args):
    """Update OPF, HTML namespaces, and CSS for read-along."""
    epub_dir = Path(args.epub_dir)
    state = load_state(epub_dir)
    oebps = epub_dir / state.get("oebps_rel", "OEBPS")
    opf_path = epub_dir / state.get("opf_rel", find_content_opf(epub_dir).relative_to(epub_dir))
    smil_map = state.get("smil_map", {})
    audio_files = state.get("audio_files", [])
    exclude = set(state.get("exclude", []))
    overlay_color = getattr(args, "overlaycolor", None) or DEFAULT_OVERLAY_COLOR

    if not smil_map:
        print("Error: No SMIL files found. Run 'smil' first.")
        return 1

    print("Finalizing EPUB for read-along...")

    # Update content.opf
    update_content_opf(opf_path, oebps, smil_map, audio_files)

    # Update HTML namespaces
    print("  Updating HTML namespaces...")
    xhtml_files = state.get("xhtml_files", [])
    for xhtml_rel in xhtml_files:
        xhtml_name = Path(xhtml_rel).name
        if xhtml_name in exclude:
            continue
        xhtml_path = oebps / xhtml_rel
        if xhtml_path.exists():
            update_html_namespaces(xhtml_path)

    # Add CSS
    add_media_overlay_css(oebps, color=overlay_color)

    # Replace cover image if a new one was provided
    cover = getattr(args, "cover", None)
    if cover:
        cover_path = Path(cover)
        if cover_path.exists():
            replace_cover_image(oebps, opf_path, cover_path)
        else:
            print(f"  Warning: cover image not found: {cover_path}")

    # Make the cover tappable to start read-along
    add_readaloud_to_cover(oebps, xhtml_files)

    print(f"\nFinalization complete!")
    print(f"Next: python readalong.py pack {epub_dir}")
    return 0


# ---------------------------------------------------------------------------
# Step 6: Pack
# ---------------------------------------------------------------------------

def cmd_pack(args):
    """Repack the EPUB directory into an .epub file."""
    epub_dir = Path(args.epub_dir)
    output = Path(args.output) if args.output else epub_dir.with_suffix(".epub")

    if output.exists():
        backup = output.with_suffix(".epub.bak")
        print(f"Backing up existing EPUB to {backup.name}")
        shutil.move(str(output), str(backup))

    print(f"Packing {epub_dir} -> {output}...")

    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
        # mimetype must be first and uncompressed
        mimetype_path = epub_dir / "mimetype"
        if mimetype_path.exists():
            zf.write(mimetype_path, "mimetype", compress_type=zipfile.ZIP_STORED)

        # Add all other files
        for root, dirs, files in os.walk(epub_dir):
            # Skip hidden files and state file
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in sorted(files):
                if f.startswith(".") or f == "mimetype":
                    continue
                file_path = Path(root) / f
                arcname = str(file_path.relative_to(epub_dir))
                zf.write(file_path, arcname)

    print(f"EPUB written to {output}")
    print(f"Size: {output.stat().st_size:,} bytes")
    return 0


# ---------------------------------------------------------------------------
# Strip: Remove all read-along functionality
# ---------------------------------------------------------------------------

def strip_smil_files(oebps: Path) -> list[str]:
    """Delete all SMIL files. Returns list of deleted filenames."""
    deleted = []
    for smil_file in oebps.rglob("*.smil"):
        rel = str(smil_file.relative_to(oebps))
        smil_file.unlink()
        deleted.append(rel)
    return deleted


def strip_content_opf(opf_path: Path) -> None:
    """Remove all read-along metadata from content.opf."""
    content = opf_path.read_text(encoding="utf-8")

    # Remove media-overlay attributes from XHTML items
    content = re.sub(r'\s*media-overlay="[^"]*"', "", content)

    # Remove SMIL items from manifest
    content = re.sub(r'<item\s[^>]*media-type="application/smil\+xml"[^>]*/>\s*', "", content)
    content = re.sub(r"<!--\s*smil\s*-->\s*", "", content, flags=re.IGNORECASE)
    content = re.sub(r"<!--\s*SMIL\s*-->\s*", "", content)

    # Remove media overlay metadata
    content = re.sub(r'\s*<meta\s+property="media:duration">[^<]*</meta>', "", content)
    content = re.sub(r'\s*<meta\s+property="media:active-class">[^<]*</meta>', "", content)

    # Clean up blank lines left behind
    content = re.sub(r"\n{3,}", "\n\n", content)

    opf_path.write_text(content, encoding="utf-8")


def strip_xhtml(xhtml_path: Path) -> dict:
    """Remove all read-along artifacts from an XHTML file.

    Returns a dict with counts: {words_unwrapped, sentences_unwrapped,
    audio_tags_removed, buttons_removed}
    """
    content = xhtml_path.read_text(encoding="utf-8")
    counts = {"words_unwrapped": 0, "sentences_unwrapped": 0,
              "audio_removed": 0, "buttons_removed": 0}

    # Unwrap word spans: <span id="W1">word</span> -> word
    word_spans = re.findall(r'<span\s+id="W\d+">', content)
    counts["words_unwrapped"] = len(word_spans)
    content = re.sub(r'<span\s+id="W\d+">(.*?)</span>', r"\1", content)

    # Unwrap sentence spans: <span id="S1">sentence</span> -> sentence
    sent_spans = re.findall(r'<span\s+id="S\d+">', content)
    counts["sentences_unwrapped"] = len(sent_spans)
    content = re.sub(r'<span\s+id="S\d+">(.*?)</span>', r"\1", content, flags=re.DOTALL)

    # Remove <audio epub:type="ibooks:soundtrack" ...> tags
    audio_tags = re.findall(r'<audio\s[^>]*epub:type="ibooks:soundtrack"[^>]*>(?:</audio>)?', content)
    counts["audio_removed"] = len(audio_tags)
    content = re.sub(
        r'\s*<audio\s[^>]*epub:type="ibooks:soundtrack"[^>]*>(?:</audio>)?\s*', "\n", content)

    # Remove play/stop/startstop buttons
    button_tags = re.findall(r'<p\s[^>]*ibooks:readaloud="[^"]*"[^>]*>[^<]*</p>', content)
    counts["buttons_removed"] = len(button_tags)
    content = re.sub(r'\s*<p\s[^>]*ibooks:readaloud="[^"]*"[^>]*>[^<]*</p>\s*', "\n", content)

    # Remove xmlns:ibooks namespace declaration
    content = re.sub(r'\s*xmlns:ibooks="[^"]*"', "", content)

    # Remove epub:prefix attribute (added for ibooks)
    content = re.sub(r'\s*epub:prefix="[^"]*"', "", content)

    # Clean up blank lines
    content = re.sub(r"\n{3,}", "\n\n", content)

    xhtml_path.write_text(content, encoding="utf-8")
    return counts


def strip_css(oebps: Path) -> int:
    """Remove media overlay CSS rules from all stylesheets. Returns count of files modified."""
    modified = 0
    for css_path in oebps.rglob("*.css"):
        content = css_path.read_text(encoding="utf-8")
        original = content

        # Remove .-epub-media-overlay-active rule block
        content = re.sub(
            r'/\*\s*Read-along media overlay highlight\s*\*/\s*'
            r'\.-epub-media-overlay-active\s*\{[^}]*\}\s*',
            "", content)
        # Also match without the comment
        content = re.sub(r'\.-epub-media-overlay-active\s*\{[^}]*\}\s*', "", content)
        content = re.sub(r'\.-media-overlay-active\s*\{[^}]*\}\s*', "", content)

        # Remove play/stop button CSS rules
        content = re.sub(r'html\s+p#raplay\s*\{[^}]*\}\s*', "", content)
        content = re.sub(r'html\s+p#rastop\s*\{[^}]*\}\s*', "", content)
        content = re.sub(r'html\s+p#rass\s*\{[^}]*\}\s*', "", content)

        # Remove ibooks-media-overlay-enabled rules
        content = re.sub(
            r'html\.-ibooks-media-overlay-enabled\s+p#\w+\s*\{[^}]*\}\s*', "", content)

        # Clean up blank lines
        content = re.sub(r"\n{3,}", "\n\n", content)

        if content != original:
            css_path.write_text(content, encoding="utf-8")
            modified += 1

    return modified


def cmd_strip(args):
    """Remove all read-along functionality from an EPUB."""
    epub_dir = Path(args.epub_dir)
    oebps = find_oebps_dir(epub_dir)
    opf_path = find_content_opf(epub_dir)

    print(f"Stripping read-along from {epub_dir.name}...")

    # 1. Delete SMIL files
    deleted = strip_smil_files(oebps)
    if deleted:
        print(f"  Deleted {len(deleted)} SMIL files")
        for d in deleted:
            print(f"    {d}")
    else:
        print(f"  No SMIL files found")

    # 2. Clean content.opf
    strip_content_opf(opf_path)
    print(f"  Cleaned content.opf")

    # 3. Clean XHTML files
    total_words = 0
    total_sents = 0
    total_audio = 0
    total_buttons = 0
    xhtml_count = 0
    for xhtml_path in sorted(oebps.rglob("*.xhtml")):
        counts = strip_xhtml(xhtml_path)
        if any(counts.values()):
            xhtml_count += 1
            total_words += counts["words_unwrapped"]
            total_sents += counts["sentences_unwrapped"]
            total_audio += counts["audio_removed"]
            total_buttons += counts["buttons_removed"]

    print(f"  Cleaned {xhtml_count} XHTML files")
    if total_words:
        print(f"    Unwrapped {total_words} word spans")
    if total_sents:
        print(f"    Unwrapped {total_sents} sentence spans")
    if total_audio:
        print(f"    Removed {total_audio} soundtrack audio tags")
    if total_buttons:
        print(f"    Removed {total_buttons} play/stop buttons")

    # 4. Clean CSS
    css_modified = strip_css(oebps)
    if css_modified:
        print(f"  Cleaned {css_modified} CSS files")

    print(f"\nRead-along stripped. The EPUB is ready for translation.")
    if not args.keep_audio:
        # Check if there are narration audio files we could flag
        audio_dir = oebps / "audio"
        if audio_dir.exists():
            audio_files = list(audio_dir.iterdir())
            if audio_files:
                print(f"\n  Note: {len(audio_files)} audio files remain in {audio_dir.relative_to(epub_dir)}/")
                print(f"  Use --remove-audio to delete them, or keep them for re-recording.")
    return 0


# ---------------------------------------------------------------------------
# Auto: Full pipeline
# ---------------------------------------------------------------------------

def cmd_auto(args):
    """Run the full read-along pipeline."""
    print("=" * 60)
    print("Read-Along EPUB Automation — Full Pipeline")
    print("=" * 60)

    # Step 1: Prepare
    print("\n--- Step 1: Prepare ---")
    epub_path = Path(args.epub_file)
    out_dir = epub_path.with_suffix("")
    args.output = str(out_dir)
    result = cmd_prepare(args)
    if result != 0:
        return result

    # Step 2: Wrap
    print("\n--- Step 2: Wrap Words ---")
    args.epub_dir = str(out_dir)
    result = cmd_wrap(args)
    if result != 0:
        return result

    # Step 2.5: Narrate (if requested)
    if getattr(args, "narrate", False):
        print("\n--- Step 2.5: Generate Narration ---")
        result = cmd_narrate(args)
        if result != 0:
            return result

    # Step 3: Align
    print("\n--- Step 3: Align Audio ---")
    result = cmd_align(args)
    if result != 0:
        return result

    # Step 4: Generate SMIL
    print("\n--- Step 4: Generate SMIL ---")
    result = cmd_smil(args)
    if result != 0:
        return result

    # Step 5: Finalize
    print("\n--- Step 5: Finalize ---")
    result = cmd_finalize(args)
    if result != 0:
        return result

    # Step 6: Pack
    print("\n--- Step 6: Pack ---")
    args.output = str(epub_path.with_name(epub_path.stem + "_readalong.epub"))
    result = cmd_pack(args)
    if result != 0:
        return result

    print("\n" + "=" * 60)
    print("Pipeline complete!")
    print("=" * 60)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Read-Along EPUB Automation Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # prepare
    p_prepare = subparsers.add_parser("prepare", help="Unpack and analyze an EPUB")
    p_prepare.add_argument("epub_file", help="Path to the .epub file")
    p_prepare.add_argument("-o", "--output", help="Output directory (default: same name without .epub)")
    p_prepare.add_argument("--narration", help="Narration audio file to inject (e.g., audio.mp3)")
    p_prepare.add_argument("--backgroundmusic", help="Background music file to inject (e.g., song.mp3)")
    p_prepare.add_argument("--exclude", nargs="*", default=[], help="XHTML files to exclude from script")

    # wrap
    p_wrap = subparsers.add_parser("wrap", help="Wrap words in span tags with unique IDs")
    p_wrap.add_argument("epub_dir", help="Unpacked EPUB directory")
    p_wrap.add_argument("--exclude", nargs="*", default=[], help="XHTML files to exclude (e.g., copyright.xhtml)")
    p_wrap.add_argument("--level", choices=["word", "sentence"], default="word",
                        help="Wrapping granularity: 'word' highlights each word, "
                             "'sentence' highlights each paragraph/sentence (default: word)")

    # narrate
    p_narrate = subparsers.add_parser("narrate", help="Generate narration audio from text")
    p_narrate.add_argument("epub_dir", help="Unpacked EPUB directory")
    p_narrate.add_argument("--engine", choices=TTS_ENGINES, default="edge",
                           help="TTS engine (default: edge)")
    p_narrate.add_argument("--voice",
                           help="Voice name (engine-specific). "
                                "Edge: e.g., 'en-US-AndrewMultilingualNeural'; "
                                "ElevenLabs: e.g., 'Rachel'; "
                                "OpenAI: e.g., 'alloy', 'nova', 'shimmer'")
    p_narrate.add_argument("--per-page", action="store_true",
                           help="Generate one audio file per page (default: single file for whole book)")

    # align
    p_align = subparsers.add_parser("align", help="Generate word-level timestamps")
    p_align.add_argument("epub_dir", help="Unpacked EPUB directory")
    p_align.add_argument("--method", choices=["whisperx", "audacity"], default="whisperx",
                         help="Alignment method (default: whisperx)")
    p_align.add_argument("--labels-dir", help="Directory with Audacity label .txt files (for audacity method)")
    p_align.add_argument("--audio-map", nargs="*",
                         help="Manual audio mapping: page.xhtml=audio/file.m4a")
    p_align.add_argument("--file-audio-map",
                         help="JSON file with page-to-audio mappings (generated by prepare)")

    # smil
    p_smil = subparsers.add_parser("smil", help="Generate SMIL files from timestamps")
    p_smil.add_argument("epub_dir", help="Unpacked EPUB directory")

    # finalize
    p_finalize = subparsers.add_parser("finalize", help="Update OPF, HTML namespaces, and CSS")
    p_finalize.add_argument("epub_dir", help="Unpacked EPUB directory")
    p_finalize.add_argument("--overlaycolor", default=DEFAULT_OVERLAY_COLOR,
                            help=f"CSS color for highlighted words (default: {DEFAULT_OVERLAY_COLOR})")
    p_finalize.add_argument("--cover", help="Replacement cover image file (e.g., cover_with_play.jpg)")

    # pack
    p_pack = subparsers.add_parser("pack", help="Repack into an .epub file")
    p_pack.add_argument("epub_dir", help="Unpacked EPUB directory")
    p_pack.add_argument("-o", "--output", help="Output .epub file")

    # strip
    p_strip = subparsers.add_parser("strip", help="Remove all read-along functionality")
    p_strip.add_argument("epub_dir", help="Unpacked EPUB directory")
    p_strip.add_argument("--remove-audio", action="store_true",
                         help="Also delete audio files from OEBPS/audio/")
    p_strip.add_argument("--keep-audio", action="store_true", default=True,
                         help="Keep audio files (default)")

    # auto
    p_auto = subparsers.add_parser("auto", help="Run full pipeline")
    p_auto.add_argument("epub_file", help="Path to the .epub file")
    p_auto.add_argument("--narration", help="Existing narration audio file to inject (e.g., audio.mp3)")
    p_auto.add_argument("--backgroundmusic", help="Background music file to inject (e.g., song.mp3)")
    p_auto.add_argument("--narrate", action="store_true",
                        help="Generate narration audio via TTS (instead of providing --narration)")
    p_auto.add_argument("--engine", choices=TTS_ENGINES, default="edge",
                        help="TTS engine for --narrate (default: edge)")
    p_auto.add_argument("--voice", help="TTS voice name (engine-specific)")
    p_auto.add_argument("--per-page", action="store_true",
                        help="Generate one audio file per page (default: single file)")
    p_auto.add_argument("--exclude", nargs="*", default=[], help="XHTML files to exclude")
    p_auto.add_argument("--level", choices=["word", "sentence"], default="word",
                        help="Highlight granularity: word or sentence (default: word)")
    p_auto.add_argument("--method", choices=["whisperx", "audacity"], default="whisperx",
                        help="Alignment method")
    p_auto.add_argument("--labels-dir", help="Directory with Audacity label files")
    p_auto.add_argument("--audio-map", nargs="*",
                        help="Manual audio mapping: page.xhtml=audio/file.m4a")
    p_auto.add_argument("--file-audio-map",
                        help="JSON file with page-to-audio mappings (generated by prepare)")
    p_auto.add_argument("--overlaycolor", default=DEFAULT_OVERLAY_COLOR,
                        help=f"CSS color for highlighted words (default: {DEFAULT_OVERLAY_COLOR})")
    p_auto.add_argument("--cover", help="Replacement cover image file")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return 1

    commands = {
        "prepare": cmd_prepare,
        "wrap": cmd_wrap,
        "narrate": cmd_narrate,
        "align": cmd_align,
        "smil": cmd_smil,
        "finalize": cmd_finalize,
        "pack": cmd_pack,
        "strip": cmd_strip,
        "auto": cmd_auto,
    }

    return commands[args.command](args)


if __name__ == "__main__":
    sys.exit(main() or 0)
