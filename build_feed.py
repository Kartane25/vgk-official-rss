#!/usr/bin/env python3
"""Generate an image-aware RSS feed of articles linked from the official VGK news page."""
import datetime as dt
import email.utils
import html
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup

SOURCE = 'https://www.nhl.com/goldenknights/news/'
OUT = Path('site/feed.xml')
MAX_ARTICLES = 25
HEADERS = {'User-Agent': 'VGKOfficialNewsRSS/1.0 (+personal feed reader)', 'Accept': 'text/html,application/xhtml+xml'}
NS_MEDIA = 'http://search.yahoo.com/mrss/'
NS_CONTENT = 'http://purl.org/rss/1.0/modules/content/'
ET.register_namespace('media', NS_MEDIA)
ET.register_namespace('content', NS_CONTENT)


def get_soup(session, url):
    response = session.get(url, timeout=30)
    response.raise_for_status()
    return BeautifulSoup(response.text, 'html.parser')


def meta(soup, *names):
    for name in names:
        node = soup.find('meta', attrs={'property': name}) or soup.find('meta', attrs={'name': name})
        if node and node.get('content'):
            return node['content'].strip()
    return ''


def clean_url(url):
    parsed = urlparse(url)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path.rstrip('/'), '', '', ''))


def get_article_links(soup):
    links = []
    seen = set()
    for a in soup.select('a[href]'):
        url = clean_url(urljoin(SOURCE, a['href']))
        p = urlparse(url)
        # Limit to team-owned news articles, excluding category landing pages.
        if p.netloc not in ('nhl.com', 'www.nhl.com'):
            continue
        if not p.path.startswith('/goldenknights/news/'):
            continue
        subpath = p.path[len('/goldenknights/news/'):]
        if not subpath or subpath.startswith('topic/') and subpath.count('/') < 2:
            continue
        if url not in seen:
            seen.add(url)
            links.append(url)
    return links


def parse_date(soup):
    raw = meta(soup, 'article:published_time', 'datePublished', 'pubdate', 'date', 'dateCreated')
    if not raw:
        node = soup.find('time', attrs={'datetime': True})
        raw = node.get('datetime') if node else ''
    if not raw:
        # NHL team articles usually show e.g. 'October 21, 2026'.
        txt = soup.get_text(' ', strip=True)[:4500]
        match = re.search(r'\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+20\d{2}\b', txt)
        raw = match.group(0) if match else ''
    if not raw:
        return None
    try:
        date = dt.datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        try:
            date = dt.datetime.strptime(raw, '%B %d, %Y')
        except ValueError:
            return None
    if date.tzinfo is None:
        date = date.replace(tzinfo=dt.timezone.utc)
    return date


def article_data(session, url):
    soup = get_soup(session, url)
    title = meta(soup, 'og:title', 'twitter:title')
    if not title:
        title = soup.h1.get_text(' ', strip=True) if soup.h1 else ''
    title = re.sub(r'\s*\|\s*(?:Vegas Golden Knights|NHL\.com).*$','',title).strip()
    summary = meta(soup, 'og:description', 'description', 'twitter:description')
    image = meta(soup, 'og:image', 'twitter:image')
    if image:
        image = urljoin(url, html.unescape(image))
    if not summary:
        article = soup.find('article') or soup.find('main')
        if article:
            paragraphs = [p.get_text(' ', strip=True) for p in article.select('p')]
            summary = next((p for p in paragraphs if len(p)>65), '')
    if not image:
        main = soup.find('article') or soup.find('main')
        pic = main.find('img', src=True) if main else None
        if pic:
            image = urljoin(url, pic['src'])
    summary = re.sub(r'\s+', ' ', html.unescape(summary)).strip()[:520]
    if not title:
        return None
    return {'title': title, 'link': url, 'description': summary, 'image': image, 'date': parse_date(soup)}


