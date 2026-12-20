"""Build and validate the static public site (Python standard library + Chromium/Poppler)."""
import hashlib
import html
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PRIVATE = Path.home() / 'cameron-site-private'
PDF = 'Cameron-Todd-Fox-Resume.pdf'
PUBLIC_FILES = (
    'index.html', 'site.js', 'theme.js', 'enhancements.js', PDF,
    'apple-touch-icon.png', 'favicon.svg', 'og.png', 'robots.txt', 'sitemap.xml',
)
SOURCE_FILES = {'resume': 'resume-dec2026.txt', 'portfolio': 'portfolio.txt'}
ALLOWED_EMAILS = {'cameron@teamfox.cloud'}
PHONE_RE = re.compile(r'(?<!\w)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\w)')
EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
def private_terms(private=PRIVATE):
    """Internal names that must never be published; the list itself is private."""
    path = Path(private) / 'forbidden-terms.txt'
    try:
        terms = [t.strip().lower() for t in path.read_text().splitlines() if t.strip()]
    except OSError as exc:
        raise ValueError('private forbidden-terms list missing; refusing to build or validate') from exc
    if not terms:
        raise ValueError('private forbidden-terms list is empty')
    return terms


def find_private_term(low, private=PRIVATE):
    return next((t for t in private_terms(private) if re.search(r'(?<![a-z0-9])' + re.escape(t) + r'(?![a-z0-9])', low)), None)
RESUME_REQUIRED = (
    'cut support outreach 80% year over year',
    'Accessibility & Discrimination Investigator',
    'Executive Community Relations Senior Specialist',
    'approved an AI-proposed evaluation',
    'Results are pending',
    'Global Strategy and Transformation Program Specialist',
    'Global Recognition Program Specialist',
    'Communications & Content Specialist',
    'Global Content Project Manager',
    'Content Coordinator',
    'AppleCare Advisor',
    '54 testers (35 applicants, 19 managers)',
    '6 postings drew 29 applications',
    'about 3,500 automated tests',
    '200 real examples',
    'about 6,000 support specialists',
    'three global recognition programs',
    '14 certified agents as of December 2026',
    'December 1, 2026',
    'full launch January 2027',
)
PORTFOLIO_REQUIRED = (
    'Recruited 10–15 people managers for 1-week usability testing',
    '17 tracked iterations',
    '4.1 / 5.0 overall user satisfaction score from UAT',
)
PUBLIC_REQUIRED = (
    'cut support outreach 80% year over year',
    'accessibility & discrimination investigator',
    'executive community relations senior specialist',
    'approved an ai-proposed evaluation',
    'results of the evaluation are pending',
    'recruited 10–15 managers for one week of usability testing',
    'global strategy and transformation program specialist',
    'global recognition program specialist',
    'communications & content specialist',
    'global content project manager',
    'content coordinator',
    'applecare',
    '54 testers',
    '29 applications',
    '200 real examples',
    'about 6,000 support specialists',
    '14 certified ai agents',
    '17 iterations',
    '4.1 out of 5',
)
FORBIDDEN_PUBLIC = (
    'managers participated',
    'managers completed',
    'usability testing was completed',
    'after a manager test',
    'results are available',
)


def _norm(text):
    return re.sub(r'\s+', ' ', text.replace('\xa0', ' ')).strip()


def _pdf_copy(text):
    return re.sub(r'[\s●·]', '', text).casefold()  # PDF headings use uppercase


def _read_content(root):
    content = json.loads((Path(root) / 'content.json').read_text())
    if not isinstance(content.get('cases'), list) or len(content['cases']) != 4:
        raise ValueError('content.json must contain four cases')
    if not isinstance(content.get('roles'), list) or len(content['roles']) != 6:
        raise ValueError('content.json must contain six roles')
    return content


def _public_strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for item in value for s in _public_strings(item)]
    if isinstance(value, dict):
        return [s for key, item in value.items() if key not in ('sources', 'art', 'color') for s in _public_strings(item)]
    return []


