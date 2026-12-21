"""Tests for jobhunter.evalpipeline.extractor: description extraction."""
import unittest

from evalpipeline_support import SAMPLE_HTML

from jobhunter.evalpipeline import extractor


class TestDescriptionExtraction(unittest.TestCase):
    def test_extracts_container_paragraphs_and_lists(self):
        text, method = extractor.extract_description(SAMPLE_HTML)
        self.assertIn("distributed platform team", text)
        self.assertIn("Applicants must currently reside in the United States.", text)
        self.assertIn("5+ years of experience", text)
        self.assertNotIn("Home Jobs About", text)  # nav removed
        self.assertNotIn("Cookie notice", text)  # footer removed

    def test_json_ld_job_posting(self):
        html = ('<html><body><script type="application/ld+json">'
                '{"@type":"JobPosting","description":"Fully remote, open worldwide, '
                'we hire candidates from any country on the planet."}'
                '</script></body></html>')
        text, method = extractor.extract_description(html)
        self.assertEqual(method, "json-ld")
        self.assertIn("open worldwide", text)

    def test_empty_description_raises(self):
        with self.assertRaises(ValueError):
            extractor.extract_description("")
        with self.assertRaises(ValueError):
            extractor.extract_description("<html><body></body></html>")

    def test_cookie_notice_only_rejected(self):
        html = ('<html><body><div id="cookie-consent">We use cookies. '
                'Please accept our cookie policy to continue browsing this site.'
                '</div></body></html>')
        with self.assertRaises(ValueError):
            extractor.extract_description(html)

    def test_navigation_only_rejected(self):
        html = ('<html><body><nav>Home Jobs About</nav>'
                '<footer>Terms Privacy Careers</footer></body></html>')
        with self.assertRaises(ValueError):
            extractor.extract_description(html)

    def test_headings_and_lists_preserved(self):
        html = ('<html><body><div class="job-description">'
                '<h2>Responsibilities</h2><ul><li>Build things</li>'
                '<li>Ship things</li></ul><p>Great benefits and a strong team '
                'await successful applicants for this senior role.</p>'
                '</div></body></html>')
        text, _ = extractor.extract_description(html)
        self.assertIn("## Responsibilities", text)
        self.assertIn("- Build things", text)
        self.assertIn("- Ship things", text)

    def test_json_ld_graph_support(self):
        html = ('<html><body><script type="application/ld+json">'
                '{"@graph":[{"@type":"JobPosting","description":"This is a fully '
                'remote role open to candidates anywhere in the world, with '
                'flexible hours."}]}'
                '</script></body></html>')
        text, method = extractor.extract_description(html)
        self.assertEqual(method, "json-ld")
        self.assertIn("open to candidates anywhere", text)

    def test_platform_selector_indeed(self):
        html = ('<html><body><div id="jobDescriptionText">'
                '<p>We are looking for a senior engineer to join our platform '
                'team and build reliable distributed systems for our customers '
                'around the world, fully remote, apply today.</p>'
                '</div></body></html>')
        text, method = extractor.extract_description(html)
        self.assertEqual(method, "platform:indeed")
        self.assertIn("senior engineer", text)

    def test_microdata_selector(self):
        html = ('<html><body><div itemscope itemtype="https://schema.org/JobPosting">'
                '<div itemprop="description">Hiring a backend engineer for a fully '
                'distributed team; you may work from anywhere within your country '
                'of residence.</div></div></body></html>')
        text, method = extractor.extract_description(html)
        self.assertEqual(method, "microdata")
        self.assertIn("backend engineer", text)

    def test_meta_description_last_resort(self):
        html = ('<html><head><title>Job</title>'
                '<meta name="description" content="Senior engineer role, fully '
                'remote, apply now for this great opportunity.">'
                '</head><body><div id="app"></div></body></html>')
        text, method = extractor.extract_description(html)
        self.assertEqual(method, "meta-description")
        self.assertIn("Senior engineer role", text)

    def test_cookie_wall_kind(self):
        html = ('<html><body><div id="cookie-consent">We use cookies. Please '
                'accept our cookie policy to continue browsing this site.'
                '</div></body></html>')
        with self.assertRaises(extractor.ExtractionError) as ctx:
            extractor.extract_description(html)
        self.assertEqual(ctx.exception.kind, "cookie_wall")

    def test_javascript_required_kind(self):
        html = ('<html><head><title>App</title></head><body><div id="root">'
                '</div><noscript>You need to enable JavaScript to run this '
                'app.</noscript></body></html>')
        with self.assertRaises(extractor.ExtractionError) as ctx:
            extractor.extract_description(html)
        self.assertEqual(ctx.exception.kind, "javascript_required")

    def test_missing_description_kind(self):
        html = ('<html><body><nav>Home Jobs About</nav>'
                '<footer>Terms Privacy Careers</footer></body></html>')
        with self.assertRaises(extractor.ExtractionError) as ctx:
            extractor.extract_description(html)
        self.assertEqual(ctx.exception.kind, "missing_description")

    def test_extraction_error_is_value_error(self):
        # Backward compatibility: callers catching ValueError still work.
        self.assertTrue(issubclass(extractor.ExtractionError, ValueError))


if __name__ == "__main__":
    unittest.main()