"""
upload_assessment.py
====================
Uploads a pre-built assessment JSON file to Firebase Firestore so it appears
as a 'ready' assessment for a child in the AaravTutor app, OR generates a
clean printable A4 PDF worksheet (+ optional Answer Key) when `--pdf` is passed.

Firestore path: kids/{child}/assessments/{auto-id}

Usage (from repo root, with venv activated):
  python scripts/upload_assessment.py --child Anish --subject Mathematics --class 7 --file scripts/assessment.json

Generate printable PDF instead of uploading:
  python scripts/upload_assessment.py --child Anish --subject Mathematics --class 7 --file scripts/assessment.json --pdf
  python scripts/upload_assessment.py --file scripts/assessment.json --pdf --output worksheet.pdf --no-answers

Dry-run (validates JSON, no writes):
  python scripts/upload_assessment.py --child Anish --subject Mathematics --class 7 --file scripts/assessment.json --dry-run

Arguments:
  --child       Child's name as stored in Firestore (required for upload; optional for --pdf)
  --subject     Subject name (e.g. "English", "Hindi", "Mathematics")
  --class       Class number as string (e.g. "7" or "9")
  --file        Path to the assessment JSON file (relative to repo root or absolute)
  --pdf         Generate a printable A4 PDF instead of uploading to Firestore
  --output, -o  Output PDF path (defaults to <input_stem>.pdf next to the JSON file)
  --no-answers  Omit the Answer Key & Explanations section from the generated PDF
  --dry-run     Validate and preview without writing to Firestore or disk
"""

import argparse
import json, re, math, random
from collections import Counter
import sys, subprocess, shutil, tempfile
from datetime import datetime, timezone
from pathlib import Path

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass


# ── Repo root (this file is in scripts/) ──────────────────────────────────────
_REPO_ROOT = Path(__file__).resolve().parent.parent

# Load .env
try:
    from dotenv import load_dotenv
    load_dotenv(_REPO_ROOT / '.env')
except ImportError:
    pass

# ── Constants ──────────────────────────────────────────────────────────────────
STORAGE_BUCKET   = 'aaravtutor-1e880.firebasestorage.app'
SERVICE_ACCOUNT  = _REPO_ROOT / 'mynoo-1e880-serviceaccount.json'

# Subject → language code (matches app logic)
SUBJECT_LANG: dict[str, str] = {
    'hindi':   'hi',
    'punjabi': 'pa',
}

# Question types accepted by the app
VALID_TYPES = {
    'mcq', 'short_answer', 'transformation', 'fill_blank',
    'error_correction', 'jumbled', 'match_columns', 'translation',
    'equation_balancing', 'reaction_identification',
}


# ── Helpers ────────────────────────────────────────────────────────────────────

def _lang_for_subject(subject: str) -> str:
    return SUBJECT_LANG.get(subject.strip().lower(), 'en')


def clean_latex_to_unicode(text: str) -> str:
    """Convert LaTeX math symbols into clean Unicode text (e.g. \\dfrac{7}{10} -> 7/10, 65^{\\circ} -> 65°)."""
    if not text or not isinstance(text, str):
        return text

    s = text

    # 1. Fractions: \dfrac{a}{b}, \frac{a}{b}, \tfrac{a}{b}, \cfrac{a}{b}
    for _ in range(3):
        s = re.sub(r'\\(?:d|t|c)?frac\s*\{([^}]+)\}\s*\{([^}]+)\}', r'\1/\2', s)

    # 2. Text/font styling macros: \text{...}, \mathrm{...}, \mathbf{...}, \mathit{...}, \mathsf{...}, \mathtt{...}
    s = re.sub(r'\\(?:text|mathrm|mathbf|mathit|mathsf|mathtt)\s*\{([^}]+)\}', r'\1', s)

    # 3. Accents / lines: \overline{...}, \vec{...}, \hat{...}
    s = re.sub(r'\\(?:overline|vec|hat)\s*\{([^}]+)\}', r'\1', s)

    # 4. Kerning and micro-spacing: \!, \,, \;, \quad, \qquad
    s = re.sub(r'\\(?:!|,|;|quad|qquad)', '', s)

    # 5. Left/right delimiter pairs: \left(, \right), \left[, \right], \left\{, \right\}, \{, \}
    s = re.sub(r'\\left\s*([(\[{|.])', r'\1', s)
    s = re.sub(r'\\right\s*([)\]}|.])', r'\1', s)
    s = re.sub(r'\\\{', '{', s)
    s = re.sub(r'\\\}', '}', s)

    # 6. Degrees, Angles, Operators, Symbols
    replacements = [
        (r'\^\s*\{\s*\\circ\s*\}', '°'),
        (r'\^\s*\{\s*\\degree\s*\}', '°'),
        (r'\^\s*\{\s*°\s*\}', '°'),
        (r'\{\s*°\s*\}', '°'),
        (r'\^\s*\\circ', '°'),
        (r'\^\\circ', '°'),
        (r'\\circ', '°'),
        (r'\^\degree', '°'),
        (r'\\degree', '°'),
        (r'\\angle', '∠'),
        (r'\\measuredangle', '∡'),
        (r'\\rightleftharpoons', '⇌'),
        (r'\\rightarrow', '→'),
        (r'\\leftarrow', '←'),
        (r'\\Rightarrow', '⇒'),
        (r'\\Leftarrow', '⇐'),
        (r'\\leftrightarrow', '↔'),
        (r'\\to\b', '→'),
        (r'\\gets\b', '←'),
        (r'\\implies', '⇒'),
        (r'\\iff', '⇔'),
        (r'\\perp', '⊥'),
        (r'\\parallel', '∥'),
        (r'\\approx', '≈'),
        (r'\\neq', '≠'),
        (r'\\ne\b', '≠'),
        (r'\\le(?:q)?\b', '≤'),
        (r'\\ge(?:q)?\b', '≥'),
        (r'\\times', '×'),
        (r'\\div', '÷'),
        (r'\\pm', '±'),
        (r'\\mp', '∓'),
        (r'\\cdot', '·'),
        (r'\\infty', '∞'),
        (r'\\pi', 'π'),
        (r'\\theta', 'θ'),
        (r'\\alpha', 'α'),
        (r'\\beta', 'β'),
        (r'\\gamma', 'γ'),
        (r'\\delta', 'δ'),
        (r'\\mu', 'μ'),
        (r'\\sigma', 'σ'),
    ]

    for pattern, repl in replacements:
        s = re.sub(pattern, repl, s)

    # 7. Subscripts & Superscripts
    sub_map = {'0': '₀', '1': '₁', '2': '₂', '3': '₃', '4': '₄', '5': '₅', '6': '₆', '7': '₇', '8': '₈', '9': '₉', '+': '₊', '-': '₋', '=': '₌', '(': '₍', ')': '₎', 'a': 'ₐ', 'e': 'ₑ', 'o': 'ₒ', 'x': 'ₓ', 'h': 'ₕ', 'k': 'ₖ', 'l': 'ₗ', 'm': 'ₘ', 'n': 'ₙ', 'p': 'ₚ', 's': 'ₛ', 't': 'ₜ'}
    sup_map = {'0': '⁰', '1': '¹', '2': '²', '3': '³', '4': '⁴', '5': '⁵', '6': '⁶', '7': '⁷', '8': '⁸', '9': '⁹', '+': '⁺', '-': '⁻', '=': '⁼', '(': '⁽', ')': '⁾', 'n': 'ⁿ', 'i': 'ⁱ'}

    def sub_replacer(match):
        val = match.group(1)
        if all(ch in sub_map for ch in val):
            return "".join(sub_map[ch] for ch in val)
        return f"_{val}"

    def sup_replacer(match):
        val = match.group(1)
        if all(ch in sup_map for ch in val):
            return "".join(sup_map[ch] for ch in val)
        return f"^{val}"

    s = re.sub(r'_\{\s*([^}]+)\s*\}', sub_replacer, s)
    s = re.sub(r'\^\{\s*([^}]+)\s*\}', sup_replacer, s)
    s = re.sub(r'\^([0-9a-zA-Z])', sup_replacer, s)
    s = re.sub(r'_([0-9a-zA-Z])', sub_replacer, s)

    # 8. Remove inline math dollar signs e.g., $70°, 110°$ -> 70°, 110°
    s = re.sub(r'\$([^$]+)\$', r'\1', s)

    return s