def check_private_text(text, label):
    if PHONE_RE.search(text) or re.search(r'(?<!\d)\d{3}-\d{4}(?!\d)', text):
        raise ValueError(f'{label}: private phone-like contact data')
    for email in EMAIL_RE.findall(text):
        if email.lower() not in ALLOWED_EMAILS:
            raise ValueError(f'{label}: unexpected email/contact data')
    low = text.lower()
    if find_private_term(low):
        raise ValueError(f'{label}: private codename')


def load_sources(private, content):
    private = Path(private)
    sources = {}
    for name, filename in SOURCE_FILES.items():
        path = private / filename
        if not path.is_file() or path.is_symlink():
            raise ValueError(f'missing private source snapshot: {filename}')
        raw = path.read_bytes()
        pinned = content.get('sources', {}).get(name, {}).get('sha256')
        if not pinned or hashlib.sha256(raw).hexdigest() != pinned:
            raise ValueError(f'pinned source fingerprint drift: {filename}')
        try:
            sources[name] = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ValueError(f'unreadable source snapshot: {filename}') from exc
    return sources


def validate_content_sources(content, sources):
    check_private_text(json.dumps(content, ensure_ascii=False), 'content.json')
    resume, portfolio = _norm(sources['resume']), _norm(sources['portfolio'])
    for phrase in RESUME_REQUIRED:
        if phrase not in resume:
            raise ValueError(f'pinned resume missing expected claim: {phrase}')
    for phrase in PORTFOLIO_REQUIRED:
        if phrase not in portfolio:
            raise ValueError(f'pinned portfolio missing expected claim: {phrase}')
    public = _norm(' '.join(_public_strings(content))).lower()
    for phrase in PUBLIC_REQUIRED:
        if phrase not in public:
            raise ValueError(f'public copy missing required reviewed claim: {phrase}')
    for phrase in FORBIDDEN_PUBLIC:
        if phrase in public:
            raise ValueError(f'public copy has disallowed stage/participation wording: {phrase}')
    # The reviewed HTML digest below binds each metric to its full claim and role.
    # Looking up bare numbers in unrelated paragraphs cannot establish provenance.


def _esc(value):
    return html.escape(str(value), quote=True)


def _jsonld(content):
    meta = content['meta']
    return json.dumps({
        '@context': 'https://schema.org',
        '@type': 'Person',
        'name': meta['name'],
        'jobTitle': meta['job_title'],
        'worksFor': {'@type': 'Organization', 'name': meta['employer']},
        'address': {
            '@type': 'PostalAddress', 'addressLocality': meta['locality'],
            'addressRegion': meta['region'], 'addressCountry': meta['country'],
        },
        'email': 'mailto:' + meta['email'],
        'url': meta['site'] + '/',
        'alumniOf': {'@type': 'CollegeOrUniversity', 'name': meta['alma_mater']},
        'sameAs': [meta['linkedin_url'], meta['github_url']],
    }, ensure_ascii=False)


def _cases_html(content):
    out = []
    for index, case in enumerate(content['cases']):
        if not re.fullmatch(r'#[0-9a-fA-F]{6}', case['color']):
            raise ValueError('case colour must be a hex colour')
        if re.search(r'(?i)<script|on\w+\s*=', case['art']):
            raise ValueError('case illustration markup is unsafe')
        opened = ' open' if index == 0 else ''
        out.append(
            f'<details{opened}><summary><svg aria-hidden="true" class="thumb" viewBox="0 0 160 100" fill="none">'
            f'<rect width="160" height="100" fill="{case["color"]}"/>{case["art"]}</svg><span>'
            f'<small>{_esc(case["type"])}</small><h3 class="title">{_esc(case["title"])}</h3>'
            f'<span class="desc">{_esc(case["desc"])}</span></span></summary><div class="story">'
            f'<p><b>The problem.</b> {_esc(case["problem"])}</p>'
            f'<p><b>My role.</b> {_esc(case["role"])}</p>'
            f'<p><b>Outcome.</b> {_esc(case["outcome"])}</p></div></details>'
        )
    work = content['work']
    out.append(
        f'<p class="indie">{_esc(work["indie_prefix"])} <a href="{_esc(work["indie_url"])}">'
        f'{_esc(work["indie_link_text"])} <svg class="ico" viewBox="0 0 24 24" aria-hidden="true">'
        f'<path d="M7 17 17 7M8 7h9v9"/></svg></a></p>'
    )
    return ''.join(out)


