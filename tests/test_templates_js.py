import glob
import os
import re
import shutil
import subprocess


def _strip_jinja(js: str) -> str:
    # Replace Jinja expressions like {{ ... | tojson }} with valid JS placeholders
    js = re.sub(r'\{\{[^}]*\}\}', 'null', js)
    js = re.sub(r'\{%[^%]*%\}', '', js)
    return js


def test_all_template_inline_scripts_have_valid_syntax():
    template_files = sorted(glob.glob(os.path.join(os.path.dirname(__file__), '..', 'templates', '*.html')))
    assert len(template_files) >= 10
    node = shutil.which('node')

    for path in template_files:
        with open(path, 'r', encoding='utf-8') as f:
            html = f.read()

        # Skip external src scripts; validate inline <script> blocks
        scripts = re.findall(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', html, flags=re.DOTALL | re.IGNORECASE)
        for idx, raw_js in enumerate(scripts):
            cleaned = _strip_jinja(raw_js)
            if not cleaned.strip():
                continue
            if node:
                proc = subprocess.run([node, '--check'], input=cleaned, text=True, capture_output=True)
                assert proc.returncode == 0, f"JS syntax error in {os.path.basename(path)} script #{idx}: {proc.stderr}"
            else:
                # Fallback structural brace/paren sanity check if node isn't installed
                assert cleaned.count('{') == cleaned.count('}'), f"Unbalanced braces in {path} #{idx}"
                assert cleaned.count('(') == cleaned.count(')'), f"Unbalanced parens in {path} #{idx}"