def _sanitize_latex_in_json(raw_text: str) -> str:
    """Fix unescaped LaTeX backslashes inside JSON strings (e.g. \\circ -> \\\\circ)."""
    result = []
    i = 0
    length = len(raw_text)
    in_string = False

    while i < length:
        ch = raw_text[i]
        if ch == '"' and (i == 0 or raw_text[i-1] != '\\'):
            in_string = not in_string
            result.append(ch)
            i += 1
            continue

        if in_string and ch == '\\':
            if i + 1 < length:
                nxt = raw_text[i+1]
                if nxt in ['"', '\\', '/', 'b', 'f', 'n', 'r', 't']:
                    result.append('\\')
                    result.append(nxt)
                    i += 2
                    continue
                elif nxt == 'u' and i + 5 < length and all(c in '0123456789abcdefABCDEF' for c in raw_text[i+2:i+6]):
                    result.append('\\')
                    result.append('u')
                    i += 2
                    continue
                else:
                    result.append('\\\\')
                    i += 1
                    continue
        result.append(ch)
        i += 1
    return "".join(result)


def extract_func_args(stmt: str, func_name: str) -> list[str]:
    """Extract comma-separated arguments inside func_name(...) handling nested parentheses."""
    idx = stmt.find(func_name + "(")
    if idx == -1:
        return []
    start_idx = idx + len(func_name) + 1
    depth = 1
    arg_start = start_idx
    args = []

    i = start_idx
    while i < len(stmt) and depth > 0:
        ch = stmt[i]
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                args.append(stmt[arg_start:i].strip())
                break
        elif ch == ',' and depth == 1:
            args.append(stmt[arg_start:i].strip())
            arg_start = i + 1
        i += 1
    return args


def _validate_questions(questions: list, passages: dict) -> list[str]:
    """Return a list of validation error strings (empty = OK)."""
    errors: list[str] = []
    ids_seen: set[str] = set()

    for i, q in enumerate(questions):
        label = f'Q{i + 1} (id={q.get("id", "?")})'

        # Required fields
        if not q.get('id'):
            errors.append(f'{label}: missing "id"')
        elif q['id'] in ids_seen:
            errors.append(f'{label}: duplicate id "{q["id"]}"')
        else:
            ids_seen.add(q['id'])

        qtype = str(q.get('type', '')).strip().lower()
        if qtype not in VALID_TYPES:
            errors.append(f'{label}: unknown type "{qtype}" — must be one of {sorted(VALID_TYPES)}')

        if not str(q.get('question', '')).strip():
            errors.append(f'{label}: "question" text is empty')

        marks = q.get('marks')
        if marks is None:
            errors.append(f'{label}: missing "marks"')
        elif not isinstance(marks, (int, float)) or marks <= 0:
            errors.append(f'{label}: "marks" must be a positive number')

        # Type-specific checks
        if qtype == 'mcq':
            opts = q.get('options', [])
            if not isinstance(opts, list) or len(opts) < 2:
                errors.append(f'{label}: MCQ needs at least 2 options')
            ci = q.get('correctIndex')
            if ci is None:
                errors.append(f'{label}: MCQ missing "correctIndex"')
            elif not isinstance(ci, int) or ci < 0 or ci >= len(opts):
                errors.append(f'{label}: MCQ "correctIndex" {ci} is out of range')

        if qtype == 'fill_blank':
            blanks = q.get('blanks', [])
            if not isinstance(blanks, list) or len(blanks) == 0:
                errors.append(f'{label}: fill_blank missing "blanks" array')

        if qtype == 'match_columns':
            col_a = q.get('columnA', [])
            col_b = q.get('columnB', [])
            if not isinstance(col_a, list) or len(col_a) == 0:
                errors.append(f'{label}: match_columns missing or empty "columnA" array')
            if not isinstance(col_b, list) or len(col_b) == 0:
                errors.append(f'{label}: match_columns missing or empty "columnB" array')

        # Passage reference validation
        passage_id = (q.get('passageId') or '').strip()
        if passage_id and passage_id not in passages:
            errors.append(f'{label}: references passageId "{passage_id}" which is not in "passages"')

    return errors


def _load_and_validate(json_path: Path) -> tuple[list, dict, str | None]:
    """Load JSON, return (questions_list, passages_dict, title). Exits on error."""
    if not json_path.exists():
        sys.exit(f'❌  File not found: {json_path}')

    raw_text = json_path.read_text(encoding='utf-8')
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        sanitized = _sanitize_latex_in_json(raw_text)
        try:
            data = json.loads(sanitized)
        except json.JSONDecodeError as e:
            sys.exit(f'❌  Invalid JSON in {json_path.name}: {e}')

    # Accept bare array OR {questions: [...], passages: [...], title: "..."}
    if isinstance(data, list):
        questions = data
        passages_list: list = []
        file_title: str | None = None
    elif isinstance(data, dict):
        questions = data.get('questions', [])
        passages_list = data.get('passages', [])
        file_title = data.get('title') or None
    else:
        sys.exit('❌  JSON must be an array of questions or an object with a "questions" key.')

    if not isinstance(questions, list) or len(questions) == 0:
        sys.exit('❌  No questions found in JSON.')

    # Build passage lookup dict
    passages: dict[str, str] = {}
    for p in passages_list:
        if isinstance(p, dict) and p.get('id') and p.get('text'):
            passages[str(p['id'])] = str(p['text'])

    errors = _validate_questions(questions, passages)
    if errors:
        print(f'❌  Validation failed with {len(errors)} error(s):')
        for err in errors:
            print(f'    • {err}')
        sys.exit(1)

    return questions, passages, file_title




def normalize_asy_backslashes(code: str) -> str:
    """Fix over-escaped LaTeX backslashes in Asymptote code.

    JSON files often contain doubly-escaped backslashes (e.g. \\\\circ instead
    of \\circ).  After json.loads() this results in \\\\circ in the Python
    string, but Asymptote / LaTeX needs exactly \\circ (one backslash).

    This collapses runs of 2+ backslashes before known LaTeX command names
    down to a single backslash.
    """
    # Known LaTeX commands used in geometry Asymptote code
    latex_cmds = (
        'circ', 'angle', 'degree', 'triangle', 'square', 'perp',
        'parallel', 'approx', 'neq', 'leq', 'geq', 'le', 'ge',
        'times', 'div', 'pi', 'theta', 'alpha', 'beta', 'gamma',
        'delta', 'frac', 'sqrt', 'implies', 'infty', 'pm', 'mp',
        'cdot', 'ldots', 'cdots', 'text', 'mathrm', 'mathbf',
        'overline', 'underline', 'hat', 'bar', 'vec', 'tilde',
    )
    pattern = r'\\{2,}(' + '|'.join(latex_cmds) + r')'
    return re.sub(pattern, r'\\\1', code)


def fix_asy_format_int_real(code: str) -> str:
    """Fix Asymptote 3.x incompatibility: format("%d", expr) fails when expr is real.

    In Asymptote 3.x, integer division (e.g. i/10) returns a real, but
    format("%d", ...) requires an int argument.  This wraps the argument
    in an explicit (int)(...) cast to make it compatible.

    Handles patterns like:
      format("%d", i/10)  ->  format("%d", (int)(i/10))
    """
    # Match format("%d", <expr>) where expr doesn't already start with (int)
    def _fix_match(m):
        expr = m.group(1).strip()
        if expr.startswith('(int)'):
            return m.group(0)  # already cast
        return f'format("%d", (int)({expr}))'

    return re.sub(r'format\s*\(\s*"%d"\s*,\s*([^)]+)\)', _fix_match, code)


def sanitize_asy_code(code: str) -> str:
    """Apply all Asymptote code sanitization/normalization steps."""
    code = normalize_asy_backslashes(code)
    code = fix_asy_format_int_real(code)
    return code


def get_asy_binary() -> str | None:
    """Locate the Asymptote ('asy') binary executable on the system."""
    asy_candidates = [
        r"C:\Program Files\Asymptote\asy.exe",
        shutil.which("asy"),
        r"C:\Program Files (x86)\Asymptote\asy.exe",
        r"C:\Asymptote\asy.exe",
        r"c:\Apps\Mynoo\asy_bin\asy.exe",
    ]
    return next((path for path in asy_candidates if path and Path(path).exists()), None)


