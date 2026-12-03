"""Finalize translated DocBook XML and entity (.ent) files coming back from Phrase TMS.

Reads   translated/<phrase-locale>/<client-id>/path/to/file.xml
Writes  final/<client-id>/<language>/path/to/file.xml

For every file it:
  * converts to UTF-8 with Unix newlines
  * restores the entity references in attribute values that preprocess_xml.py protected
  * makes the XML declaration match the English source (Phrase TMS adds one to files without)
  * sets xml:lang to the target language (XML only)
  * checks the file is still well-formed; broken files are NOT delivered
  * warns if the DOCTYPE or the entity references differ from the English source
  * warns about text that moved out of its element (DocBook validation fails) and about
    headings that start lowercase where the English starts with a capital
"""
import datetime
import os
import re
import sys
from pathlib import Path

import l10n_common as common

# --- CONFIGURATION ---
TARGET_PRODUCT = os.getenv('SPECIFIC_PRODUCT', '').strip()
SRC_DIR = os.getenv("SRC_DIR", "translated")
DST_DIR = os.getenv("DST_DIR", "final")
# English files as they were sent to Phrase TMS; used for the comparison checks.
REF_DIR = os.getenv("REF_DIR", "processed")
# English files as synced from the client repo; the non-translated entity files are copied from here.
SOURCE_DIR = os.getenv("SOURCE_DIR", "source")
SET_XML_LANG = os.getenv("SET_XML_LANG", "true").lower() != "false"
LOG_DIR = "logs"

os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(DST_DIR, exist_ok=True)

timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
run_id = os.getenv("GITHUB_RUN_ID", "local")
LOG_FILE = f"{LOG_DIR}/postprocess_log_{timestamp}_{run_id}.txt"

stats = {"processed": 0, "errors": 0, "skipped": 0, "warnings": 0, "copied": 0}

XML_LANG_RE = re.compile(r'(xml:lang\s*=\s*)(["\'])en(?:[-_][A-Za-z]+)?\2')


def log(msg):
    print(msg)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(msg + "\n")


def warn(msg):
    stats["warnings"] += 1
    log(f"⚠ {msg}")


def get_target_lang(phrase_folder):
    """
    Determines the target language code from the Phrase TMS locale folder.
    - Standard: the 2-letter language code SUSE delivers under (de_de -> de, pt_br -> pt, zh_cn -> zh)
    - Exceptions: see below
    """
    folder = phrase_folder.lower().replace("-", "_")

    # EXCEPTIONS: Phrase locales that are delivered under a different code.
    # Needed if two locales of one language are ever translated (for example zh_cn and zh_tw),
    # because both would otherwise be delivered to the same folder.
    exceptions = {}

    if folder in exceptions:
        return exceptions[folder]

    # DEFAULT: the language part of the locale (fr_fr -> fr)
    return folder.split("_")[0]


def get_xml_lang(phrase_folder):
    """
    Determines the xml:lang value written into the translated XML files.
    - Standard: the full locale, lowercase with a hyphen (de_de -> de-de, pt_br -> pt-br, zh_cn -> zh-cn).
      SUSE's stylesheets need the language and region: 2-letter codes (zh, pt) produce empty HTML.
    - Exceptions: see below
    """
    folder = phrase_folder.lower().replace("-", "_")

    # EXCEPTIONS: Phrase locales whose xml:lang must differ from the default
    exceptions = {}

    if folder in exceptions:
        return exceptions[folder]

    return folder.replace("_", "-")


def split_path(rel: str):
    """
    Input structure from Phrase: translated/fr_fr/suse-repo-b/path/to/file.xml
    Returns (lang_code, xml_lang, repo_id, content_path) or None if the path is too short.
    lang_code is the delivery folder (fr), xml_lang the value for xml:lang (fr-fr).
    """
    parts = rel.split(os.sep)
    if len(parts) < 3:
        return None
    return get_target_lang(parts[0]), get_xml_lang(parts[0]), parts[1], os.path.join(*parts[2:])