def _roles_html(content):
    return ''.join(
        f'<li><time>{_esc(role["time"])}</time><div><h3>{_esc(role["org"])}</h3>'
        f'<p>{_esc(role["description"])}</p></div></li>'
        for role in content['roles']
    )


def render_index(content, root):
    meta, hero, work = content['meta'], content['hero'], content['work']
    ids = ['work', 'experience', 'approach', 'about', 'contact']
    if len(content['nav']) != len(ids):
        raise ValueError('navigation labels do not match sections')
    nav = ''.join(f'<a href="#{id}">{_esc(label)}</a>' for id, label in zip(ids, content['nav']))
    approach = ''.join(
        f'<h3>{_esc(item["heading"])}</h3><p>{_esc(item["body"])}</p>'
        for item in content['approach']['items']
    )
    about = ''.join(f'<p>{_esc(p)}</p>' for p in content['about']['paragraphs'])
    footer = content['footer']
    replacements = {
        'SITE': _esc(meta['site']),
        'DESC': _esc(meta['description']),
        'TITLE': _esc(meta['title']),
        'JSONLD': _jsonld(content).replace('</', '<\\/'),
        'BRAND': _esc(f'{hero["first"]} {hero["last"]}'),
        'NAV': nav,
        'FIRST': _esc(hero['first']),
        'LAST': _esc(hero['last']),
        'ROLE': _esc(hero['role']),
        'HERO_META': _esc(hero['meta']),
        'INTRO': _esc(hero['intro']),
        'EXPLORE': _esc(hero['explore']),
        'PDF': _esc(meta['pdf']),
        'RESUME_LABEL': _esc(hero['resume_label']),
        'WORK_HEADING': _esc(work['heading']),
        'WORK_KICKER': _esc(work['kicker']),
        'CASES': _cases_html(content),
        'EXPERIENCE_HEADING': _esc(content['experience']['heading']),
        'ROLES': _roles_html(content),
        'APPROACH_HEADING': _esc(content['approach']['heading']),
        'APPROACH_BODY': approach,
        'ABOUT_HEADING': _esc(content['about']['heading']),
        'ABOUT_BODY': about,
        'CONTACT_HEADING': _esc(footer['heading']),
        'EMAIL': _esc(meta['email']),
        'LINKEDIN_URL': _esc(meta['linkedin_url']),
        'LINKEDIN_LABEL': _esc(footer['linkedin_label']),
        'GITHUB_URL': _esc(meta['github_url']),
        'GITHUB_LABEL': _esc(footer['github_label']),
        'TOP_LABEL': _esc(footer['top_label']),
    }
    template = (Path(root) / 'templates/index.html').read_text()

    def replace(match):
        key = match.group(1)
        if key not in replacements:
            raise ValueError(f'unknown template placeholder: {key}')
        return replacements[key]

    rendered = re.sub(r'\{\{([A-Z0-9_]+)\}\}', replace, template)
    if '{{' in rendered:
        raise ValueError('unresolved template placeholder')
    if hashlib.sha256(rendered.encode()).hexdigest() != '0e5da7509f8ee626dd1f5c3419c20e193ead230f2dc452f96619cd58c6a22371':
        raise ValueError('Rendered page changed; review copy and metadata before updating pin')
    return rendered


def _resume_contact(content):
    meta = content['meta']
    site_display = meta['site'].removeprefix('https://').removeprefix('http://').rstrip('/')
    linkedin_display = meta['linkedin_url'].removeprefix('https://').removeprefix('www.').rstrip('/')
    github_display = meta['github_url'].removeprefix('https://').removeprefix('www.').rstrip('/')
    city = f'{meta["locality"]}, {meta["region"]}'
    return (
        f'{city} · <a href="mailto:{_esc(meta["email"])}">{_esc(meta["email"])}</a> · '
        f'<a href="{_esc(meta["site"])}/">{_esc(site_display)}</a> · '
        f'<a href="{_esc(meta["linkedin_url"])}">{_esc(linkedin_display)}</a> · '
        f'<a href="{_esc(meta["github_url"])}">{_esc(github_display)}</a>'
    )