def convert_asy_to_svg(asy_code: str, asy_bin: str | None = None) -> str:
    """Convert Asymptote vector graphics code into an SVG string.
    Uses native 'asy' CLI executable ONLY. Returns empty string if asy is missing or fails.
    """
    if not asy_code or not asy_code.strip():
        return ""

    if not asy_bin:
        asy_bin = get_asy_binary()

    if not asy_bin:
        return ""

    code = sanitize_asy_code(asy_code.strip())

    try:
        # Build environment PATH with MiKTeX & Ghostscript binary directories
        import os
        env = dict(os.environ)
        extra_paths = [
            r"C:\Program Files\Asymptote",
            r"C:\Users\agarw\AppData\Local\Programs\MiKTeX\miktex\bin\x64",
            r"C:\Program Files\MiKTeX\miktex\bin\x64",
            r"C:\Program Files\gs\gs10.07.1\bin",
        ]
        # Search for any ghostscript bin folders
        gs_base = Path(r"C:\Program Files\gs")
        if gs_base.exists():
            for sub in gs_base.glob("gs*/bin"):
                extra_paths.append(str(sub))

        env['PATH'] = ";".join([p for p in extra_paths if Path(p).exists()]) + ";" + env.get('PATH', '')
        env['LIBGS'] = r"C:\Program Files\gs\gs10.07.1\bin\gsdll64.dll"
        env['ASYMPTOTE_GS'] = r"C:\Program Files\gs\gs10.07.1\bin\gswin64c.exe"
        env['MIKTEX_ENABLE_INSTALL'] = '0'
        env['MIKTEX_AUTO_INSTALL'] = '2'
        env['MIKTEX_NONINTERACTIVE'] = '1'

        # Add helper preamble if using common unimported functions like rightanglemark
        preamble = ""
        if "rightanglemark" in code and "path rightanglemark" not in code:
            preamble += (
                "path rightanglemark(pair A, pair B, pair C, real size=1) {\n"
                "    pair u = unit(A-B)*size;\n"
                "    pair v = unit(C-B)*size;\n"
                "    return B+u--B+u+v--B+v;\n"
                "}\n"
            )

        full_code = preamble + code

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            asy_file = tmp_path / "diagram.asy"
            out_prefix = tmp_path / "diagram"
            asy_file.write_text(full_code, encoding="utf-8")

            # Strategy 1a: Native asy -f svg (using latex + dvisvgm)
            cmd = [asy_bin, "-f", "svg", "-o", str(out_prefix), str(asy_file)]
            try:
                res = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, text=True, env=env)
                svg_files = list(tmp_path.glob("*.svg"))
                if res.returncode == 0 and svg_files:
                    svg_content = svg_files[0].read_text(encoding="utf-8")
                    if "<svg" in svg_content:
                        return svg_content
                else:
                    stderr_msg = (res.stderr or '').strip()[:200]
                    print(f"⚠️ asy SVG failed (exit {res.returncode}): {stderr_msg}")
            except subprocess.TimeoutExpired:
                print("⚠️ asy SVG timed out after 15s")

            # Strategy 1b: PDF generation with -tex none + PyMuPDF
            pdf_cmd = [asy_bin, "-f", "pdf", "-tex", "none", "-o", str(out_prefix), str(asy_file)]
            try:
                res_pdf = subprocess.run(pdf_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, text=True, env=env)
                pdf_files = list(tmp_path.glob("*.pdf"))
                if res_pdf.returncode == 0 and pdf_files:
                    try:
                        import fitz
                        doc = fitz.open(pdf_files[0])
                        svg_content = doc[0].get_svg_image()
                        doc.close()
                        if "<svg" in svg_content:
                            return svg_content
                    except Exception:
                        pass
                else:
                    stderr_msg = (res_pdf.stderr or '').strip()[:200]
                    print(f"⚠️ asy PDF fallback failed (exit {res_pdf.returncode}): {stderr_msg}")
            except subprocess.TimeoutExpired:
                print("⚠️ asy PDF fallback timed out after 5s")
    except Exception as err:
        print(f"⚠️ asy execution warning: {err}")

    return ""


def convert_matplotlib_to_svg(py_code: str) -> str:
    """Convert Matplotlib Python diagram code into an SVG string.
    Runs the Python code in a temporary directory using sys.executable and captures the generated SVG file.
    Returns SVG content string or empty string if failed.
    """
    if not py_code or not py_code.strip():
        return ""

    code = py_code.strip()
    # Escape single-backslash LaTeX commands ONLY inside non-raw Python string literals
    # (e.g. '$\times 3$' -> '$\\times 3$', while leaving r'$\times 5$' untouched)
    _latex_esc_re = re.compile(
        r'(?<!\\)\\(times|theta|triangle|text|to|tfrac|frac|neq|ne|nabla|nu|rightarrow|rho|beta|alpha|approx|angle)'
    )

    def _fix_non_raw_str(m: re.Match) -> str:
        prefix, quote, body = m.group(1), m.group(2), m.group(3)
        if prefix.lower() == 'r':
            return m.group(0)
        return f'{prefix}{quote}{_latex_esc_re.sub(r"\\\\\1", body)}{quote}'

    code = re.sub(r'([rRuUbBfF]?)(["\'])((?:\\.|(?!\2)[^\\\n])*)\2', _fix_non_raw_str, code)

    # Prepend non-interactive backend configuration so plt.show() does not block
    preamble = (
        "import matplotlib\n"
        "matplotlib.use('Agg')\n"
    )

    # Ensure plt.savefig is called if not present in code
    save_fallback = ""
    if "savefig" not in code:
        save_fallback = "\nimport matplotlib.pyplot as plt\nplt.tight_layout()\nplt.savefig('diagram.svg', format='svg', bbox_inches='tight')\n"

    full_code = preamble + code + save_fallback

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            script_file = tmp_path / "generate_diagram.py"
            script_file.write_text(full_code, encoding="utf-8")

            res = subprocess.run(
                [sys.executable, str(script_file)],
                cwd=tmpdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
                text=True,
                encoding="utf-8"
            )

            svg_files = list(tmp_path.glob("*.svg"))
            if svg_files:
                svg_content = svg_files[0].read_text(encoding="utf-8")
                if "<svg" in svg_content:
                    svg_start = svg_content.find("<svg")
                    if svg_start != -1:
                        svg_content = svg_content[svg_start:]
                    return svg_content
            else:
                stderr_msg = (res.stderr or '').strip()[:300]
                print(f"⚠️ Matplotlib SVG execution produced no SVG file (exit {res.returncode}): {stderr_msg}")
    except subprocess.TimeoutExpired:
        print("⚠️ Matplotlib SVG script execution timed out after 30s")
    except Exception as err:
        print(f"⚠️ Matplotlib conversion error: {err}")

    return ""


def convert_diagram_code_to_svg(code: str) -> str:
    """Detect whether diagram code is Python/Matplotlib or Asymptote, and convert to SVG string."""
    if not code or not code.strip():
        return ""

    s = code.strip()
    if any(term in s for term in ("import matplotlib", "plt.", "fig, ax", "patches.", "import numpy")):
        return convert_matplotlib_to_svg(s)
    else:
        return convert_asy_to_svg(s)


def strip_asy_code(questions: list) -> list:
    """Strip asy/asymptote/tikz fields from questions and options."""
    for q in questions:
        if isinstance(q, dict):
            q.pop('asy', None)
            q.pop('asymptote', None)
            q.pop('tikz', None)
            opts = q.get('options')
            if isinstance(opts, list):
                for opt in opts:
                    if isinstance(opt, dict):
                        opt.pop('asy', None)
                        opt.pop('asymptote', None)
                        opt.pop('tikz', None)
    return questions