def finalize_xml(text, xml_lang, reference, rel):
    """Return (text, error). error is set if the file must not be delivered."""
    # Put back the entity references that preprocess_xml.py protected in attribute values
    text, _ = common.restore_attr_entities(text)
    if reference is not None:
        reference, _ = common.restore_attr_entities(reference)
        # Phrase TMS adds an XML declaration to files that have none; follow the English source
        text, action = common.match_xml_declaration(text, reference)
        if action:
            log(f"XML declaration {action} to match the English source: {rel}")

    error = common.check_wellformed(text)
    if error:
        return text, f"not well-formed XML: {error}"

    if SET_XML_LANG:
        text = XML_LANG_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{xml_lang}{m.group(2)}", text)

    if reference is not None:
        if common.doctype_of(text) != common.doctype_of(reference):
            warn(f"{rel}: DOCTYPE differs from the English source (entities may be undefined)")
        src_refs, tgt_refs = common.entity_refs(reference), common.entity_refs(text)
        if src_refs != tgt_refs:
            missing = sorted(set(r for r in src_refs if src_refs.count(r) > tgt_refs.count(r)))
            added = sorted(set(r for r in tgt_refs if tgt_refs.count(r) > src_refs.count(r)))
            warn(f"{rel}: entity references differ from the English source. Fewer: {missing or '-'}  More: {added or '-'}")
        compare_with_source(common.parse_for_checks(reference), common.parse_for_checks(text), xml_lang, rel)
    return text, None


# Languages without upper and lower case: the lowercase title check is skipped for them.
CASELESS_LANGUAGES = ("ja", "zh", "ko")
# Headings and list terms: these should start with a capital letter if the English does.
HEADING_ELEMENTS = {"title", "subtitle", "term", "glossterm", "bridgehead"}
# Inline elements (the inline lists of the Phrase TMS XML filter). Word order in the translation
# can legitimately move them, so the "text outside its element" check skips them.
INLINE_ELEMENTS = set("""phrase emphasis link guimenu guibutton guilabel guisubmenu menuchoice quote firstterm
    citetitle abbrev acronym footnote superscript subscript trademark command literal filename replaceable option
    systemitem envar code uri keycap keycombo application package prompt productname xref co varname constant
    userinput computeroutput parameter tag orgname remark""".split())
_FIRST_LETTER_RE = re.compile(r"[^\W\d_]")


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _own_text(element):
    """The text directly inside an element, without the text of its child elements."""
    return (element.text or "") + "".join(child.tail or "" for child in element)


def _short(text, length=80):
    text = " ".join(text.replace(common.ENTITY_MARK, "&…;").split())
    return text if len(text) <= length else text[:length] + "…"


