import html
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import build

ROOT = Path(__file__).resolve().parents[1]
if not all((build.PRIVATE / name).is_file() for name in (*build.SOURCE_FILES.values(), 'forbidden-terms.txt')):
    raise unittest.SkipTest('build tests need the private source snapshots (not distributed)')
PDF = 'Cameron-Todd-Fox-Resume.pdf'
PUBLIC_FILES = {
    'index.html', 'site.js', 'theme.js', 'enhancements.js', PDF,
    'apple-touch-icon.png', 'favicon.svg', 'og.png', 'robots.txt', 'sitemap.xml',
}


def run(cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60).stdout


def temp_root(mutate=None):
    """Copy candidate inputs into a temporary root, optionally mutate content.json."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name) / 'candidate'
    root.mkdir()
    for name in ('baseline', 'templates', 'assets'):
        shutil.copytree(ROOT / name, root / name)
    content = json.loads((ROOT / 'content.json').read_text())
    if mutate:
        mutate(content)
    (root / 'content.json').write_text(json.dumps(content, ensure_ascii=False, indent=2) + '\n')
    return tmp, root


class BuiltSiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / 'site'
        build.build(cls.out)
        cls.html = (cls.out / 'index.html').read_text()
        cls.content = json.loads((ROOT / 'content.json').read_text())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_build_creates_exact_ten_regular_files(self):
        files = {p.name for p in self.out.iterdir()}
        self.assertEqual(files, PUBLIC_FILES)
        for name in PUBLIC_FILES:
            p = self.out / name
            self.assertTrue(p.is_file() and not p.is_symlink(), name)

    def test_build_refuses_existing_directory(self):
        with self.assertRaises((FileExistsError, ValueError)):
            build.build(self.out)

    def test_static_details_and_timeline_in_html(self):
        self.assertEqual(self.html.count('<details'), 4)
        self.assertIn('<details open>', self.html)
        self.assertEqual(self.html.count('<details open>'), 1)
        self.assertEqual(len(re.findall(r'<ol class="timeline" id="roles">(.*?)</ol>', self.html, re.S)), 1)
        roles = re.search(r'<ol class="timeline" id="roles">(.*?)</ol>', self.html, re.S).group(1)
        self.assertEqual(roles.count('<li>'), 6)
        for case in self.content['cases']:
            self.assertIn(html.escape(case['title']), self.html)
            self.assertIn(html.escape(case['outcome']), self.html)
        for role in self.content['roles']:
            self.assertIn(html.escape(role['org']), self.html)
            self.assertIn(html.escape(role['description']), self.html)

    def test_navigation_works_without_js_and_scripts_only_enhance(self):
        for anchor in ('href="#work"', 'href="#experience"', 'href="#approach"', 'href="#about"', 'href="#contact"'):
            self.assertIn(anchor, self.html)
        self.assertIn('href="Cameron-Todd-Fox-Resume.pdf"', self.html)
        self.assertNotIn('site.js', self.html)
        self.assertEqual(self.html.count('<script src="theme.js"></script>'), 1)
        self.assertEqual(self.html.count('<script src="enhancements.js" defer></script>'), 1)
        for script in re.findall(r'<script([^>]*)>(.*?)</script>', self.html, re.S):
            attrs, body = script
            if 'application/ld+json' in attrs:
                self.assertEqual(json.loads(body)['@type'], 'Person')
            else:
                self.assertIn('src=', attrs)
                self.assertEqual(body.strip(), '')
        js = (self.out / 'enhancements.js').read_text()
        for forbidden in ('innerHTML', 'textContent', 'insertAdjacentHTML', 'outerHTML', 'document.write'):
            self.assertNotIn(forbidden, js)
        self.assertEqual((self.out / 'site.js').read_bytes(), (ROOT / 'baseline/site.js').read_bytes())
        self.assertEqual((self.out / 'theme.js').read_bytes(), (ROOT / 'baseline/theme.js').read_bytes())

    def test_required_copy_corrections_and_private_codenames_absent(self):
        for phrase in (
            'cut support outreach 80% year over year',
            'Accessibility &amp; Discrimination Investigator',
            'Executive Community Relations Senior Specialist',
            'approved an AI-proposed evaluation',
            'Results of the evaluation are pending',
            'recruited 10–15 managers for one week of usability testing',
        ):
            self.assertIn(phrase, self.html)
        self.assertNotRegex(self.html.lower(), r'10\s*[–-]\s*15\s+managers\s+(participated|completed|took part)')
        self.assertIsNone(build.find_private_term(self.html.lower()))
        self.assertNotIn('noindex', self.html)
        self.assertNotRegex(self.html, r'\(\d{3}\)\s*\d{3}[-.\s]\d{4}')

    def test_structured_metadata_matches_approved_content(self):
        meta = self.content['meta']
        title = html.escape(meta['title'], quote=True)
        self.assertIn(f'<title>{title}</title>', self.html)
        self.assertIn(f'<meta name="description" content="{meta["description"]}">', self.html)
        self.assertIn(f'<link rel="canonical" href="{meta["site"]}/">', self.html)
        self.assertIn(f'<meta property="og:title" content="{title}">', self.html)
        self.assertIn(f'<meta property="og:description" content="{meta["description"]}">', self.html)
        self.assertIn(f'<meta property="og:image" content="{meta["site"]}/og.png">', self.html)
        ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', self.html, re.S).group(1))
        self.assertEqual(ld['@type'], 'Person')
        self.assertEqual(ld['jobTitle'], 'Global Strategy and Transformation Program Specialist')
        self.assertEqual(ld['worksFor']['name'], 'Uber')
        self.assertEqual(ld['email'], 'mailto:cameron@teamfox.cloud')
        self.assertEqual(ld['url'], 'https://cameron.teamfox.cloud/')
        self.assertEqual(ld['address'], {'@type': 'PostalAddress', 'addressLocality': 'Chicago', 'addressRegion': 'IL', 'addressCountry': 'US'})
        self.assertEqual(ld['alumniOf'], {'@type': 'CollegeOrUniversity', 'name': 'University of Alabama'})
        self.assertEqual(ld['sameAs'], ['https://www.linkedin.com/in/camerontoddfox/', 'https://github.com/hermes-the-chat-bot'])
        self.assertEqual((self.out / 'robots.txt').read_text(),
                         'User-agent: *\nAllow: /\nSitemap: https://cameron.teamfox.cloud/sitemap.xml\n')

    def test_source_fingerprints_pinned_in_content(self):
        sources = self.content['sources']
        self.assertEqual(sources['resume']['sha256'], '35c744d767715e2439cdcdc2e32ffe85ac59b54026966466e51fb76e2a08b0e5')
        self.assertEqual(sources['portfolio']['sha256'], '7904e31096e422ba199c6439f946128e46c20912695c34ce62e49078cd54c430')
        for src in sources.values():
            self.assertTrue(src['references'])
            self.assertNotIn('text', src)

    def test_pdf_two_pages_source_serif_embedded_and_explicit_links(self):
        info = run(['pdfinfo', str(self.out / PDF)])
        self.assertIn('Pages:           2', info)
        self.assertIn('Page size:       612 x 792 pts (letter)', info)
        self.assertIn('Title:           Cameron Todd Fox — Résumé', info)
        self.assertIn('JavaScript:      no', info)
        self.assertIn('Encrypted:       no', info)
        urls = run(['pdfinfo', '-url', str(self.out / PDF)])
        for url in (
            'mailto:cameron@teamfox.cloud',
            'https://cameron.teamfox.cloud/',
            'https://www.linkedin.com/in/camerontoddfox/',
            'https://github.com/hermes-the-chat-bot',
        ):
            self.assertIn(url, urls)
        self.assertEqual(len(re.findall(r'https?://\S+|mailto:\S+', urls)), 4)
        fonts = run(['pdffonts', str(self.out / PDF)])
        self.assertNotIn('Type 3', fonts)
        rows = [line for line in fonts.splitlines()[2:] if line.strip()]
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertIn('SourceSerif4', row)
            self.assertIn('CID TrueType', row)
        for token in ('Regular', 'Medium', 'SemiBold'):
            self.assertIn(token, fonts)

    def test_pdf_text_matches_pinned_resume_after_contact_replacement(self):
        text = run(['pdftotext', '-layout', str(self.out / PDF), '-'])
        resume = (Path.home() / 'cameron-site-private/resume-dec2026.txt').read_text()
        expected = build.expected_pdf_text(resume)
        build.check_pdf_text(text, expected)
        self.assertIn('cameron@teamfox.cloud', text)
        self.assertNotIn('@' + 'gmail.com', text.lower())
        self.assertNotRegex(text, r'\(\d{3}\)\s*\d{3}[-.\s]\d{4}')

    def test_validate_accepts_fresh_build(self):
        build.validate(self.out)


class ValidationDriftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.good = Path(cls.tmp.name) / 'site'
        build.build(cls.good)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def tampered(self):
        tmp = tempfile.TemporaryDirectory()
        out = Path(tmp.name) / 'site'
        shutil.copytree(self.good, out)
        self.addCleanup(tmp.cleanup)
        return out

    def assert_refused(self, out, **kwargs):
        with self.assertRaises((ValueError, FileNotFoundError)):
            build.validate(out, **kwargs)

    def test_refuses_private_info_in_html(self):
        out = self.tampered()
        p = out / 'index.html'
        p.write_text(p.read_text().replace('Get in touch', 'Call (202) ' + '555-0100'))
        self.assert_refused(out)

    def test_refuses_visible_copy_and_markup_drift(self):
        out = self.tampered()
        p = out / 'index.html'
        p.write_text(p.read_text().replace('</main>', '<p>Unreviewed addition.</p></main>'))
        self.assert_refused(out)

    def test_refuses_metadata_drift(self):
        out = self.tampered()
        p = out / 'index.html'
        p.write_text(p.read_text().replace('<title>', '<title>Changed ', 1))
        self.assert_refused(out)

    def test_refuses_extra_file_and_missing_file(self):
        out = self.tampered()
        (out / 'extra.txt').write_text('x')
        self.assert_refused(out)
        (out / 'extra.txt').unlink()
        (out / 'og.png').unlink()
        self.assert_refused(out)

    def test_refuses_swapped_baseline_pdf_without_links(self):
        out = self.tampered()
        shutil.copyfile(ROOT / 'baseline' / PDF, out / PDF)
        self.assert_refused(out)

    def test_refuses_pdf_omission_in_text_check(self):
        resume = (Path.home() / 'cameron-site-private/resume-dec2026.txt').read_text()
        expected = build.expected_pdf_text(resume)
        omitted = expected.replace('Accessibility & Discrimination Investigator ', '', 1)
        with self.assertRaises(ValueError):
            build.check_pdf_text(omitted, expected)

    def test_refuses_source_snapshot_drift(self):
        tmp, root = temp_root()
        self.addCleanup(tmp.cleanup)
        private = Path(tmp.name) / 'private'
        shutil.copytree(Path.home() / 'cameron-site-private', private)
        with (private / 'resume-dec2026.txt').open('a') as f:
            f.write('\n')
        out = Path(tmp.name) / 'out'
        with self.assertRaises(ValueError):
            build.build(out, root=root, private=private)
        self.assertFalse(out.exists())

    def test_unreviewed_copy(self):
        tmp, root = temp_root(lambda c: c['meta'].update(job_title='Chief Executive Officer'))
        self.addCleanup(tmp.cleanup)
        with self.assertRaises(ValueError):
            build.build(Path(tmp.name) / 'out', root=root)

    def test_contact_formats(self):
        for separator in ('', '-', '.', ' '):
            with self.assertRaises(ValueError):
                build.check_private_text(separator.join(['202', '555', '0123']), 'test')

    def test_refuses_altered_number(self):
        def mutate(c):
            c['roles'][1]['description'] = c['roles'][1]['description'].replace('80% year over year', '60% year over year')
        tmp, root = temp_root(mutate)
        self.addCleanup(tmp.cleanup)
        with self.assertRaises(ValueError):
            build.build(Path(tmp.name) / 'out', root=root)
        with self.assertRaises(ValueError):
            build.validate(self.good, root=root)

    def test_refuses_altered_role_attribution_and_participation(self):
        def role(c):
            c['roles'][4]['description'] = c['roles'][4]['description'].replace(
                'Accessibility & Discrimination Investigator', 'Senior Investigator')
        def attribution(c):
            c['cases'][2]['role'] = c['cases'][2]['role'].replace('AI-proposed evaluation', 'team evaluation')
        def participation(c):
            c['cases'][3]['outcome'] = c['cases'][3]['outcome'].replace(
                'recruited 10–15 managers for one week of usability testing',
                '10–15 managers participated in one week of usability testing')
        for mutate in (role, attribution, participation):
            with self.subTest(mutate.__name__):
                tmp, root = temp_root(mutate)
                self.addCleanup(tmp.cleanup)
                with self.assertRaises(ValueError):
                    build.validate(self.good, root=root or ROOT)


class SealingTests(unittest.TestCase):
    def test_seal_once_and_reject_stale_evidence(self):
        import tarfile
        import hashlib
        old = Path.home() / 'cameron-site-releases/published-baseline/release.json'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            site = build.build(root / 'public')
            evidence = root / 'evidence.json'
            def receipt(files):
                evidence.write_text(json.dumps({'passed': True, 'files': files, 'revision': build.revision()}))
            receipt({})
            with self.assertRaises(ValueError):
                build.seal(root, old)
            self.assertFalse((root/'release.json').exists())
            receipt(build.inventory(site))
            pin = build.seal(root, old)
            def snapshot():
                return {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
            before = snapshot()
            with self.assertRaises(FileExistsError):
                build.seal(root, old)
            self.assertEqual(before, snapshot())
            self.assertEqual(pin, hashlib.sha256(before['release.json']).hexdigest())
            release = json.loads(before['release.json'])
            self.assertEqual(release['files'], build.inventory(site))
            with tarfile.open(root / 'site.tar') as tar:
                self.assertEqual(tar.getnames(), sorted(build.PUBLIC_FILES))
                for entry in tar:
                    self.assertTrue(entry.isfile())
                    stream = tar.extractfile(entry)
                    assert stream is not None
                    self.assertEqual(stream.read(), (site / entry.name).read_bytes())
            for label, name in [('archive','site.tar'), ('updater','update.py'), ('previous_manifest','previous.json'), ('evidence','evidence.json')]:
                self.assertEqual(release[label+'_sha256'], hashlib.sha256(before[name]).hexdigest())


if __name__ == '__main__':
    unittest.main()