def _clean_question_object(q: dict) -> dict:
    """Clean all string fields in a question object using clean_latex_to_unicode."""
    eq = dict(q)
    # Strip raw asy fields
    eq.pop('asy', None)
    eq.pop('asymptote', None)
    eq.pop('tikz', None)

    for field in ('question', 'hint', 'explanation', 'inputSentence', 'unbalancedEquation', 'inputReaction'):
        if field in eq and isinstance(eq[field], str):
            eq[field] = clean_latex_to_unicode(eq[field])

    raw_ca = eq.get('correctAnswer') or eq.get('answer') or ''
    if raw_ca and isinstance(raw_ca, str):
        clean_ca = clean_latex_to_unicode(raw_ca)
        eq['correctAnswer'] = clean_ca
        eq['answer'] = clean_ca

    for arr_field in ('blanks', 'columnA', 'columnB', 'correctMatches', 'jumbledWords'):
        if arr_field in eq and isinstance(eq[arr_field], list):
            eq[arr_field] = [clean_latex_to_unicode(str(x)) if isinstance(x, str) else x for x in eq[arr_field]]

    if eq.get('type') == 'match_columns':
        col_a = eq.get('columnA') or []
        col_b = eq.get('columnB') or []
        q_text = eq.get('question', '')

        if (not col_a or not col_b) and '|' in q_text:
            lines = q_text.split('\n')
            table_lines = [l for l in lines if l.strip().startswith('|') and l.strip().endswith('|')]
            non_table = []
            for l in lines:
                if l.strip().startswith('|'):
                    break
                non_table.append(l)
            new_q = '\n'.join(non_table).strip()

            ext_a = []
            ext_b = []
            for l in table_lines:
                cells = [c.strip() for c in l.split('|') if c.strip()]
                if len(cells) >= 2:
                    left, right = cells[0], cells[1]
                    if '---' in left or '---' in right:
                        continue
                    if any(hdr in left for hdr in ('स्तंभ', 'Column', 'शब्द', 'प्रतीक')):
                        continue
                    clean_left = re.sub(r'^\s*(?:\(\d+\)|\d+[\.\)]|\d+\s*[-–])\s*', '', left).strip()
                    if clean_left:
                        ext_a.append(clean_left)
                        ext_b.append(right)
            if ext_a and ext_b:
                print(f"  [match_columns auto-fix] Q '{eq.get('id', '?')}': auto-parsed {len(ext_a)} pairs from markdown table.")
                col_a = ext_a
                col_b = ext_b
                if new_q:
                    eq['question'] = new_q
                eq['columnA'] = col_a
                eq['columnB'] = col_b

        # Clean leading numbers from columnA
        if col_a:
            eq['columnA'] = [re.sub(r'^\s*(?:\(\d+\)|\d+[\.\)]|\d+\s*[-–])\s*', '', str(x)).strip() for x in col_a]

        # Auto-extract correctMatches if missing
        if not eq.get('correctMatches'):
            ca = eq.get('correctAnswer') or eq.get('answer') or ''
            pair_regex = re.compile(r'(?:[(]?(\d+)[)]?)\s*[-–—:=]\s*[(]?([a-zA-Z\u0900-\u097F\u0A00-\u0A7F])[)]?')
            matches = pair_regex.findall(ca)
            if matches:
                mapping = {int(idx): code for idx, code in matches}
                eq['correctMatches'] = [mapping.get(i + 1, '') for i in range(len(eq.get('columnA', [])))]

    if eq.get('type') == 'jumbled':
        ca = eq.get('correctAnswer') or eq.get('answer') or ''
        jw = eq.get('jumbledWords')
        if not isinstance(jw, list):
            jw = []
        if ca:
            ca_words = [re.sub(r'^[^\w]+|[^\w]+$', '', w).lower() for w in ca.split()]
            ca_words = [w for w in ca_words if w]
            ca_counts = Counter(ca_words)

            jw_words = []
            for item in jw:
                for subw in str(item).split():
                    nw = re.sub(r'^[^\w]+|[^\w]+$', '', subw).lower()
                    if nw:
                        jw_words.append(nw)
            jw_counts = Counter(jw_words)

            missing = []
            for w, count in ca_counts.items():
                needed = count - jw_counts.get(w, 0)
                if needed > 0:
                    missing.extend([w] * needed)

            if missing:
                print(f"  [jumbled auto-fix] Q '{eq.get('id', '?')}': missing tokens {missing} in jumbledWords, auto-supplementing.")
                jw = list(jw) + missing
                random.shuffle(jw)
                eq['jumbledWords'] = jw

    if eq.get('type') == 'mcq' and isinstance(eq.get('options'), list):
        clean_opts = []
        for o in eq['options']:
            if isinstance(o, dict):
                co = dict(o)
                co.pop('asy', None)
                co.pop('asymptote', None)
                co.pop('tikz', None)
                if 'text' in co and isinstance(co['text'], str) and not co['text'].startswith('<svg'):
                    co['text'] = clean_latex_to_unicode(co['text'])
                if 'explanation' in co and isinstance(co['explanation'], str):
                    co['explanation'] = clean_latex_to_unicode(co['explanation'])
                clean_opts.append(co)
            elif isinstance(o, str) and not o.startswith('<svg'):
                clean_opts.append(clean_latex_to_unicode(o))
            else:
                clean_opts.append(o)
        eq['options'] = clean_opts

    return eq


def build_payload(
    child_name: str,
    subject: str,
    class_num: str,
    lang: str,
    questions: list,
    passages: dict,
    chapter_ids: list[str] | None,
    chapter_titles: list[str] | None,
    title: str | None,
) -> dict:
    now = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    total_marks = sum(float(q.get('marks', 1)) for q in questions)

    enriched: list[dict] = []
    for q in questions:
        # Preserve any existing svg field before _clean_question_object
        pre_svg = q.get('svg')
        eq = _clean_question_object(q)
        if pre_svg:
            eq['svg'] = pre_svg

        pid = str(eq.get('passageId', '')).strip()
        if pid and pid in passages:
            eq['passage'] = clean_latex_to_unicode(str(passages[pid]))

        # Convert question-level diagram/Asymptote code into SVG string if svg not set
        if 'svg' not in eq or not eq['svg']:
            diag_code = ''
            if isinstance(q.get('diagram'), dict):
                diag_code = str(q['diagram'].get('code') or '').strip()
                if q['diagram'].get('svg'):
                    eq['svg'] = q['diagram']['svg']
            if not eq.get('svg'):
                diagram_code = str(q.get('asy') or q.get('asymptote') or q.get('tikz') or diag_code or '')
                if diagram_code.strip():
                    svg_str = convert_diagram_code_to_svg(diagram_code)
                    if svg_str:
                        eq['svg'] = svg_str
                        if isinstance(eq.get('diagram'), dict):
                            eq['diagram']['svg'] = svg_str

        # Normalise MCQ options
        if eq.get('type') == 'mcq' and isinstance(eq.get('options'), list):
            raw_opts = q.get('options', [])
            flat_opts: list[str] = []
            expl_opts: list[str] = []
            for o in raw_opts:
                if isinstance(o, dict):
                    opt_diag = str(o.get('diagram', {}).get('code') if isinstance(o.get('diagram'), dict) else '')
                    opt_code = str(o.get('asy') or o.get('asymptote') or o.get('tikz') or opt_diag or '')
                    if opt_code.strip():
                        opt_svg = convert_diagram_code_to_svg(opt_code)
                        opt_val = opt_svg if opt_svg else str(o.get('text') or '')
                    else:
                        opt_val = str(o.get('text') or o.get('option') or o.get('value') or '')
                    if not opt_val.startswith("<svg"):
                        opt_val = clean_latex_to_unicode(opt_val)
                    flat_opts.append(opt_val)
                    expl_opts.append(clean_latex_to_unicode(str(o.get('explanation') or '')))
                else:
                    opt_val = str(o)
                    if not opt_val.startswith("<svg"):
                        opt_val = clean_latex_to_unicode(opt_val)
                    flat_opts.append(opt_val)
                    expl_opts.append('')
            eq['options'] = flat_opts
            eq['optionExplanations'] = expl_opts

        enriched.append(eq)

    payload: dict = {
        'childName':      child_name,
        'subject':        subject,
        'classNum':       class_num,
        'lang':           lang,
        'status':         'ready',
        'createdAt':      now,
        'questions':      enriched,
        'totalQuestions': len(enriched),
        'totalMarks':     int(total_marks) if total_marks == int(total_marks) else total_marks,
    }
    if chapter_ids:
        payload['chapterIds'] = chapter_ids
    if chapter_titles:
        payload['chapterTitles'] = chapter_titles
    if title:
        payload['title'] = title
    return payload