def _resume_lines(resume_source):
    lines = resume_source.splitlines()
    if lines and lines[0].startswith('--- TAB'):
        lines = lines[1:]
    if len(lines) < 3 or lines[0].strip() != 'Cameron Todd Fox':
        raise ValueError('pinned resume header changed')
    if not PHONE_RE.search(lines[1]):
        raise ValueError('source contact line changed; re-check before publishing')
    return lines


def expected_pdf_text(resume_source, content=None):
    lines = _resume_lines(resume_source)
    if content is None:
        content = json.loads((ROOT / 'content.json').read_text())
    meta = content['meta']
    site_display = meta['site'].removeprefix('https://').removeprefix('http://').rstrip('/')
    linkedin_display = meta['linkedin_url'].removeprefix('https://').removeprefix('www.').rstrip('/')
    github_display = meta['github_url'].removeprefix('https://').removeprefix('www.').rstrip('/')
    contact = (
        f'{meta["locality"]}, {meta["region"]} · {meta["email"]} · {site_display} · '
        f'{linkedin_display} · {github_display}'
    )
    return '\n'.join([lines[0], contact, *lines[2:]])


def _resume_body(resume_source):
    lines = _resume_lines(resume_source)
    heads = {'Professional Summary', 'Experience', 'Leadership & Volunteering', 'Skills', 'Education', 'Awards'}
    out, in_list = [], False
    for raw in lines[2:]:
        line = raw.strip()
        if not line:
            continue
        escaped = html.escape(line)
        if line.startswith('● '):
            if not in_list:
                out.append('<ul>')
                in_list = True
            body = html.escape(line[2:])
            body = re.sub(r'^([^.:]{3,60}[.:])(\s)', r'<b>\1</b>\2', body)
            out.append(f'<li>{body}</li>')
            continue
        if in_list:
            out.append('</ul>')
            in_list = False
        if line in heads:
            out.append(f'<h2>{escaped}</h2>')
        elif re.search(r'· (19|20)\d\d–(Present|\d{4})$', line):
            org, rest = line.split(' · ', 1)
            out.append(f'<h3><span>{html.escape(org)}</span><span>{html.escape(rest)}</span></h3>')
        elif ' · ' in line and re.search(r'(19|20)\d\d', line):
            role, when = line.rsplit(' · ', 1)
            out.append(f'<h4><span>{html.escape(role.strip())}</span><time>{html.escape(when.strip())}</time></h4>')
        else:
            out.append(f'<p>{escaped}</p>')
    if in_list:
        out.append('</ul>')
    return ''.join(out)


def _chrome_path(chrome=None):
    if chrome:
        path = Path(chrome)
        if not path.is_file():
            raise ValueError('configured Chromium binary is missing')
        return path
    matches = sorted((Path.home() / '.cache/ms-playwright').glob('chromium_headless_shell-*/*/chrome-headless-shell'))
    if not matches:
        raise ValueError('Chromium headless shell not found')
    return matches[0]


def _render_pdf(out_pdf, content, resume_source, root, chrome=None):
    assets = Path(root) / 'assets'
    fonts = (
        ('pdf-serif-400.ttf', 400),
        ('pdf-serif-500.ttf', 500),
        ('pdf-serif-600.ttf', 600),
    )
    faces = ''.join(
        f"@font-face{{font-family:'Source Serif 4';src:url({(assets / name).resolve().as_uri()}) format('truetype');font-weight:{weight}}}"
        for name, weight in fonts
    )
    template = (Path(root) / 'templates/resume.html').read_text()
    doc = (template
           .replace('{{PDF_TITLE}}', html.escape(content['meta']['pdf_title']))
           .replace('{{FONT_FACES}}', faces)
           .replace('{{CONTACT}}', _resume_contact(content))
           .replace('{{BODY}}', _resume_body(resume_source)))
    if '{{' in doc:
        raise ValueError('unresolved resume template placeholder')
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / 'resume.html'
        src.write_text(doc)
        result = subprocess.run(
            [str(_chrome_path(chrome)), '--disable-gpu', '--no-pdf-header-footer',
             f'--print-to-pdf={out_pdf}', src.as_uri()],
            check=False, capture_output=True, timeout=60,
        )
        if result.returncode != 0 or not Path(out_pdf).is_file():
            raise ValueError('Chromium PDF generation failed')