def _aligned(ref_root, tgt_root):
    """Pairs of English and translated elements. Elements are matched by their position
    in the document; where the translation added or lost elements, the pairs around
    the difference are left out."""
    import difflib
    ref, tgt = list(ref_root.iter()), list(tgt_root.iter())
    matcher = difflib.SequenceMatcher(None, [e.tag for e in ref], [e.tag for e in tgt], autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            yield from zip(ref[i1:i2], tgt[j1:j2])


def _first_letter(element):
    """First letter of an element's text, or None if it starts with an entity or has no letter."""
    text = "".join(element.itertext()).lstrip()
    if not text or text.startswith(common.ENTITY_MARK):
        return None
    m = _FIRST_LETTER_RE.search(text)
    return m.group(0) if m else None


def compare_with_source(ref_root, tgt_root, xml_lang, rel):
    """Warnings for translation problems that still give valid XML."""
    if ref_root is None or tgt_root is None:
        return
    check_case = not xml_lang.lower().startswith(CASELESS_LANGUAGES)
    for ref, tgt in _aligned(ref_root, tgt_root):
        name = _local(ref.tag)
        # Text that moved out of its element, for example out of <phrase> into <textobject>.
        # DocBook does not allow text in these places, so the file fails validation.
        if name not in INLINE_ELEMENTS and not _own_text(ref).strip() and _own_text(tgt).strip():
            warn(f"{rel}: text outside its element, directly in <{name}>: \"{_short(_own_text(tgt))}\"")
        # Headings that start with a lowercase letter where the English starts with a capital
        if check_case and name in HEADING_ELEMENTS:
            en, tr = _first_letter(ref), _first_letter(tgt)
            if en and tr and en.isupper() and tr.islower():
                warn(f"{rel}: <{name}> starts with a lowercase letter: \"{_short(''.join(tgt.itertext()))}\" "
                     f"(English: \"{_short(''.join(ref.itertext()))}\")")


def finalize_ent(text, reference):
    """Return (text, error). error is set if the file must not be delivered."""
    bad = common.check_ent(text)
    if bad:
        return text, f"{len(bad)} line(s) are no longer valid <!ENTITY name \"value\"> declarations, first: {bad[0]}"
    if reference is not None and common.entity_names(text) != common.entity_names(reference):
        return text, "entity names differ from the English source"
    return text, None


# --- MAIN ---
with open(LOG_FILE, "w", encoding="utf-8") as f:
    f.write(f"Postprocess started: {datetime.datetime.now()}\n\n")

# FAIL-SAFE LOGIC
force_all = os.getenv("FORCE_ALL", "false").lower() == "true"
files_to_process = []

if force_all:
    # Manual override requested: process the whole directory
    files_to_process = [str(p) for p in Path(SRC_DIR).rglob("*") if p.is_file() and common.file_kind(str(p))]
    log("⚠ MANUAL OVERRIDE TRIGGERED: Processing ALL files.")
else:
    # Delta processing: Only read the files modified by Git
    try:
        with open("changed_files.txt", "r") as f:
            for line in f:
                filepath = line.strip()
                # Ensure the changed file is a translatable XML/ENT file inside the translated directory
                if common.file_kind(filepath) and filepath.startswith(SRC_DIR) and os.path.exists(filepath):
                    files_to_process.append(filepath)
    except FileNotFoundError:
        log("No changed_files.txt manifest found. Skipping delta processing.")

for src_path in sorted(files_to_process):
    rel = os.path.relpath(src_path, SRC_DIR)
    location = split_path(rel)

    if not location:
        log(f"⚠ Skipping invalid path depth: {rel}")
        stats["skipped"] += 1
        continue

    lang_code, xml_lang, repo_id, content_path = location

    # If a specific product was typed in, and this file doesn't match it, skip it
    if TARGET_PRODUCT and repo_id != TARGET_PRODUCT:
        stats["skipped"] += 1
        continue

    # Target structure: final / REPO_ID / LANG_CODE / CONTENT
    dst_path = os.path.join(DST_DIR, repo_id, lang_code, content_path)

    text, reencoded = common.read_text(src_path, log)
    text = common.to_lf(text)

    ref_path = os.path.join(REF_DIR, repo_id, content_path)
    reference = common.read_text(ref_path, log)[0] if os.path.isfile(ref_path) else None

    if common.file_kind(src_path) == "xml":
        if reencoded:
            text = common.declare_utf8(text)
        text, error = finalize_xml(text, xml_lang, reference, rel)
    else:
        text, error = finalize_ent(text, reference)

    if error:
        stats["errors"] += 1
        log(f"❌ NOT DELIVERED: {rel}: {error}")
        continue

    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    with open(dst_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)

    stats["processed"] += 1
    log(f"✓ Processed: {rel} -> {dst_path}")


def copy_unchanged_files():
    """Copy the files that are not translated (generic-entities.ent, ...,
    license_gfdl1.2.xml) from the English source into every delivered language folder,
    so the references in the translated files (../common/generic-entities.ent,
    ../common/license_gfdl1.2.xml) resolve."""
    if not os.path.isdir(SOURCE_DIR):
        return
    for repo_id in sorted(os.listdir(DST_DIR)):
        src_repo, dst_repo = os.path.join(SOURCE_DIR, repo_id), os.path.join(DST_DIR, repo_id)
        if not os.path.isdir(src_repo) or not os.path.isdir(dst_repo):
            continue
        if TARGET_PRODUCT and repo_id != TARGET_PRODUCT:
            continue
        files = [p for p in Path(src_repo).rglob("*") if p.is_file() and common.is_copied_unchanged(str(p))]
        for lang_dir in sorted(p for p in Path(dst_repo).iterdir() if p.is_dir()):
            for p in files:
                dst = lang_dir / p.relative_to(src_repo)
                data = p.read_bytes()
                if dst.is_file() and dst.read_bytes() == data:
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                stats["copied"] += 1
                log(f"✓ Copied unchanged: {p} -> {dst}")


copy_unchanged_files()

log(f"\n=== Postprocess Complete ===")
log(f"Summary: Processed={stats['processed']}, Copied unchanged={stats['copied']}, Warnings={stats['warnings']}, Errors={stats['errors']}, Skipped={stats['skipped']}")

# A non-zero exit marks the workflow run as failed. The files that passed are still committed.
if stats["errors"]:
    sys.exit(1)