def convert_assessment_json_diagrams_to_svg(json_path: Path) -> Path:
    """Pre-process an assessment JSON file to convert all non-blank diagram code
    (Matplotlib Python or Asymptote) in 'diagram' or 'asy' fields to 'svg' strings.
    Saves the converted JSON to <filename>_svg.json alongside the original file, and returns its Path.
    """
    if not json_path.exists():
        sys.exit(f'❌  File not found: {json_path}')

    raw_text = json_path.read_text(encoding='utf-8')
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        sanitized = _sanitize_latex_in_json(raw_text)
        try:
            data = json.loads(sanitized)
        except json.JSONDecodeError as e:
            sys.exit(f'❌  Invalid JSON in {json_path.name}: {e}')

    if isinstance(data, list):
        questions = data
        passages = []
        file_title = None
    elif isinstance(data, dict):
        questions = data.get('questions', [])
        passages = data.get('passages', [])
        file_title = data.get('title')
    else:
        return json_path

    # Collect all targets with non-blank diagram code
    diagram_targets = []
    for q in questions:
        qid = q.get('id', 'question')
        
        diag = q.get('diagram')
        code = ''
        if isinstance(diag, dict):
            code = str(diag.get('code') or '').strip()
        
        asy_code = str(q.get('asy') or q.get('asymptote') or q.get('tikz') or '').strip()
        final_code = code or asy_code
        
        if final_code:
            diagram_targets.append(('question', q, qid, final_code))

        opts = q.get('options')
        if isinstance(opts, list):
            for opt_idx, opt in enumerate(opts):
                if isinstance(opt, dict):
                    opt_diag = opt.get('diagram')
                    opt_code = ''
                    if isinstance(opt_diag, dict):
                        opt_code = str(opt_diag.get('code') or '').strip()
                    opt_asy = str(opt.get('asy') or opt.get('asymptote') or opt.get('tikz') or '').strip()
                    opt_final = opt_code or opt_asy
                    if opt_final:
                        diagram_targets.append(('option', opt, f"{qid} option {opt_idx+1}", opt_final))

    total_targets = len(diagram_targets)
    if total_targets == 0:
        print(f"ℹ️  No non-blank diagram code found in {json_path.name}. Uploading file directly.")
        return json_path

    # Clean text in all questions & passages
    questions = [_clean_question_object(q) for q in questions]
    if isinstance(passages, list):
        for p in passages:
            if isinstance(p, dict) and 'text' in p:
                p['text'] = clean_latex_to_unicode(p['text'])

    print(f"🎨 Found {total_targets} diagram(s) in {json_path.name}. Converting to SVG...")
    converted_count = 0
    for i, (target_type, obj, label, code) in enumerate(diagram_targets, 1):
        print(f"  [{i}/{total_targets}] Converting diagram for {label}...", end=" ", flush=True)
        svg_str = convert_diagram_code_to_svg(code)
        if svg_str and "<svg" in svg_str:
            obj['svg'] = svg_str
            if isinstance(obj.get('diagram'), dict):
                obj['diagram']['svg'] = svg_str
            obj.pop('asy', None)
            obj.pop('asymptote', None)
            obj.pop('tikz', None)
            converted_count += 1
            print(f"✅ Done ({len(svg_str)} chars)")
        else:
            obj.pop('asy', None)
            obj.pop('asymptote', None)
            obj.pop('tikz', None)
            print("❌ Failed (Diagram conversion error)")

    # Output filename: e.g. assessment.json -> assessment_svg.json
    if json_path.name.endswith("_svg.json"):
        out_path = json_path
    else:
        out_name = f"{json_path.stem}_svg{json_path.suffix}"
        out_path = json_path.parent / out_name

    if isinstance(data, dict):
        out_data = {
            "title": file_title,
            "passages": passages,
            "questions": questions
        }
    else:
        out_data = questions

    out_path.write_text(json.dumps(out_data, indent=2, ensure_ascii=False), encoding='utf-8')
    print(f"💾 Saved SVG assessment file: {out_path.name}\n")
    return out_path


convert_assessment_json_asy_to_svg = convert_assessment_json_diagrams_to_svg



# ── Printable PDF generation ───────────────────────────────────────────────────

_TYPE_LABELS: dict[str, str] = {
    'mcq': 'Multiple Choice',
    'short_answer': 'Short Answer',
    'transformation': 'Transformation',
    'fill_blank': 'Fill in the Blank',
    'error_correction': 'Error Correction',
    'jumbled': 'Jumbled Sentence',
    'match_columns': 'Match the Columns',
    'translation': 'Translation',
    'equation_balancing': 'Equation Balancing',
    'reaction_identification': 'Reaction Identification',
}


def _fmt_marks(val: float | int) -> str:
    f = float(val)
    return str(int(f)) if f == int(f) else f'{f:g}'


def _md_to_html(text: str) -> str:
    """Escape HTML and convert lightweight inline Markdown (**bold**, *italic*, `code`, newlines)."""
    import html as html_mod
    if not text:
        return ''
    s = html_mod.escape(str(text), quote=False)
    s = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', s, flags=re.DOTALL)
    s = re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<i>\1</i>', s)
    s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
    s = s.replace('\r\n', '\n').replace('\n\n', '<br/><br/>').replace('\n', '<br/>')
    return s


def _parse_svg_dims(svg_str: str) -> tuple[float, float] | None:
    """Extract intrinsic (width, height) from an SVG's viewBox or width/height attributes."""
    head = svg_str[:600]
    vb = re.search(r'viewBox\s*=\s*["\']\s*[\d.\-]+\s+[\d.\-]+\s+([\d.]+)\s+([\d.]+)\s*["\']', head, re.IGNORECASE)
    if vb:
        w, h = float(vb.group(1)), float(vb.group(2))
        if w > 0 and h > 0:
            return w, h
    wm = re.search(r'\bwidth\s*=\s*["\']\s*([\d.]+)', head, re.IGNORECASE)
    hm = re.search(r'\bheight\s*=\s*["\']\s*([\d.]+)', head, re.IGNORECASE)
    if wm and hm:
        w, h = float(wm.group(1)), float(hm.group(1))
        if w > 0 and h > 0:
            return w, h
    return None


def _register_svg(svg_store: dict[str, tuple[bytes, float, float]], svg_str: str, key: str, max_w: float = 280.0, max_h: float = 185.0) -> tuple[str, float, float] | None:
    """Prepare an SVG for vector PDF placement, scaled proportionally to fit (max_w, max_h) pt."""
    s = (svg_str or '').strip()
    idx = s.find('<svg')
    if idx == -1:
        return None
    s = s[idx:]
    end_tag = s.find('>')
    if end_tag == -1:
        return None

    open_tag = s[:end_tag + 1]
    rest = s[end_tag + 1:]

    if 'xmlns=' not in open_tag:
        open_tag = open_tag.replace('<svg', '<svg xmlns="http://www.w3.org/2000/svg"', 1)

    dims = _parse_svg_dims(open_tag)
    w, h = dims if dims else (240.0, 160.0)
    if 'viewBox' not in open_tag and 'viewbox' not in open_tag:
        open_tag = open_tag[:-1] + f' viewBox="0 0 {w:g} {h:g}">'

    tw, th = _fit_svg_box(w, h, max_w, max_h)
    svg_store[key] = ((open_tag + rest).encode('utf-8'), tw, th)
    return key, tw, th


def _fit_svg_box(w: float, h: float, max_w: float, max_h: float) -> tuple[float, float]:
    """Scale (w, h) proportionally to fill within (max_w, max_h)."""
    scale = min(max_w / w, max_h / h)
    return w * scale, h * scale


def _render_answer_lines(marks: float | int) -> str:
    """Render blank ruled lines for written answers, scaled by marks."""
    m = float(marks or 1)
    count = 2 if m <= 1 else (3 if m <= 2 else (4 if m <= 3 else 5))
    line_html = '<div class="answer-line"></div>'
    return f'<div class="answer-lines">{line_html * count}</div>'