def _robots(content):
    return f'User-agent: *\nAllow: /\nSitemap: {content["meta"]["site"]}/sitemap.xml\n'


def _sitemap(content):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f'<url><loc>{content["meta"]["site"]}/</loc></url></urlset>\n'
    )


def build(out, *, root=ROOT, private=PRIVATE, chrome=None):
    out = Path(out)
    root = Path(root)
    if out.exists():
        raise FileExistsError(f'output directory already exists: {out}')
    content = _read_content(root)
    sources = load_sources(private, content)
    validate_content_sources(content, sources)
    out.mkdir(parents=True)
    try:
        index = render_index(content, root)
        (out / 'index.html').write_text(index)
        shutil.copyfile(root / 'baseline/site.js', out / 'site.js')
        shutil.copyfile(root / 'baseline/theme.js', out / 'theme.js')
        shutil.copyfile(root / 'assets/enhancements.js', out / 'enhancements.js')
        (out / 'robots.txt').write_text(_robots(content))
        (out / 'sitemap.xml').write_text(_sitemap(content))
        for name in ('apple-touch-icon.png', 'favicon.svg', 'og.png'):
            shutil.copyfile(root / 'baseline' / name, out / name)
        _render_pdf(out / PDF, content, sources['resume'], root, chrome=chrome)
        validate(out, root=root, private=private)
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    return out


def _run_tool(cmd):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise ValueError(f'{cmd[0]} failed: {result.stderr.strip()[:120]}')
    return result.stdout


def check_pdf_text(extracted, expected):
    actual_norm, expected_norm = _pdf_copy(extracted), _pdf_copy(expected)
    if actual_norm != expected_norm:
        mismatch = next(
            (i for i, (a, b) in enumerate(zip(actual_norm, expected_norm)) if a != b),
            min(len(actual_norm), len(expected_norm)),
        )
        raise ValueError(
            f'PDF body drift at normalized character {mismatch} '
            f'(extracted {len(actual_norm)}, expected {len(expected_norm)})'
        )


def _validate_pdf(pdf_path, content, resume_source):
    info = _run_tool(['pdfinfo', '-isodates', str(pdf_path)])
    check_private_text(info, 'PDF metadata')
    for pattern, label in (
        (r'^Pages:\s+2$', 'two pages'),
        (r'^Page size:\s+612 x 792 pts \(letter\)$', 'Letter page size'),
        (r'^Title:\s+Cameron Todd Fox — Résumé$', 'title'),
        (r'^JavaScript:\s+no$', 'no JavaScript'),
        (r'^Encrypted:\s+no$', 'not encrypted'),
        (r'^Metadata Stream:\s+no$', 'no metadata stream'),
    ):
        if not re.search(pattern, info, re.M):
            raise ValueError(f'PDF metadata drift: expected {label}')
    urls_text = _run_tool(['pdfinfo', '-url', str(pdf_path)])
    check_private_text(urls_text, 'PDF annotations')
    urls = set(re.findall(r'(?:https?://[^\s]+|mailto:[^\s]+)', urls_text))
    meta = content['meta']
    expected_urls = {
        'mailto:' + meta['email'],
        meta['site'] + '/',
        meta['linkedin_url'],
        meta['github_url'],
    }
    if urls != expected_urls:
        raise ValueError('PDF link annotations drift from explicit mailto, website, LinkedIn and GitHub links')
    fonts = _run_tool(['pdffonts', str(pdf_path)])
    check_private_text(fonts, 'PDF fonts')
    if 'Type 3' in fonts:
        raise ValueError('PDF contains Type 3 fonts')
    rows = [line for line in fonts.splitlines()[2:] if line.strip()]
    if len(rows) != 3:
        raise ValueError('PDF font list drift: expected three Source Serif 4 faces')
    for row in rows:
        if not re.search(r'SourceSerif4-\w+\s+CID TrueType\s+Identity-H\s+yes\s+yes\s+yes', row):
            raise ValueError('PDF fonts are not embedded Source Serif 4 TrueType faces')
    for token in ('Regular', 'Medium', 'SemiBold'):
        if token not in fonts:
            raise ValueError(f'PDF missing Source Serif 4 {token}')
    extracted = _run_tool(['pdftotext', '-layout', str(pdf_path), '-'])
    check_private_text(extracted, 'PDF text')
    check_pdf_text(extracted, expected_pdf_text(resume_source, content))