def stabilize_dates(articles):
    previous = {}
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    if OUT.exists():
        root = ET.parse(OUT).getroot()

        for item in root.findall('./channel/item'):
            guid = item.findtext('guid')
            raw_date = item.findtext('pubDate')

            if guid and raw_date:
                previous[guid] = email.utils.parsedate_to_datetime(
                    raw_date
                ).astimezone(dt.timezone.utc)

    latest = max(
        previous.values(),
        default=dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    )
    for article in articles:
        if 'Morning Skate Report: Dec. 8, 2026' in article['title']:
            if article['link'] in previous:
                if previous[article['link']].date() == dt.date(2026, 12, 7):
                    previous.pop(article['link'])
    new_articles = []

    for article in articles:
        if article['link'] in previous:
            article['date'] = previous[article['link']]
        else:
            new_articles.append(article)

    new_articles.sort(
        key=lambda a: a['date'] or now
    )

    if not previous:
        for article in new_articles:
            article['date'] = min(article['date'] or now, now)
        return

    next_date = max(
        latest + dt.timedelta(seconds=1),
        now - dt.timedelta(seconds=len(new_articles) - 1)
    )

    for article in new_articles:
        if next_date > now:
            raise RuntimeError(
                'Waiting for available RSS timestamps; retry next run.'
            )

        article['date'] = next_date
        next_date += dt.timedelta(seconds=1)


def build():
    session = requests.Session()
    session.headers.update(HEADERS)
    homepage = get_soup(session, SOURCE)
    urls = get_article_links(homepage)

    if not urls:
        raise RuntimeError('No VGK news links discovered.')

    print(f'Found {len(urls)} candidate news links')

    for url in urls:
        print(f'DISCOVERED: {url}')

    articles = []

    for url in urls[:45]:
        try:
            item = article_data(session, url)
            if item:
                articles.append(item)
            else:
                print(f'SKIPPED - No title: {url}')
        except requests.RequestException as exc:
            print(f'Skipped {url}: {exc}')

        if len(articles) >= MAX_ARTICLES:
            break

    if not articles:
        raise RuntimeError('No articles parsed; refusing to publish an empty RSS feed.')

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=48)

    previous_urls = set()

    if OUT.exists():
        root = ET.parse(OUT).getroot()
        previous_urls = {
            item.findtext('guid')
            for item in root.findall('./channel/item')
        }

    eligible_articles = []

    for a in articles:
        if a['link'] in previous_urls:
            eligible_articles.append(a)
            print(f'EXISTING: {a["title"]}')

        elif a['date'] is None:
            print(f'REJECTED - Missing date: {a["title"]}')

        elif a['date'] < cutoff:
            print(f'REJECTED - Old date: {a["title"]} | {a["date"]}')

        else:
            eligible_articles.append(a)
            print(f'NEW ARTICLE: {a["title"]} | {a["date"]}')

    articles = eligible_articles

    if not articles:
        print('No eligible articles found; preserving previous RSS feed.')
        return

    stabilize_dates(articles)
    articles.sort(key=lambda a: a['date'], reverse=True)

    rss = ET.Element('rss', {'version': '2.0'})
    channel = ET.SubElement(rss, 'channel')

    for tag, value in [
        ('title', 'Vegas Golden Knights | Official Team News'),
        ('link', SOURCE),
        ('description', 'Official Vegas Golden Knights news, photos and summaries'),
        ('language', 'en-US')
    ]:
        ET.SubElement(channel, tag).text = value

    ET.SubElement(channel, 'lastBuildDate').text = email.utils.format_datetime(
        dt.datetime.now(dt.timezone.utc)
    )

    for a in articles:
        item = ET.SubElement(channel, 'item')

        for tag, value in [
            ('title', a['title']),
            ('link', a['link']),
            ('guid', a['link']),
            ('description', a['description'])
        ]:
            el = ET.SubElement(item, tag)
            if tag == 'guid':
                el.set('isPermaLink', 'true')
            el.text = value

        if a['date']:
            ET.SubElement(item, 'pubDate').text = email.utils.format_datetime(a['date'])

        if a['image']:
            ET.SubElement(
                item,
                f'{{{NS_MEDIA}}}content',
                {'url': a['image'], 'medium': 'image'}
            )

            body = (
                '<p>' + html.escape(a['description']) +
                '</p><p><img src="' +
                html.escape(a['image'], quote=True) +
                '" alt="" /></p>'
            )

            ET.SubElement(item, f'{{{NS_CONTENT}}}encoded').text = body

    OUT.parent.mkdir(parents=True, exist_ok=True)

    ET.ElementTree(rss).write(
        OUT,
        encoding='utf-8',
        xml_declaration=True
    )

    print(f'Wrote {len(articles)} articles; {sum(bool(a["image"]) for a in articles)} have image URLs -> {OUT}')


if __name__ == '__main__':
    build()