def _render_mcq_options(opts: list, q_idx: int, svg_store: dict[str, tuple[bytes, float, float]]) -> str:
    """Render MCQ options using 1, 2, 3, or 4 lines depending on option content size."""
    if not opts:
        return ''

    items: list[tuple[str, str, int, bool]] = []
    for j, opt in enumerate(opts):
        letter = chr(65 + j)
        opt_str = str(opt)
        if opt_str.lstrip().startswith('<svg'):
            reg = _register_svg(svg_store, opt_str, f'diag_opt_{q_idx}_{j}', max_w=185.0, max_h=115.0)
            if reg:
                diag_id, tw, th = reg
                cell_html = (
                    f'<table style="border-collapse:collapse; margin-top:2pt;"><tr>'
                    f'<td id="{diag_id}" style="width:{tw:.1f}pt; height:{th:.1f}pt; padding:0;">&nbsp;</td>'
                    f'</tr></table>'
                )
            else:
                cell_html = '[Diagram]'
            items.append((letter, cell_html, 36, True))
        else:
            plain = re.sub(r'\*\*|\*|`|__|_', '', opt_str).strip()
            plain_len = 999 if '\n' in plain else len(plain)
            items.append((letter, _md_to_html(opt_str), plain_len, False))

    any_svg = any(it[3] for it in items)
    max_len = max(it[2] for it in items)
    total_cost = sum(it[2] + 9 for it in items)

    # Choose row grouping: 1 line (4 cols), 2 lines (2x2), or adaptive 3/4 lines
    rows: list[list[tuple[str, str, int, bool]]] = []
    if len(items) <= 4 and not any_svg and max_len <= 13 and total_cost <= 84:
        rows = [items]
    elif len(items) <= 4 and max_len <= 34:
        rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    else:
        cur_row: list[tuple[str, str, int, bool]] = []
        for it in items:
            if cur_row and (len(cur_row) >= 2 or (cur_row[0][2] + 10) + (it[2] + 10) > 84):
                rows.append(cur_row)
                cur_row = [it]
            else:
                cur_row.append(it)
        if cur_row:
            rows.append(cur_row)

    out: list[str] = []
    for row in rows:
        col_w = f'{100 // len(row)}%'
        out.append('<table class="mcq-table"><tr>')
        for letter, cell_html, _, is_svg in row:
            lbl = f'<b>&#9675;&nbsp;({letter})</b> '
            content = f'<br/>{cell_html}' if is_svg else cell_html
            out.append(f'<td style="width:{col_w};">{lbl}{content}</td>')
        out.append('</tr></table>')
    return '\n'.join(out)


def _format_answer_for_key(q: dict) -> str:
    """Extract a readable answer string for the printable Answer Key."""
    qtype = str(q.get('type', '')).strip().lower()
    if qtype == 'mcq':
        opts = q.get('options') or []
        ci = q.get('correctIndex')
        if isinstance(ci, int) and 0 <= ci < len(opts):
            letter = chr(65 + ci)
            opt_val = opts[ci]
            if isinstance(opt_val, str) and opt_val.lstrip().startswith('<svg'):
                return f'Option ({letter}) [Diagram]'
            return f'({letter}) {opt_val}'
    if qtype == 'fill_blank':
        blanks = q.get('blanks') or []
        if blanks:
            return ' | '.join(str(b) for b in blanks)
    if qtype == 'match_columns':
        col_a = q.get('columnA') or []
        matches = q.get('correctMatches') or []
        if matches:
            pairs = [f'{i + 1} → {m}' for i, m in enumerate(matches) if m]
            if pairs:
                return ', '.join(pairs)
        if col_a and q.get('correctAnswer'):
            return str(q['correctAnswer'])
    return str(q.get('correctAnswer') or q.get('answer') or '—')