def _validate_html(html_text, content):
    if html_text.count('<details') != 4 or html_text.count('<details open>') != 1:
        raise ValueError('HTML must contain four native details with the first open')
    roles = re.search(r'<ol class="timeline" id="roles">(.*?)</ol>', html_text, re.S)
    if not roles or roles.group(1).count('<li>') != 6:
        raise ValueError('HTML must contain six static timeline entries')
    if 'site.js' in html_text:
        raise ValueError('new HTML must not load legacy content-writing site.js')
    for match in re.finditer(r'<script([^>]*)>(.*?)</script>', html_text, re.S):
        attrs, body = match.group(1), match.group(2)
        if 'application/ld+json' in attrs:
            if body.strip():
                json.loads(body)
            continue
        src = re.search(r'src="([^"]+)"', attrs)
        if not src or src.group(1) not in {'theme.js', 'enhancements.js'} or body.strip():
            raise ValueError('HTML contains an unexpected or inline content script')
    for anchor in ('#work', '#experience', '#approach', '#about', '#contact'):
        if f'href="{anchor}"' not in html_text:
            raise ValueError(f'HTML missing static navigation link: {anchor}')
    if 'noindex' in html_text:
        raise ValueError('HTML must not contain noindex')
    meta = content['meta']
    if f'<title>{_esc(meta["title"])}</title>' not in html_text:
        raise ValueError('HTML title metadata drift')
    if f'<meta name="description" content="{_esc(meta["description"])}">' not in html_text:
        raise ValueError('HTML description metadata drift')
    if f'<link rel="canonical" href="{_esc(meta["site"])}/">' not in html_text:
        raise ValueError('HTML canonical metadata drift')
    ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', html_text, re.S)
    if not ld or json.loads(ld.group(1)) != json.loads(_jsonld(content)):
        raise ValueError('HTML structured metadata drift')


def validate(out, *, root=ROOT, private=PRIVATE):
    out = Path(out)
    root = Path(root)
    if out.is_symlink() or not out.is_dir():
        raise ValueError('output directory is missing')
    entries = list(out.iterdir())
    names = {entry.name for entry in entries}
    expected_names = set(PUBLIC_FILES)
    if names != expected_names:
        missing = sorted(expected_names - names)
        extra = sorted(names - expected_names)
        raise ValueError(f'output file set drift (missing={missing}, extra={extra})')
    for entry in entries:
        if entry.is_symlink() or not entry.is_file() or entry.stat().st_nlink != 1:
            raise ValueError(f'output entry is not a regular file: {entry.name}')
    content = _read_content(root)
    sources = load_sources(private, content)
    validate_content_sources(content, sources)
    html_text = (out / 'index.html').read_text()
    if html_text != render_index(content, root):
        raise ValueError('index.html content or metadata drift from reviewed content/template')
    _validate_html(html_text, content)
    for name, source in (
        ('site.js', root / 'baseline/site.js'),
        ('theme.js', root / 'baseline/theme.js'),
        ('apple-touch-icon.png', root / 'baseline/apple-touch-icon.png'),
        ('favicon.svg', root / 'baseline/favicon.svg'),
        ('og.png', root / 'baseline/og.png'),
    ):
        if (out / name).read_bytes() != source.read_bytes():
            raise ValueError(f'static output drift: {name}')
    enhancements = (out / 'enhancements.js').read_text()
    if enhancements != (root / 'assets/enhancements.js').read_text():
        raise ValueError('enhancements.js drift')
    for forbidden in ('innerHTML', 'textContent', 'insertAdjacentHTML', 'outerHTML', 'document.write'):
        if forbidden in enhancements:
            raise ValueError('enhancements.js must not write page content')
    if (out / 'robots.txt').read_text() != _robots(content):
        raise ValueError('robots.txt drift')
    if (out / 'sitemap.xml').read_text() != _sitemap(content):
        raise ValueError('sitemap.xml drift')
    text_names = {'index.html', 'site.js', 'theme.js', 'enhancements.js', 'favicon.svg', 'robots.txt', 'sitemap.xml'}
    for entry in entries:
        raw_text = entry.read_bytes().decode('latin-1')
        if entry.name in text_names:
            check_private_text(raw_text, entry.name)
        else:
            low = raw_text.lower()
            if find_private_term(low, private):
                raise ValueError(f'{entry.name}: private codename')
    _validate_pdf(out / PDF, content, sources['resume'])
    return True


