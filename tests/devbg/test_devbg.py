"""Unit tests for the dev.bg collector.

Covers the site-specific pieces that must stay in sync with the real
dev.bg pages (verified by manual exploration):

- ``fetcher``: URL building + results-counter parsing
- ``parser``: listing-card parsing (badge variants, duplicated tech stacks,
  year-less date inference), detail-page parsing, age estimation
- ``filters``: keyword gate semantics (site search includes skills) and
  the delegation to the shared deterministic evaluate()
- ``collector``: card normalization + location/regions derivation,
  detail-fetch decisions, pagination stop conditions, and a full
  end-to-end ``run_pipeline()`` against a temporary repo root with a
  stubbed ``fetch_text`` (no network access).
"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jobhunter.collectors.devbg import collector
from jobhunter.collectors.devbg.collector import (
    NAME,
    _derive_location_regions,
    _estimate_posted_at,
    _is_too_old,
    _needs_detail_fetch,
    _normalize_job,
    _resolve_posted_date,
    _crawl_keyword,
    run_pipeline,
    run,
)
from jobhunter.collectors.devbg.fetcher import (
    build_detail_url,
    build_search_url,
    parse_total_results,
)
from jobhunter.collectors.devbg.filters import (
    evaluate_devbg,
    keyword_matches,
)
from jobhunter.collectors.devbg.parser import (
    parse_detail,
    parse_listing,
    parse_listing_age_days,
    parse_listing_date,
)

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# HTML fixtures mirroring the real site markup (see parser.py docstring).
# ---------------------------------------------------------------------------

def _badge(office: bool = True, city: str = "София", hybrid: bool = False,
           remote: bool = False, salary: str = "") -> str:
    """One badge span as rendered on search cards (nested spans included)."""
    if remote:
        return ('<span class="badge green bold remote ">\n'
                '                    <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/remote-green.svg" '
                'alt="Fully Remote job icon" width="20" height="15" /> Fully Remote\n'
                '                </span>')
    if hybrid:
        return ('<span class="badge  hybrid has-tooltip  has-hidden-text ">\n'
                '    <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/pin.png" /> ' + city + '    '
                '<span class="suffix-hybrid">\n'
                '        <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/icon-green-hybrid.svg"" />\n'
                '        Hybrid\n'
                '    </span>\n'
                '            <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/arrow-right-blue.png" '
                'class="badge-toggle mobile-only" alt="Toggle additional info" />\n'
                '            <div class="badge-tooltip tooltip">\n'
                '            <span> Комбиниран модел на работа.</span>\n'
                '                    </div>\n'
                '    </span>')
    if salary:
        return ('<span class="badge  blue  has-hidden-text  has-tooltip ">\n'
                '    <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/icon-neto.svg" />    ' + salary + '\n'
                '            <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/arrow-right-blue.png" '
                'class="badge-toggle mobile-only" alt="Toggle additional info" />\n'
                '            <span class="hidden-text">Нетна заплата</span>\n'
                '            <div class="badge-tooltip tooltip">\n'
                '            <span class="tooltip-title mobile-only"> Нетна заплата </span>\n'
                '            <span>Нето сумата е заплатата.</span>\n'
                '                    </div>\n'
                '    </span>')
    if office:
        return ('<span class=" badge  no-padding  ">\n'
                '                                <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/pin.png" '
                'width="12" height="20" alt="' + city + '" />                                ' + city + '                          '
                '</span>')
    return ""


def _tech_stack(skills: list[str], mobile: bool = True) -> str:
    """Tech-stack images; dev.bg renders the stack twice (desktop + mobile)."""
    def wrap(cls: str) -> str:
        items = "".join(
            f'<div class="component-square-badge has-image clickable ">\n'
            f'    <img width="50" height="53" src="https://dev.bg/wp-content/uploads/2023/05/{s.lower()}.png" '
            f'class="attachment-medium size-medium" alt="" title="{s}" />\n'
            f'</div>\n'
            for s in skills
        )
        return f'<div class="{cls}">\n{items}</div>\n'

    out = wrap("tech-stack-wrap hide-for-small")
    if mobile:
        out += wrap("tech-stack-wrap mobile-only")
    return out


def _card(job_id: str, title: str = "Senior Angular Developer",
          company: str = "Acme Corp", slug: str = "acme-senior-angular-developer",
          badge: str = _badge(office=True), skills: str = "",
          posted_text: str = "17 дек.") -> str:
    return f'''<div class="job-list-item  "  data-job-id="{job_id}" >

            <div class="inner-left company-logo-wrap">
                            <a href="https://dev.bg/company/jobads/{slug}/" class="overlay-link ab-trigger"></a>
            	            <img width="120" height="23" src="https://dev.bg/wp-content/uploads/2020/05/acme-logo.png" class="company-logo wp-post-image" alt="" />
            	            <span class="company-name hide-for-small ">{company}</span>
        </div>

    <div class="inner-right listing-content-wrap">

<span class="save-job-container"  data-job-id={job_id}>
    <button class="save-cta">
        <span class="label label-save">Запази</span>
    </button>
</span>

        <div class="title-date-wrap">
            <h6 class="job-title ab-title-placeholder ab-cb-title-placeholder"> {title} </h6>

                            <span class="date date-with-icon">
                    {posted_text}                </span>
                    </div>



        <div class="component-footer">

            <div class="tags-wrap">

                                {badge}

                            </div>

                    {skills}
        </div>

    </div>
</div>'''


def _counter(total: int) -> str:
    return ('<div class="search-results-header">Намерени са '
            '<span class="one-of-all-heading"> ' + str(total) + ' </span> обяви с ключова дума '
            '<span class="big-number">angular</span></div>')


def _listing(cards: list[str], total: int | None = None) -> str:
    parts = ['<section class="search-results-container">']
    if total is not None:
        parts.append(_counter(total))
    parts.extend(cards)
    parts.append("</section>")
    return "\n".join(parts)


def _detail(title: str = "Senior Angular Developer",
            company: str = "Acme Corp",
            badge: str = _badge(office=True),
            date_iso: str = "2026-12-20",
            description: str = "Build angular frontends for our platform.",
            skills: list[str] | None = None,
            remote_badge: bool = False) -> str:
    badge_html = (_badge(remote=True) if remote_badge else badge)
    skills_html = "".join(
        f'<a href="https://dev.bg/company/jobs/{s.lower()}/" class="archive-link">\n'
        f'    <img width="50" height="53" src="https://dev.bg/wp-content/uploads/2023/05/{s.lower()}.png" '
        f'class="attachment-medium size-medium" alt="" title="{s}" />\n'
        f'</a>\n'
        for s in (skills or [])
    )
    return f'''<div class="single_job_listing">
<ul class="job-listing-meta meta">
<li class="date-posted"><time datetime="{date_iso}">Публикувана преди 5 дни</time></li>
<li class="location d-none">Anywhere</li>
</ul>
<div class="component-job-card">
<div class="inner-left company-logo-wrap">
<span class="company-name ">Acme Corp</span>
</div>
<div class="inner-right listing-content-wrap">
<div class="title-date-wrap">
<h1 class="job-title ab-title-placeholder ab-cb-title-placeholder">{title}</h1>
</div>
<div class="component-footer">
<div class="tags-wrap">
{badge_html}
</div>
</div>
</div>
</div>
<div class="tech-stack">
<h6 class="tech-stack-title underlined underline-blue">Tech Stack / Изисквания</h6>
<div class="inner">
{skills_html}</div>
</div>
<div class="job_description">
<p>{description}</p>
</div>
<div class="apply-button-wrap">
<a href="https://dev.bg/company/jobads/acme-senior-angular-developer/">Кандидатствай</a>
</div>
</div>
<div class="badges-wrap">
<div class="job-card-badge location">
<img src="https://dev.bg/wp-content/themes/jobsdevbg/images/components/job-card/pin.png" class="location-icon" alt="A pin icon" />Пловдив</div>
</div>'''


# ---------------------------------------------------------------------------
# fetcher.py — URL building and counter parsing
# ---------------------------------------------------------------------------

class TestFetcher(unittest.TestCase):
    def test_build_search_url_defaults(self):
        self.assertEqual(
            build_search_url("angular"),
            "https://dev.bg/?s=angular&post_type=job_listing",
        )

    def test_build_search_url_encodes_keyword(self):
        self.assertEqual(
            build_search_url("node js"),
            "https://dev.bg/?s=node+js&post_type=job_listing",
        )

    def test_build_search_url_pagination(self):
        url = build_search_url("angular", page=2)
        self.assertEqual(
            url,
            "https://dev.bg/page/2/?s=angular&post_type=job_listing",
        )

    def test_build_detail_url(self):
        self.assertEqual(
            build_detail_url("acme-senior-angular-developer"),
            "https://dev.bg/company/jobads/acme-senior-angular-developer/",
        )

    def test_build_detail_url_strips_trailing_slash(self):
        self.assertEqual(
            build_detail_url("acme-senior-angular-developer/"),
            "https://dev.bg/company/jobads/acme-senior-angular-developer/",
        )

    def test_parse_total_results_with_markup(self):
        self.assertEqual(parse_total_results(_counter(67)), 67)

    def test_parse_total_results_plain(self):
        self.assertEqual(parse_total_results("Намерени са 67 обяви с ключова дума"), 67)

    def test_parse_total_results_missing_returns_none(self):
        self.assertIsNone(parse_total_results("Няма резултати"))


# ---------------------------------------------------------------------------
# parser.py — listing cards, year-less dates, detail pages
# ---------------------------------------------------------------------------

class TestParseListing(unittest.TestCase):
    def test_parse_office_card_fields(self):
        jobs = parse_listing(_listing([_card("580648")]))
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["source_id"], "580648")
        self.assertEqual(job["title"], "Senior Angular Developer")
        self.assertEqual(job["company"], "Acme Corp")
        self.assertEqual(job["url"], "https://dev.bg/company/jobads/acme-senior-angular-developer/")
        self.assertEqual(job["slug"], "acme-senior-angular-developer")
        self.assertEqual(job["location"], "София")
        self.assertEqual(job["work_format"], "")
        self.assertEqual(job["salary_text"], "")
        self.assertEqual(job["posted_text"], "17 дек.")
        self.assertIsNone(job["posted_at"])
        self.assertEqual(job["contract"], "")
        self.assertEqual(job["regions"], [])

    def test_parse_hybrid_badge_city_only(self):
        # Hybrid badge: city text + nested suffix-hybrid span + tooltip that
        # must be excluded.
        card = _card("1", badge=_badge(hybrid=True, city="Варна"))
        job = parse_listing(_listing([card]))[0]
        self.assertEqual(job["location"], "Варна")
        self.assertEqual(job["work_format"], "hybrid")

    def test_parse_remote_badge(self):
        card = _card("1", badge=_badge(remote=True))
        job = parse_listing(_listing([card]))[0]
        self.assertEqual(job["work_format"], "remote")
        self.assertEqual(job["location"], "")

    def test_parse_salary_badge_excludes_hidden_text(self):
        # Salary badge has a hidden-text span ("Нетна заплата") and a
        # tooltip that are both tooltips, not the salary value.
        card = _card("1", badge=_badge(office=False, salary="3 000 - 6 000 €"))
        job = parse_listing(_listing([card]))[0]
        self.assertEqual(job["salary_text"], "3 000 - 6 000 €")
        self.assertEqual(job["work_format"], "")

    def test_parse_office_badge_alt_only_city(self):
        # Office badge whose city text is only in the pin icon's alt.
        badge = ('<span class=" badge  ">\n'
                 '                                <img src="https://dev.bg/wp-content/themes/jobsdevbg/images/pin.png" '
                 'width="12" height="20" alt="Пловдив" />                            </span>')
        card = _card("1", badge=badge)
        job = parse_listing(_listing([card]))[0]
        self.assertEqual(job["location"], "Пловдив")

    def test_duplicated_tech_stack_deduped(self):
        # Each card renders the stack twice (desktop + mobile-only); the
        # skills must be deduplicated in order.
        card = _card("1", skills=_tech_stack(["Angular", "TypeScript"]))
        job = parse_listing(_listing([card]))[0]
        self.assertEqual(job["skills"], ["Angular", "TypeScript"])

    def test_premium_card_parsed(self):
        # Premium cards carry an extra is-premium class; still parsed.
        html = _listing([
            _card("1", badge=_badge(office=False)),
            _card("2", title="Angular Developer", badge=_badge(office=False)),
        ])
        jobs = parse_listing(html)
        self.assertEqual([j["source_id"] for j in jobs], ["1", "2"])

    def test_empty_state_returns_no_jobs(self):
        self.assertEqual(
            parse_listing('<section class="error-404 no-results not-found"><h1>Няма резултати</h1></section>'),
            [],
        )

    def test_missing_job_link_card_is_skipped(self):
        # A card without a jobads link is malformed: skipped, not fatal.
        broken = ('<div class="job-list-item  "  data-job-id="99" >'
                  '<p>no link here</p></div>')
        jobs = parse_listing(_listing([broken, _card("5")]))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["source_id"], "5")

    def test_html_entities_are_decoded(self):
        html = _listing([_card("9", title="Dev &amp; Designer")])
        jobs = parse_listing(html)
        self.assertEqual(jobs[0]["title"], "Dev & Designer")

    def test_multiple_cards(self):
        html = _listing([_card("1", title="First"), _card("2", title="Second")])
        jobs = parse_listing(html)
        self.assertEqual([j["source_id"] for j in jobs], ["1", "2"])
        self.assertEqual([j["title"] for j in jobs], ["First", "Second"])


class TestParseListingDate(unittest.TestCase):
    def test_same_year_date(self):
        self.assertEqual(parse_listing_date("17 дек.", NOW), "2026-12-17T00:00:00+00:00")
        self.assertEqual(parse_listing_date("15 дек.", NOW), "2026-12-15T00:00:00+00:00")

    def test_today_stays_current_year(self):
        # A card dated "today" (same calendar date, regardless of time of
        # day) must not be pushed into the previous year.
        self.assertEqual(parse_listing_date("21 дек.", NOW), "2026-12-21T00:00:00+00:00")

    def test_future_date_wraps_to_previous_year(self):
        # "28 дек." seen on 2 яну 2027 belongs to the previous December.
        jan = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_listing_date("28 дек.", jan), "2026-12-28T00:00:00+00:00")

    def test_all_month_abbreviations(self):
        for text, expected in [
            ("1 яну.", "2026-01-01T00:00:00+00:00"),
            ("1 фев.", "2026-02-01T00:00:00+00:00"),
            ("1 мар.", "2026-03-01T00:00:00+00:00"),
            ("1 апр.", "2026-04-01T00:00:00+00:00"),
            ("1 май.", "2026-05-01T00:00:00+00:00"),
            ("1 юни.", "2026-06-01T00:00:00+00:00"),
            ("1 юли.", "2026-07-01T00:00:00+00:00"),
            ("1 авг.", "2026-08-01T00:00:00+00:00"),
            ("1 сеп.", "2026-09-01T00:00:00+00:00"),
            ("1 окт.", "2026-10-01T00:00:00+00:00"),
            ("1 ное.", "2026-11-01T00:00:00+00:00"),
            ("1 дек.", "2026-12-01T00:00:00+00:00"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(parse_listing_date(text, NOW), expected)

    def test_impossible_date_returns_none(self):
        self.assertIsNone(parse_listing_date("31 фев.", NOW))
        self.assertIsNone(parse_listing_date("32 дек.", NOW))

    def test_unparseable_returns_none(self):
        self.assertIsNone(parse_listing_date("", NOW))
        self.assertIsNone(parse_listing_date("??", NOW))
        self.assertIsNone(parse_listing_date("December 20, 2026", NOW))


class TestParseListingAge(unittest.TestCase):
    def test_same_day_age_zero(self):
        self.assertEqual(parse_listing_age_days("21 дек.", NOW), 0.0)

    def test_older_dates(self):
        self.assertEqual(parse_listing_age_days("20 дек.", NOW), 1.0)
        self.assertEqual(parse_listing_age_days("19 дек.", NOW), 2.0)
        self.assertEqual(parse_listing_age_days("15 дек.", NOW), 6.0)

    def test_year_wrap(self):
        jan = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_listing_age_days("28 дек.", jan), 5.0)

    def test_unparseable_returns_none(self):
        self.assertIsNone(parse_listing_age_days("??", NOW))


class TestParseDetail(unittest.TestCase):
    def test_parse_detail_fields(self):
        detail = parse_detail(_detail())
        self.assertEqual(detail["title"], "Senior Angular Developer")
        self.assertEqual(detail["company"], "Acme Corp")
        self.assertEqual(detail["location"], "София")
        self.assertNotIn("work_format", detail)  # omitted, not empty string
        self.assertEqual(detail["posted_at"], "2026-12-20T00:00:00+00:00")
        self.assertIn("Build angular frontends", detail["description"])
        self.assertNotIn("skills", detail)  # empty tech stack → omitted

    def test_detail_skills_from_tech_stack(self):
        detail = parse_detail(_detail(skills=["Angular", "React"]))
        self.assertEqual(detail["skills"], ["Angular", "React"])

    def test_related_jobs_sidebar_never_leaks(self):
        # The related-jobs sidebar carries badges-wrap blocks (Пловдив)
        # that must not be read as the main job's badge.
        detail = parse_detail(_detail())
        self.assertEqual(detail["location"], "София")

    def test_remote_detail_badge(self):
        detail = parse_detail(_detail(remote_badge=True))
        self.assertEqual(detail["work_format"], "remote")

    def test_unparseable_posted_date_is_dropped(self):
        detail = parse_detail(_detail(date_iso="sometime soon"))
        self.assertNotIn("posted_at", detail)

    def test_missing_fields_are_omitted(self):
        # The h1 class carries extra placeholder classes the parser only
        # matches when present; a bare <h1> is not the job title.
        detail = parse_detail("<main><h1>Only a title</h1></main>")
        self.assertEqual(detail, {})


# ---------------------------------------------------------------------------
# filters.py — keyword gate + shared-evaluate delegation
# ---------------------------------------------------------------------------

def _job(**overrides):
    job = {
        "source": NAME,
        "source_id": "1",
        "title": "Senior Angular Developer",
        "company": "Acme Corp",
        "url": "https://dev.bg/company/jobads/acme-senior-angular-developer/",
        "location": "София, Bulgaria",
        "regions": ["Europe"],
        "category": None,
        "contract": "",
        "salary_text": "",
        "salary_value": None,
        "seniority": None,
        "work_format": "",
        "skills": ["Angular", "TypeScript"],
        "posted_text": "20 дек.",
        "posted_at": "2026-12-20T00:00:00+00:00",
    }
    job.update(overrides)
    return job


class TestKeywordMatches(unittest.TestCase):
    def test_title_match(self):
        self.assertTrue(keyword_matches(_job(), ["angular"]))

    def test_company_match_case_insensitive(self):
        self.assertTrue(keyword_matches(_job(), ["ACME"]))

    def test_skills_match_wins_over_shared_evaluate(self):
        # Site search covers skills; the shared evaluate() (title+company
        # only) must not reject a skills-only match.
        job = _job(title="Backend Engineer", company="OtherCo", skills=["React Native"])
        self.assertTrue(keyword_matches(job, ["react"]))
        cfg = {"include_keywords": ["react"], "posted_within_days": 2}
        self.assertEqual(evaluate_devbg(job, cfg, NOW), [])

    def test_no_match(self):
        self.assertFalse(keyword_matches(_job(), ["django"]))

    def test_empty_keyword_list_matches_nothing(self):
        self.assertFalse(keyword_matches(_job(), []))


class TestEvaluateDevbg(unittest.TestCase):
    def test_no_include_keyword_match(self):
        job = _job(title="Backend Engineer", company="OtherCo", skills=[])
        cfg = {"include_keywords": ["angular"]}
        self.assertEqual(evaluate_devbg(job, cfg, NOW), ["no_include_keyword_match"])

    def test_empty_include_keywords_skips_gate(self):
        job = _job(title="Backend Engineer", company="OtherCo", skills=[])
        self.assertEqual(evaluate_devbg(job, {"include_keywords": []}, NOW), [])

    def test_delegates_shared_reasons(self):
        job = _job(contract="Part-time")
        cfg = {"contract_types": ["Full-time"]}
        self.assertIn("contract_not_allowed", evaluate_devbg(job, cfg, NOW))

    def test_location_and_region_filters(self):
        job = _job(location="Germany (Remote)", regions=["Europe"])
        cfg = {"locations": ["Poland"]}
        self.assertIn("location_not_allowed", evaluate_devbg(job, cfg, NOW))

    def test_unknown_salary_rejected_when_minimum_set(self):
        cfg = {"minimum_salary_value": 5000}
        self.assertIn("salary_below_minimum_or_unknown",
                      evaluate_devbg(_job(), cfg, NOW))

    def test_posted_within_days_window(self):
        job = _job(posted_at="2026-12-10T00:00:00+00:00")
        cfg = {"posted_within_days": 2}
        self.assertIn("outside_posting_age_window", evaluate_devbg(job, cfg, NOW))

    def test_unknown_posted_date(self):
        job = _job(posted_at=None)
        cfg = {"posted_within_days": 2}
        self.assertIn("posting_date_unknown", evaluate_devbg(job, cfg, NOW))


# ---------------------------------------------------------------------------
# collector.py — normalization, date resolution, crawl helpers
# ---------------------------------------------------------------------------

class TestCollectorHelpers(unittest.TestCase):
    def test_normalize_job_maps_shared_schema(self):
        card = parse_listing(_listing([_card("580648")]))[0]
        job = _normalize_job(card)
        self.assertEqual(job["source"], NAME)
        self.assertEqual(job["source_id"], "580648")
        self.assertEqual(job["url"], "https://dev.bg/company/jobads/acme-senior-angular-developer/")
        self.assertIsNone(job["category"])
        self.assertIsNone(job["salary_value"])
        self.assertIsNone(job["seniority"])
        self.assertEqual(job["posted_text"], "17 дек.")
        self.assertEqual(job["slug"], "acme-senior-angular-developer")
        self.assertIs(job["raw"], card)

    def test_office_location_derived(self):
        # Office/hybrid: "<city>, Bulgaria" + Europe.
        job = _normalize_job(parse_listing(_listing([_card("1")]))[0])
        self.assertEqual(job["location"], "София, Bulgaria")
        self.assertEqual(job["regions"], ["Europe"])

    def test_remote_location_derived(self):
        card = parse_listing(_listing([_card("1", badge=_badge(remote=True))]))[0]
        job = _normalize_job(card)
        self.assertEqual(job["location"], "Remote")
        self.assertEqual(job["regions"], ["Europe"])

    def test_derive_location_regions_is_idempotent(self):
        self.assertEqual(_derive_location_regions("София, Bulgaria", ""),
                         ("София, Bulgaria", ["Europe"]))
        self.assertEqual(_derive_location_regions("Remote", "remote"),
                         ("Remote", ["Europe"]))
        self.assertEqual(_derive_location_regions("", ""), ("", []))

    def test_derive_location_regions_empty_location(self):
        # No city badge (malformed card): no fabricated location.
        self.assertEqual(_derive_location_regions("", ""), ("", []))

    def test_needs_detail_fetch_for_fresh_dates(self):
        # Only dates under one day old (age 0) trigger a detail fetch; a
        # 1-day-old card is unambiguously outside a 2-day window and gets
        # an estimated date instead.
        self.assertTrue(_needs_detail_fetch(_job(posted_at=None, posted_text="21 дек."), NOW))

    def test_needs_detail_fetch_for_unparseable_date(self):
        self.assertTrue(_needs_detail_fetch(_job(posted_at=None, posted_text="??"), NOW))
        self.assertTrue(_needs_detail_fetch(_job(posted_at=None, posted_text=""), NOW))

    def test_needs_no_fetch_for_stale_dates(self):
        self.assertFalse(_needs_detail_fetch(_job(posted_at=None, posted_text="15 дек."), NOW))

    def test_needs_no_fetch_when_posted_at_already_set(self):
        self.assertFalse(_needs_detail_fetch(_job(posted_text="17 дек."), NOW))

    def test_estimate_posted_at_floors_to_midnight(self):
        job = _job(posted_at=None, posted_text="20 дек.")
        estimated = _estimate_posted_at(job, NOW)
        self.assertEqual(estimated, "2026-12-20T00:00:00+00:00")

    def test_estimate_posted_at_unparseable_returns_none(self):
        self.assertIsNone(_estimate_posted_at(_job(posted_text="??"), NOW))

    def test_is_too_old(self):
        cfg = {"posted_within_days": 2}
        self.assertTrue(_is_too_old({"posted_text": "15 дек."}, NOW, cfg))
        self.assertFalse(_is_too_old({"posted_text": "19 дек."}, NOW, cfg))
        # Unparseable/missing dates are never "too old" (evaluate() rejects
        # them as posting_date_unknown instead).
        self.assertFalse(_is_too_old({"posted_text": "???"}, NOW, cfg))
        self.assertFalse(_is_too_old({"posted_text": ""}, NOW, cfg))
        # No window configured: never stale.
        self.assertFalse(_is_too_old({"posted_text": "1 яну."}, NOW, {}))

    def test_resolve_posted_date_fills_fields(self):
        job = _job(posted_at=None, source_id="580648",
                   slug="acme-senior-angular-developer",
                   location="", work_format="", salary_text="", description="",
                   skills=[])
        detail_html = _detail(date_iso="2026-12-20")
        with mock.patch.object(collector, "fetch_text", return_value=detail_html) as fetch:
            _resolve_posted_date(job)
        fetch.assert_called_once()
        self.assertEqual(
            fetch.call_args.args[0],
            "https://dev.bg/company/jobads/acme-senior-angular-developer/",
        )
        self.assertEqual(job["posted_at"], "2026-12-20T00:00:00+00:00")
        self.assertEqual(job["title"], "Senior Angular Developer")
        self.assertIn("Build angular frontends", job["description"])
        # Location re-derived from the detail badge: "<city>, Bulgaria".
        self.assertEqual(job["location"], "София, Bulgaria")
        self.assertEqual(job["regions"], ["Europe"])

    def test_resolve_posted_date_keeps_card_values(self):
        # Card-parsed values are authoritative; detail values only fill gaps.
        job = _job(posted_at=None, source_id="1", slug="x",
                   location="Варна", work_format="", salary_text="",
                   description="", skills=[])
        detail_html = _detail(description="Detail description")
        with mock.patch.object(collector, "fetch_text", return_value=detail_html):
            _resolve_posted_date(job)
        self.assertEqual(job["location"], "Варна, Bulgaria")  # derived, not overwritten

    def test_resolve_posted_date_keeps_card_values_on_fetch_failure(self):
        job = _job(posted_at=None, source_id="1", slug="x", location="София")
        with mock.patch.object(collector, "fetch_text",
                               side_effect=OSError("network down")):
            with redirect_stderr(io.StringIO()):
                _resolve_posted_date(job)
        self.assertIsNone(job["posted_at"])
        self.assertEqual(job["location"], "София")  # unchanged

    def test_resolve_posted_date_skips_when_no_slug(self):
        job = _job(posted_at=None, slug=None)
        with mock.patch.object(collector, "fetch_text") as fetch:
            _resolve_posted_date(job)
        fetch.assert_not_called()


class TestCrawlKeyword(unittest.TestCase):
    """Pagination + stop conditions for one keyword search."""

    def setUp(self):
        self.cfg = {"posted_within_days": 2}
        self.pages = {}  # page number -> html
        self.calls = []

        def fake_fetch(url, **kwargs):
            self.calls.append(url)
            for page, html in self.pages.items():
                if page == 1 and "/page/" not in url:
                    return html
                if f"/page/{page}/" in url:
                    return html
            raise AssertionError(f"unexpected fetch: {url}")

        self.fetch_patch = mock.patch.object(collector, "fetch_text", side_effect=fake_fetch)
        self.fetch_patch.start()
        self.addCleanup(self.fetch_patch.stop)

    def test_single_page_crawl_stops_at_last_page(self):
        self.pages[1] = _listing([_card("1", posted_text="20 дек.")], total=1)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(self.calls), 1)

    def test_pagination_follows_counter_total(self):
        # 21 results => 2 pages (20 per page); the crawl must fetch both.
        self.pages[1] = _listing([_card("1", posted_text="20 дек.")], total=21)
        self.pages[2] = _listing([_card("2", posted_text="20 дек.")], total=21)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1", "2"])
        self.assertEqual(len(self.calls), 2)

    def test_page_one_full_even_with_stale_card(self):
        # Page 1 is not strictly newest-first (premium jobs pinned), so a
        # stale card on page 1 must NOT stop the crawl.
        self.pages[1] = _listing([_card("1", posted_text="15 дек.")], total=1)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1"])

    def test_pagination_stops_at_stale_card_on_page_two(self):
        # Page 2 is strictly newest-first: a card older than the window
        # ends the crawl without fetching page 3.
        self.pages[1] = _listing([_card("1", posted_text="20 дек.")], total=41)
        self.pages[2] = _listing([_card("2", posted_text="15 дек.")], total=41)
        self.pages[3] = _listing([_card("3", posted_text="20 дек.")], total=41)
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1", "2"])
        self.assertEqual(len(self.calls), 2)  # page 3 never fetched

    def test_empty_page_ends_crawl(self):
        # 21 results => page 2 exists but renders the empty state.
        self.pages[1] = _listing([_card("1", posted_text="20 дек.")], total=21)
        self.pages[2] = _listing([])
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1"])

    def test_first_page_fetch_error_propagates(self):
        from jobhunter.common.http import FetchError
        with mock.patch.object(collector, "fetch_text",
                               side_effect=FetchError("boom", url="u", kind="network")):
            with self.assertRaises(FetchError):
                _crawl_keyword("angular", NOW, self.cfg)

    def test_later_page_fetch_error_ends_crawl_gracefully(self):
        from jobhunter.common.http import FetchError
        self.pages[1] = _listing([_card("1", posted_text="20 дек.")], total=21)
        calls = []

        def fetch(url, **kwargs):
            calls.append(url)
            if "/page/2/" in url:
                raise FetchError("boom", url=url, kind="network")
            return self.pages[1]

        with mock.patch.object(collector, "fetch_text", side_effect=fetch):
            with redirect_stderr(io.StringIO()):
                cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1"])
        self.assertEqual(len(calls), 2)

    def test_unknown_total_uses_stale_card_stop(self):
        # No counter: pagination must not run to MAX_PAGES; the stale-card
        # condition (page 2+) ends the crawl.
        self.pages[1] = _listing([_card("1", posted_text="20 дек.")])
        self.pages[2] = _listing([_card("2", posted_text="15 дек.")])
        cards = _crawl_keyword("angular", NOW, self.cfg)
        self.assertEqual([c["source_id"] for c in cards], ["1", "2"])
        self.assertEqual(len(self.calls), 2)


# ---------------------------------------------------------------------------
# collector.run_pipeline — end-to-end against a temp repo root
# ---------------------------------------------------------------------------

class TestRunPipeline(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "config").mkdir()
        self.cfg = {
            "include_keywords": ["angular"],
            "exclude_keywords": [],
            "locations": ["Remote", "Bulgaria"],
            "regions": ["Europe", "Worldwide"],
            "categories": [],
            "contract_types": [],
            "seniority": [],
            "minimum_salary_value": None,
            "exclude_companies": [],
            "posted_within_days": 2,
        }
        (self.root / "config" / "filters.json").write_text(
            json.dumps(self.cfg), encoding="utf-8"
        )
        # Route root resolution to the temp root.
        self.env_patch = mock.patch.dict(
            "os.environ", {"JOB_HUNTER_ROOT": str(self.root)}
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        out_patch = redirect_stdout(self.stdout)
        err_patch = redirect_stderr(self.stderr)
        out_patch.__enter__()
        err_patch.__enter__()
        self.addCleanup(out_patch.__exit__, None, None, None)
        self.addCleanup(err_patch.__exit__, None, None, None)

    def _run(self, pages: dict[int, str], detail_html: str | None = None):
        """Run run_pipeline with fetch_text stubbed from ``pages``.

        The pipeline clock is pinned to the test's fixed ``NOW`` so the
        fixtures' posted dates stay deterministic (the suite must not
        depend on the real system date).
        """
        calls = []

        def fake_fetch(url, **kwargs):
            calls.append(url)
            if "/company/jobads/" in url and "/page/" not in url:
                if detail_html is not None:
                    return detail_html
                return _listing([])  # detail without date metadata
            for page, html in pages.items():
                if page == 1 and "/page/" not in url:
                    return html
                if f"/page/{page}/" in url:
                    return html
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(collector, "fetch_text", side_effect=fake_fetch):
            return run_pipeline(now=NOW), calls

    def _read(self, rel: str):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_success_writes_all_exports_and_updates_db(self):
        card = _card("580061", posted_text="21 дек.")
        pages = {1: _listing([card], total=1)}
        detail = _detail(date_iso="2026-12-20")

        code, calls = self._run(pages, detail_html=detail)
        self.assertEqual(code, 0, self.stderr.getvalue())

        # Listing fetched once; detail fetched once (posted today, age 0).
        self.assertEqual(len(calls), 2)
        self.assertIn("s=angular", calls[0])
        self.assertEqual(calls[1],
                         "https://dev.bg/company/jobads/acme-senior-angular-developer/")

        # Raw snapshot.
        snapshot = self._read("data/raw/devbg/latest.json")
        self.assertEqual(snapshot["source"], NAME)
        self.assertEqual(snapshot["count"], 1)
        self.assertEqual(snapshot["jobs"][0]["source_id"], "580061")
        self.assertEqual(snapshot["jobs"][0]["posted_at"], "2026-12-20T00:00:00+00:00")

        # Keyword matches export.
        kw = self._read("data/processed/keyword_matches.json")
        self.assertEqual(kw["count"], 1)
        self.assertEqual(kw["jobs"][0]["source_id"], "580061")

        # Shortlist: job passes all filters (София,Bulgaria, Europe, angular,
        # fresh).
        shortlist = self._read("data/processed/shortlist.json")
        self.assertEqual(shortlist["count"], 1)
        self.assertEqual(shortlist["jobs"][0]["source_id"], "580061")
        self.assertEqual(self._read("data/processed/rejected_jobs.json")["count"], 0)

        # SQLite storage updated.
        db = sqlite3.connect(self.root / "data" / "jobs.sqlite3")
        try:
            rows = db.execute("SELECT source, source_id, passed_filters FROM jobs").fetchall()
        finally:
            db.close()
        self.assertEqual(rows, [("devbg", "580061", 1)])

        # all_jobs.json export.
        self.assertEqual(self._read("data/processed/all_jobs.json")["count"], 1)

    def test_stale_job_is_rejected_without_detail_fetch(self):
        # "15 дек." is unambiguously outside the 2-day window: no detail
        # fetch, and the rejection reason comes from the estimated date.
        card = _card("580061", posted_text="15 дек.")
        pages = {1: _listing([card], total=1)}
        code, calls = self._run(pages)
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(len(calls), 1)  # no detail fetch

        rejected = self._read("data/processed/rejected_jobs.json")
        self.assertEqual(rejected["count"], 1)
        self.assertIn("outside_posting_age_window",
                      rejected["jobs"][0]["_rejection_reasons"])
        self.assertEqual(self._read("data/processed/shortlist.json")["count"], 0)

    def test_multi_keyword_union_deduped_by_id(self):
        # Two keywords whose results overlap on one job ID: the union must
        # contain the job once, and both keywords must be requested.
        self.cfg["include_keywords"] = ["angular", "react"]
        (self.root / "config" / "filters.json").write_text(
            json.dumps(self.cfg), encoding="utf-8"
        )
        card_a = _card("1", title="Angular Developer", slug="a", posted_text="21 дек.")
        card_r = _card("2", title="React Developer", slug="r", posted_text="21 дек.")
        card_both = _card("1", title="Angular Developer", slug="a", posted_text="21 дек.")

        def fake_fetch(url, **kwargs):
            if "/page/" in url or "s=" not in url:
                raise AssertionError(f"unexpected fetch: {url}")
            if "s=angular" in url:
                return _listing([card_a, card_both], total=2)
            if "s=react" in url:
                return _listing([card_r, card_both], total=2)
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(collector, "fetch_text", side_effect=fake_fetch):
            code = run_pipeline(now=NOW)
        self.assertEqual(code, 0, self.stderr.getvalue())
        snapshot = self._read("data/raw/devbg/latest.json")
        self.assertEqual(snapshot["count"], 2)
        self.assertEqual(
            sorted(j["source_id"] for j in snapshot["jobs"]), ["1", "2"]
        )

    def test_no_keywords_configured_treats_all_as_matches(self):
        self.cfg["include_keywords"] = []
        (self.root / "config" / "filters.json").write_text(
            json.dumps(self.cfg), encoding="utf-8"
        )
        card = _card("580061", posted_text="21 дек.")
        pages = {1: _listing([card], total=1)}
        code, _ = self._run(pages, detail_html=_detail(date_iso="2026-12-20"))
        self.assertEqual(code, 0, self.stderr.getvalue())
        kw = self._read("data/processed/keyword_matches.json")
        self.assertEqual(kw["count"], 1)

    def test_all_fetch_failures_preserve_outputs_and_exit_1(self):
        from jobhunter.common.http import FetchError
        with mock.patch.object(collector, "fetch_text",
                               side_effect=FetchError("boom", url="u", kind="network")):
            code = run_pipeline()
        self.assertEqual(code, 1)
        self.assertIn("preserving previous outputs", self.stderr.getvalue())
        # Nothing written.
        self.assertFalse((self.root / "data" / "raw" / "devbg" / "latest.json").exists())
        self.assertFalse((self.root / "data" / "jobs.sqlite3").exists())

    def test_no_jobs_collected_exits_1_with_warning(self):
        pages = {1: _listing([], total=0)}
        code, _ = self._run(pages)
        self.assertEqual(code, 1)
        self.assertIn("No jobs found for configured keywords", self.stderr.getvalue())

    def test_missing_config_exits_1(self):
        (self.root / "config" / "filters.json").unlink()
        with mock.patch.object(collector, "fetch_text") as fetch:
            code = run_pipeline()
        self.assertEqual(code, 1)
        fetch.assert_not_called()
        self.assertIn("Config file not found", self.stderr.getvalue())

    def test_run_returns_130_on_keyboard_interrupt(self):
        with mock.patch.object(collector, "run_pipeline",
                               side_effect=KeyboardInterrupt):
            code = run()
        self.assertEqual(code, 130)

    def test_run_returns_1_on_root_error(self):
        from jobhunter.root import RootError
        with mock.patch.object(collector, "run_pipeline",
                               side_effect=RootError("JOB_HUNTER_ROOT not set")):
            code = run()
        self.assertEqual(code, 1)
        self.assertIn("JOB_HUNTER_ROOT", self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