def generate_printable_pdf(
    payload: dict,
    output_path: Path,
    include_answers: bool = True,
) -> Path:
    """Render an assessment payload to a clean, printable A4 PDF using PyMuPDF Story."""
    import fitz

    arch = fitz.Archive()
    fonts_dir = Path(r'C:\Windows\Fonts')
    font_css = []
    if (fonts_dir / 'segoeui.ttf').exists():
        arch.add((fonts_dir / 'segoeui.ttf').read_bytes(), 'segoeui.ttf')
        font_css.append('@font-face { font-family: "AppFont"; src: url("segoeui.ttf"); font-weight: normal; }')
    if (fonts_dir / 'segoeuib.ttf').exists():
        arch.add((fonts_dir / 'segoeuib.ttf').read_bytes(), 'segoeuib.ttf')
        font_css.append('@font-face { font-family: "AppFont"; src: url("segoeuib.ttf"); font-weight: bold; }')

    # Only include Nirmala (Indic) when needed, as its taller line metrics shift mixed inline baselines in MuPDF
    needs_indic = payload.get('lang') in ('hi', 'pa') or bool(
        re.search(r'[\u0900-\u097F\u0A00-\u0A7F]', json.dumps(payload, ensure_ascii=False))
    )
    font_stack = '"AppFont", sans-serif'
    if needs_indic:
        if (fonts_dir / 'Nirmala.ttf').exists():
            arch.add((fonts_dir / 'Nirmala.ttf').read_bytes(), 'Nirmala.ttf')
            font_css.append('@font-face { font-family: "IndicFont"; src: url("Nirmala.ttf"); font-weight: normal; }')
        if (fonts_dir / 'NirmalaB.ttf').exists():
            arch.add((fonts_dir / 'NirmalaB.ttf').read_bytes(), 'NirmalaB.ttf')
            font_css.append('@font-face { font-family: "IndicFont"; src: url("NirmalaB.ttf"); font-weight: bold; }')
        font_stack = '"AppFont", "IndicFont", sans-serif'

    title = payload.get('title') or f"{payload.get('subject') or 'Assessment'} Worksheet"
    subject = payload.get('subject') or ''
    class_num = payload.get('classNum') or ''
    child_name = payload.get('childName') or ''
    total_q = payload.get('totalQuestions', len(payload.get('questions', [])))
    total_marks = payload.get('totalMarks', 0)
    chapter_titles = payload.get('chapterTitles') or []

    meta_parts = []
    if subject:
        meta_parts.append(f'Subject: <b>{_md_to_html(subject)}</b>')
    if class_num:
        meta_parts.append(f'Class: <b>{_md_to_html(class_num)}</b>')
    meta_parts.append(f'Questions: <b>{total_q}</b>')
    meta_parts.append(f'Total Marks: <b>{_fmt_marks(total_marks)}</b>')
    meta_line = ' &nbsp;|&nbsp; '.join(meta_parts)

    student_line = (
        f'Name: <b>{_md_to_html(child_name)}</b>'
        if child_name
        else 'Name: ____________________________'
    )

    parts: list[str] = [
        '<html><head><style>',
        '\n'.join(font_css),
        f'body {{ font-family: {font_stack}; font-size: 11.5pt; color: #111827; }}',
        '''
        code { font-family: monospace; background: #f3f4f6; padding: 1pt 3pt; }
        .header-box { border-bottom: 1.5pt solid #1e293b; padding-bottom: 8pt; margin-bottom: 12pt; }
        .doc-title { font-size: 17pt; font-weight: bold; color: #0f172a; margin: 0 0 3pt 0; }
        .doc-chapters { font-size: 10pt; color: #475569; margin: 0 0 4pt 0; }
        .doc-meta { font-size: 10.5pt; color: #334155; margin: 0 0 6pt 0; }
        .student-row { width: 100%; border-collapse: collapse; font-size: 10.5pt; margin-top: 4pt; }
        .student-row td { padding: 2pt 0; }
        .passage-box {
            border-left: 3pt solid #3b82f6; border-top: 0.5pt solid #cbd5e1;
            border-right: 0.5pt solid #cbd5e1; border-bottom: 0.5pt solid #cbd5e1;
            padding: 7pt 9pt; margin: 8pt 0; font-size: 10.5pt; color: #1e293b;
        }
        .passage-ref { font-size: 9.5pt; color: #475569; font-style: italic; margin: 2pt 0 4pt 0; }
        .q-wrap { width: 100%; border-collapse: collapse; margin-bottom: 4pt; }
        .q-block {
            border-bottom: 0.5pt solid #e2e8f0;
            padding: 6pt 0 7pt 0;
        }
        .q-header { width: 100%; border-collapse: collapse; margin-bottom: 4pt; }
        .q-header td { vertical-align: baseline; line-height: 1.55; }
        .q-num-cell { font-weight: bold; font-size: 11.5pt; color: #0f172a; white-space: nowrap; width: 32pt; padding-right: 4pt; }
        .q-main { font-size: 11.5pt; padding-right: 10pt; }
        .q-num { font-weight: bold; font-size: 11.5pt; color: #0f172a; }
        .q-marks { text-align: right; font-weight: bold; font-size: 10pt; color: #334155; white-space: nowrap; width: 62pt; }
        .q-text { margin: 2pt 0 6pt 0; font-size: 11.5pt; line-height: 1.55; }
        .q-sub { margin: 5pt 0 5pt 0; font-size: 11.5pt; line-height: 1.55; }
        .callout-box {
            border: 0.75pt solid #cbd5e1;
            padding: 5pt 8pt; margin: 4pt 0 6pt 0; font-size: 10.5pt;
        }
        .callout-label { font-size: 9pt; font-weight: bold; color: #475569; text-transform: uppercase; margin-bottom: 2pt; }
        .diag-wrap { text-align: center; margin: 6pt 0; }
        .mcq-table { width: 98%; border-collapse: collapse; margin: 1pt 0 1pt 8pt; }
        .mcq-table td { padding: 2pt 6pt 2pt 0; }
        .mcq-opt-lbl { font-weight: bold; color: #334155; white-space: nowrap; }
        .jumbled-bank { margin: 5pt 0 6pt 0; }
        .jumbled-table { border-collapse: collapse; }
        .jumbled-cell {
            border: 0.75pt solid #94a3b8;
            padding: 3pt 8pt;
            font-size: 10.5pt;
            white-space: nowrap;
        }
        .jumbled-gap { width: 5pt; }
        .match-table { width: 96%; border-collapse: collapse; margin: 5pt 0 6pt 8pt; font-size: 10.5pt; }
        .match-table th { text-align: left; border-bottom: 0.75pt solid #94a3b8; padding: 3pt 6pt; background: #f1f5f9; font-size: 10pt; }
        .match-table td { border-bottom: 0.5pt solid #e2e8f0; padding: 3.5pt 6pt; vertical-align: top; }
        .match-ans-row { font-size: 10.5pt; margin: 4pt 0 2pt 8pt; color: #334155; }
        .answer-lines { margin: 6pt 0 2pt 0; }
        .answer-line { border-bottom: 0.6pt dashed #94a3b8; height: 20pt; margin-bottom: 2pt; }
        .ak-section { page-break-before: always; }
        .ak-title { font-size: 16pt; font-weight: bold; color: #0f172a; border-bottom: 1.5pt solid #1e293b; padding-bottom: 4pt; margin-bottom: 10pt; }
        .ak-item { border-bottom: 0.5pt solid #e2e8f0; padding: 5pt 0; page-break-inside: avoid; font-size: 10.5pt; }
        .ak-ans { font-weight: bold; color: #0f172a; }
        .ak-exp { color: #475569; font-size: 10pt; margin-top: 2pt; }
        ''',
        '</style></head><body>',
        '<div class="header-box">',
        f'<div class="doc-title">{_md_to_html(title)}</div>',
    ]

    if chapter_titles:
        parts.append(f'<div class="doc-chapters">Chapters: {_md_to_html(", ".join(chapter_titles))}</div>')

    parts.extend([
        f'<div class="doc-meta">{meta_line}</div>',
        '<table class="student-row"><tr>',
        f'<td>{student_line}</td>',
        '<td style="text-align:right;">Date: _______________ &nbsp;&nbsp; Score: ______ / '
        f'{_fmt_marks(total_marks)}</td>',
        '</tr></table>',
        '</div>',
    ])

    seen_passages: dict[str, int] = {}
    svg_store: dict[str, tuple[bytes, float, float]] = {}
    questions = payload.get('questions', [])

    for idx, q in enumerate(questions):
        qnum = idx + 1
        qtype = str(q.get('type', '')).strip().lower()
        type_label = _TYPE_LABELS.get(qtype, qtype)
        marks = q.get('marks', 1)

        # Render shared passage once when first referenced by passageId
        pid = str(q.get('passageId') or '').strip()
        passage_text = str(q.get('passage') or '').strip()
        passage_html = ''
        if passage_text:
            if pid:
                if pid not in seen_passages:
                    seen_passages[pid] = len(seen_passages) + 1
                    passage_html = f'<div class="passage-box"><b>Passage {seen_passages[pid]}:</b><br/>{_md_to_html(passage_text)}</div>'
                else:
                    passage_html = f'<div class="passage-ref">(Refer to Passage {seen_passages[pid]} above)</div>'
            else:
                passage_html = f'<div class="passage-box">{_md_to_html(passage_text)}</div>'

        if passage_html and pid and seen_passages.get(pid) and '<div class="passage-box">' in passage_html:
            parts.append(passage_html)
            passage_html = ''

        q_raw = str(q.get('question', '') or '')
        q_first, q_rest = (q_raw.split('\n', 1) if '\n' in q_raw else (q_raw, ''))

        parts.append('<table class="q-wrap"><tr><td class="q-block">')
        parts.append(
            '<table class="q-header"><tr>'
            f'<td class="q-num-cell">Q{qnum}.</td>'
            f'<td class="q-main">{_md_to_html(q_first)}</td>'
            f'<td class="q-marks">[{_fmt_marks(marks)} mark{"s" if float(marks) != 1 else ""}]</td>'
            '</tr></table>'
        )

        if passage_html:
            parts.append(passage_html)

        if q_rest.strip():
            parts.append(f'<div class="q-sub">{_md_to_html(q_rest.strip())}</div>')

        if q.get('inputSentence'):
            parts.append(
                '<div class="callout-box"><div class="callout-label">Sentence</div>'
                f'{_md_to_html(q["inputSentence"])}</div>'
            )

        if q.get('inputReaction'):
            parts.append(
                '<div class="callout-box"><div class="callout-label">Chemical Reaction</div>'
                f'{_md_to_html(q["inputReaction"])}</div>'
            )

        if q.get('unbalancedEquation'):
            parts.append(
                '<div class="callout-box"><div class="callout-label">Unbalanced Equation</div>'
                f'{_md_to_html(q["unbalancedEquation"])}</div>'
            )

        if q.get('svg') and str(q['svg']).strip():
            reg = _register_svg(svg_store, str(q['svg']), f'diag_q_{idx}', max_w=360.0, max_h=230.0)
            if reg:
                diag_id, tw, th = reg
                parts.append(
                    f'<table style="width:100%; border-collapse:collapse; margin:4pt 0;"><tr>'
                    f'<td id="{diag_id}" style="height:{th:.1f}pt; padding:0;">&nbsp;</td>'
                    f'</tr></table>'
                )

        # Type-specific body
        if qtype == 'mcq':
            opts = q.get('options') or []
            parts.append(_render_mcq_options(opts, idx, svg_store))

        elif qtype == 'jumbled':
            words = q.get('jumbledWords') or []
            if words:
                # Use table cells because MuPDF Story ignores border/padding on inline <span>
                row_cells = '<td class="jumbled-gap"></td>'.join(
                    f'<td class="jumbled-cell">{_md_to_html(str(w))}</td>' for w in words
                )
                parts.append(f'<div class="jumbled-bank"><table class="jumbled-table"><tr>{row_cells}</tr></table></div>')
            parts.append(_render_answer_lines(marks))

        elif qtype == 'match_columns':
            col_a = q.get('columnA') or []
            col_b = q.get('columnB') or []
            rows = max(len(col_a), len(col_b))
            parts.append('<table class="match-table"><tr><th>Column A</th><th>Column B</th></tr>')
            for r in range(rows):
                a_txt = f'<b>{r + 1}.</b> {_md_to_html(str(col_a[r]))}' if r < len(col_a) else ''
                b_lbl = chr(97 + r)
                b_txt = f'<b>({b_lbl})</b> {_md_to_html(str(col_b[r]))}' if r < len(col_b) else ''
                parts.append(f'<tr><td>{a_txt}</td><td>{b_txt}</td></tr>')
            parts.append('</table>')
            if col_a:
                slots = ' &nbsp;&nbsp; '.join(f'{r + 1} &#8594; _____' for r in range(len(col_a)))
                parts.append(f'<div class="match-ans-row"><b>Matches:</b> &nbsp;{slots}</div>')

        elif qtype == 'fill_blank':
            q_txt = str(q.get('question') or '')
            if '___' not in q_txt:
                blanks = q.get('blanks') or [1]
                slots = ' &nbsp;&nbsp; '.join(f'({b_i + 1}) ______________' for b_i in range(len(blanks)))
                parts.append(f'<div class="match-ans-row">{slots}</div>')

        else:
            parts.append(_render_answer_lines(marks))

        parts.append('</td></tr></table>')

    # Answer Key & Explanations on a separate page
    if include_answers:
        parts.append('<div class="ak-section">')
        parts.append(f'<div class="ak-title">Answer Key &amp; Explanations — {_md_to_html(title)}</div>')
        for idx, q in enumerate(questions):
            ans_str = _format_answer_for_key(q)
            exp_str = str(q.get('explanation') or '').strip()
            parts.append('<div class="ak-item">')
            parts.append(f'<div><b>Q{idx + 1}.</b> <span class="ak-ans">{_md_to_html(ans_str)}</span></div>')
            if exp_str:
                parts.append(f'<div class="ak-exp">{_md_to_html(exp_str)}</div>')
            parts.append('</div>')
        parts.append('</div>')

    parts.append('</body></html>')
    html_doc = '\n'.join(parts)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    writer = fitz.DocumentWriter(str(output_path))
    story = fitz.Story(html=html_doc, archive=arch)
    mediabox = fitz.paper_rect('a4')
    where = mediabox + (36, 36, -36, -36)

    diag_placements: list[tuple[int, fitz.Rect, str]] = []
    placed_ids: set[str] = set()
    page_num = 0

    def _record_diag(el):
        if el.id and el.id in svg_store and el.id not in placed_ids:
            placed_ids.add(el.id)
            diag_placements.append((page_num, fitz.Rect(el.rect), el.id))

    more = 1
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        if svg_store:
            story.element_positions(_record_diag)
        story.draw(dev, None)
        writer.end_page()
        page_num += 1
    writer.close()
    del writer

    # Stamp vector SVGs onto their reserved placeholder boxes for razor-sharp print quality
    if diag_placements:
        tmp_pdf = output_path.with_suffix('.tmp.pdf')
        doc = fitz.open(str(output_path))
        for pno, rect, diag_id in diag_placements:
            svg_bytes, tw, th = svg_store[diag_id]
            cx = (rect.x0 + rect.x1) / 2
            target = (
                fitz.Rect(cx - tw / 2, rect.y0, cx + tw / 2, rect.y0 + th)
                if diag_id.startswith('diag_q_')
                else fitz.Rect(rect.x0, rect.y0, rect.x0 + tw, rect.y0 + th)
            )
            svg_doc = fitz.open(stream=svg_bytes, filetype='svg')
            vec_pdf = fitz.open('pdf', svg_doc.convert_to_pdf())
            doc[pno].show_pdf_page(target, vec_pdf, 0, keep_proportion=True)
            vec_pdf.close()
            svg_doc.close()
        doc.save(str(tmp_pdf), garbage=4, deflate=True)
        doc.close()
        del doc
        tmp_pdf.replace(output_path)

    return output_path