BASELINE_PIN = '3a8aa25b4ed531275b7aa2b7612162a23e6f1440b64e0624ef91e3350177e020'


def revision():
    return subprocess.check_output(['git', '-C', ROOT, 'rev-parse', 'HEAD'], text=True).strip()


def clean_revision():
    if subprocess.check_output(['git', '-C', ROOT, 'status', '--porcelain', '-uall']):
        raise ValueError('Commit and review changes before packaging')
    return revision()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inventory(directory):
    result = {}
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError('Expected regular unlinked file')
        data = path.read_bytes()
        result[path.name] = {'size': len(data), 'sha256': digest(data)}
    return result


def seal(directory, previous):
    """Seal the already tested public bytes; never rebuild a reviewed PDF."""
    import io
    import tarfile
    site = directory / 'public'
    if directory.is_symlink() or {p.name for p in directory.iterdir()} != {'public', 'evidence.json'}:
        raise FileExistsError('Use a fresh release directory with public/ and evidence.json only')
    validate(site)
    files = inventory(site)
    evidence = (directory / 'evidence.json').read_bytes()
    report = json.loads(evidence)
    if report.get('passed') is not True or report.get('files') != files or report.get('revision') != revision():
        raise ValueError('Evidence missing or stale')
    rev = clean_revision()
    old = previous.read_bytes()
    if digest(old) != BASELINE_PIN or json.loads(old)['files'] != inventory(ROOT / 'baseline'):
        raise ValueError('Not the reviewed baseline')
    updater = (ROOT / 'update.py').read_bytes()
    content = (ROOT / 'content.json').read_bytes()
    sources = json.loads(content)['sources']
    with tarfile.open(directory / 'site.tar', mode='x', format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(PUBLIC_FILES):
            data = (site / name).read_bytes()
            if digest(data) != files[name]['sha256']:
                raise ValueError('File changed during packaging')
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    for name, data in [('previous.json', old), ('update.py', updater)]:
        with (directory / name).open('xb') as fp:
            fp.write(data)
    manifest = dict(version=1, revision=rev, files=files, previous_manifest_sha256=BASELINE_PIN,
                    sources={k: sources[k]['sha256'] for k in SOURCE_FILES}, content_sha256=digest(content),
                    archive_sha256=digest((directory / 'site.tar').read_bytes()),
                    updater_sha256=digest(updater), evidence_sha256=digest(evidence))
    if clean_revision() != rev or inventory(site) != files:
        raise ValueError('Drift during sealing')
    payload = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode()
    with (directory / 'release.json').open('xb') as fp:
        fp.write(payload)
    return digest(payload)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'seal'))
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    dest = args.directory.absolute()
    if args.action == 'prepare':
        rev = clean_revision()
        dest.mkdir(mode=0o700)
        build(dest / 'public')
        print(rev)
    else:
        print(seal(dest, Path.home() / 'cameron-site-releases/published-baseline/release.json'))