# ── Firebase upload ────────────────────────────────────────────────────────────

def upload_to_firestore(payload: dict, dry_run: bool) -> str | None:
    import os
    sa_path = os.environ.get('FIREBASE_SERVICE_ACCOUNT', str(SERVICE_ACCOUNT))
    if not Path(sa_path).exists():
        sys.exit(
            f'❌  Service account not found: {sa_path}\n'
            '    Generate one at Firebase Console → Project Settings → Service accounts.'
        )

    import firebase_admin
    from firebase_admin import credentials, firestore as fs_admin

    if not firebase_admin._apps:
        cred = credentials.Certificate(sa_path)
        firebase_admin.initialize_app(cred, {'storageBucket': STORAGE_BUCKET})

    db = fs_admin.client()

    child = payload['childName']
    if dry_run:
        return None

    ref = db.collection('kids').document(child).collection('assessments').add(payload)
    # firebase_admin.add() returns (timestamp, DocumentReference)
    doc_ref = ref[1] if isinstance(ref, tuple) else ref
    return doc_ref.id


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description='Upload a pre-built assessment JSON to Firebase Firestore or generate a printable PDF.',
    )
    parser.add_argument('--child',    default='', help='Child name in Firestore (required for upload; optional for --pdf)')
    parser.add_argument('--subject',  default='', help='Subject name (e.g. "English", "Mathematics")')
    parser.add_argument('--class',    dest='class_num', default='', help='Class number (e.g. "7")')
    parser.add_argument('--file',     required=True, help='Path to assessment JSON (relative to repo root or absolute)')
    parser.add_argument('--chapter-ids',    nargs='+', metavar='ID',    default=None, help='Optional chapter IDs')
    parser.add_argument('--chapter-titles', nargs='+', metavar='TITLE', default=None, help='Optional chapter titles')
    parser.add_argument('--title',           default=None, help='Optional assessment title (e.g. "Ch4 Revision")')
    parser.add_argument('--pdf',      action='store_true', help='Generate a printable A4 PDF instead of uploading to Firestore')
    parser.add_argument('-o', '--output', default=None, help='Output PDF path (implies --pdf; defaults to <input_stem>.pdf)')
    parser.add_argument('--no-answers', action='store_true', help='Omit the Answer Key section when generating a PDF')
    parser.add_argument('--dry-run',  action='store_true', help='Validate only — no writes')
    args = parser.parse_args()

    is_pdf = args.pdf or bool(args.output)
    if not is_pdf:
        missing = [flag for flag, val in (('--child', args.child), ('--subject', args.subject), ('--class', args.class_num)) if not val.strip()]
        if missing:
            parser.error(f'the following arguments are required when uploading to Firestore: {", ".join(missing)}')

    if args.dry_run:
        print('🔍  DRY RUN — nothing will be written.\n')

    # Resolve file path
    orig_json_path = Path(args.file)
    if not orig_json_path.is_absolute():
        candidate = _REPO_ROOT / orig_json_path
        if candidate.exists():
            orig_json_path = candidate

    # First, convert asy code in input JSON to SVG and save as <filename>_svg.json
    json_path = convert_assessment_json_asy_to_svg(orig_json_path)

    questions, passages, file_title = _load_and_validate(json_path)

    child_name = args.child.strip()
    subject    = args.subject.strip()
    class_num  = args.class_num.strip()
    lang       = _lang_for_subject(subject) if subject else 'en'
    total_marks = sum(float(q.get('marks', 1)) for q in questions)
    title = args.title or file_title or None

    print(f'📝  Assessment details')
    if child_name:
        print(f'    Child   : {child_name}')
    if subject or class_num:
        print(f'    Subject : {subject or "-"} | Class {class_num or "-"} | Lang {lang}')
    print(f'    File    : {json_path.name}')
    print(f'    Questions: {len(questions)} | Total marks: {total_marks:.0f}')
    if title:
        print(f'    Title   : {title}')
    if passages:
        print(f'    Passages : {len(passages)}')
    if args.chapter_ids:
        print(f'    Chapters : {", ".join(args.chapter_ids)}')
    print()

    payload = build_payload(
        child_name=child_name,
        subject=subject,
        class_num=class_num,
        lang=lang,
        questions=questions,
        passages=passages,
        chapter_ids=args.chapter_ids,
        chapter_titles=args.chapter_titles,
        title=title,
    )

    print('✅  Validation passed.')

    if args.dry_run:
        print()
        print('📋  Payload preview (first question):')
        preview = dict(payload)
        preview['questions'] = payload['questions'][:1]
        print(json.dumps(preview, indent=2, ensure_ascii=False))
        print()
        print('🔍  Dry run complete — no data written.')
        return

    if is_pdf:
        if args.output:
            pdf_path = Path(args.output)
            if not pdf_path.is_absolute():
                pdf_path = _REPO_ROOT / pdf_path
        else:
            stem = orig_json_path.stem[:-4] if orig_json_path.stem.endswith('_svg') else orig_json_path.stem
            pdf_path = orig_json_path.parent / f'{stem}.pdf'

        print(f'📄  Generating printable PDF ({pdf_path.name})…')
        generate_printable_pdf(payload, pdf_path, include_answers=not args.no_answers)
        print()
        print('✅  Done!')
        print(f'   PDF      : {pdf_path}')
        print(f'   Answers  : {"omitted" if args.no_answers else "included (separate section at end)"}')
        return

    print('☁️   Uploading to Firestore…')
    doc_id = upload_to_firestore(payload, dry_run=False)
    print()
    print('✅  Done!')
    print(f'   Firestore: kids/{child_name}/assessments/{doc_id}')
    print(f'   Status   : ready  (child can start the quiz immediately)')


if __name__ == '__main__':
    main()
