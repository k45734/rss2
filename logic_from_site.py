# -*- coding: utf-8 -*-
#########################################################
# python
import traceback
import re
import os
import io
import threading
import time
from time import sleep
from urllib.parse import urlparse

# third-party
import requests
from lxml import html
from xml.sax.saxutils import unescape

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False

# sjva 공용
from framework import app, db, scheduler, path_data, py_urllib2, py_urllib  # , celery
from framework.job import Job
from framework.util import Util
from system.logic import SystemLogic

# 패키지
from .plugin import logger, package_name
from .model import ModelSetting
#########################################################

# 토렌트퐁 Accept 2개 필요함
headers = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/71.0.3578.98 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7',
    'Referer': '',
    # 'Cookie': 'over18=1'
}


class LogicFromSite(object):
    proxyes = None
    session = requests.Session()
    solver_session = requests.Session()
    cffi_session = None

    # FlareSolverr / 재시도 설정 (타임아웃 방지 및 쿠키/세션 우선)
    flaresolverr_url = os.environ.get('FLARESOLVERR_URL', '').strip()
    flaresolverr_retries = 1
    flaresolverr_timeout_ms = 120000
    flaresolverr_cache_ttl = 600
    http_timeout = 30
    flaresolverr_ua = None
    empty_list_retries = 0
    empty_list_retry_delay = 2.0
    _flaresolverr_applied = False
    _flaresolverr_lock = threading.Lock()
    _flaresolverr_cache = {}  # host -> {'expires': float, 'ua': str, 'cookies': list}
    _host_sessions = {}     # host -> {'session': cffi_session, 'ua': str, 'applied': bool, 'cookie_applied': bool, 'profile_idx': int}
    _impersonate_profiles = ('chrome120', 'chrome116', 'chrome')
    _transient_status_codes = (403, 408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524)

    @staticmethod
    def _get_host(url):
        try:
            return (urlparse(url).hostname or '').lower()
        except Exception:
            return ''

    @staticmethod
    def _create_cffi_session(profile=None):
        if not HAS_CURL_CFFI:
            return None
        profiles = (profile,) if profile else LogicFromSite._impersonate_profiles
        for p in profiles:
            try:
                return cffi_requests.Session(impersonate=p)
            except Exception:
                continue
        return cffi_requests.Session()

    @staticmethod
    def _parse_cookie_pairs(cookie_str):
        pairs = []
        if not cookie_str:
            return pairs
        for part in str(cookie_str).split(';'):
            part = part.strip()
            if not part or '=' not in part:
                continue
            name, value = part.split('=', 1)
            name = name.strip()
            if name:
                pairs.append((name, value.strip()))
        return pairs

    @staticmethod
    def _apply_manual_cookie_to_session(sess, host, cookie_str):
        if sess is None or not cookie_str:
            return False
        applied = False
        for name, value in LogicFromSite._parse_cookie_pairs(cookie_str):
            for kwargs in (
                {'domain': host, 'path': '/'},
                {'path': '/'},
                {},
            ):
                try:
                    sess.cookies.set(name, value, **kwargs)
                    applied = True
                    break
                except Exception:
                    continue
        return applied

    @staticmethod
    def _get_or_create_host_session_locked(host, profile_idx=0):
        entry = LogicFromSite._host_sessions.get(host)
        if entry and entry.get('session') is not None:
            return entry
        profile = LogicFromSite._impersonate_profiles[profile_idx % len(LogicFromSite._impersonate_profiles)]
        sess = LogicFromSite._create_cffi_session(profile)
        entry = {
            'session': sess,
            'ua': None,
            'applied': False,
            'cookie_applied': False,
            'profile_idx': profile_idx,
        }
        LogicFromSite._host_sessions[host] = entry
        LogicFromSite.cffi_session = sess
        return entry

    @staticmethod
    def _reset_host_session_locked(host, clear_cache=False, bump_profile=False):
        entry = LogicFromSite._host_sessions.pop(host, None)
        next_idx = 0
        if entry:
            next_idx = (entry.get('profile_idx', 0) + (1 if bump_profile else 0)) % len(LogicFromSite._impersonate_profiles)
            try:
                if entry.get('session') is not None:
                    entry['session'].close()
            except Exception:
                pass
        if LogicFromSite.cffi_session is not None and (not entry or LogicFromSite.cffi_session is entry.get('session')):
            try:
                LogicFromSite.cffi_session.close()
            except Exception:
                pass
            LogicFromSite.cffi_session = None
        LogicFromSite._flaresolverr_applied = False
        if clear_cache and host:
            LogicFromSite._flaresolverr_cache.pop(host, None)
        return next_idx

    @staticmethod
    def _reset_solver_session_locked():
        try:
            if LogicFromSite.solver_session is not None:
                LogicFromSite.solver_session.close()
        except Exception:
            pass
        LogicFromSite.solver_session = requests.Session()

    @staticmethod
    def _should_use_flaresolverr(site_instance):
        if site_instance is None:
            return False
        info = getattr(site_instance, 'info', None) or {}
        extra = info.get('EXTRA', [])
        return ('USE_FLARESOLVERR' in extra) or bool(info.get('USE_FLARESOLVERR'))

    @staticmethod
    def _extract_title_and_head(html_text):
        if not html_text:
            return '', ''
        title_m = re.search(r'<title[^>]*>(.*?)</title>', html_text, re.S | re.I)
        title_txt = re.sub(r'\s+', ' ', title_m.group(1)).strip() if title_m else ''
        head_txt = re.sub(r'\s+', ' ', html_text[:300]).strip()
        return title_txt[:120], head_txt[:300]

    # 스케줄러에서도 호출할 수 있고, 직접 RSS에서도 호출할 수 있다
    @staticmethod
    def get_list(site_instance, board, query=None, page=1, max_id=0, max_count=999, scheduler_instance=None):
        try:
            LogicFromSite.set_proxy(scheduler_instance)

            max_page = int(page) if page is not None else 1
            xpath_list_tag_name = 'XPATH_LIST_TAG'
            if 'BOARD_LIST' in site_instance.info:
                tmp = board.split('&')[0]
                if tmp in site_instance.info['BOARD_LIST']:
                    xpath_list_tag_name = site_instance.info['BOARD_LIST'][tmp]
            xpath_dict = site_instance.info[xpath_list_tag_name]

            bbs_list = LogicFromSite.__get_bbs_list(
                site_instance, board, max_page, max_id, xpath_dict, is_test=(max_count != 999)
            )
            if not bbs_list:
                return bbs_list or []

            count = 0
            site_flaresolverr_url = site_instance.info.get('FLARESOLVERR_URL')
            use_flaresolverr = LogicFromSite._should_use_flaresolverr(site_instance)
            extra = site_instance.info.get('EXTRA', [])
            has_sleep_5 = 'SLEEP_5' in extra
            delay = site_instance.info.get('DELAY')
            cookie = site_instance.info.get('COOKIE')
            use_selenium = 'USE_SELENIUM' in extra
            selenium_tag = site_instance.info.get('SELENIUM_WAIT_TAG') if use_selenium else None

            for item in bbs_list:
                try:
                    data = LogicFromSite.get_html(
                        item['url'],
                        cookie=cookie,
                        selenium_tag=selenium_tag,
                        flaresolverr_url=site_flaresolverr_url,
                        use_flaresolverr=use_flaresolverr,
                    )
                    if not data:
                        logger.warning('Empty detail HTML for %s', item['url'])
                        item['magnet'] = None
                        continue

                    tree = html.fromstring(data)

                    # Step 2. 마그넷 목록 생성
                    item['magnet'] = LogicFromSite.__get_magnet_list(data, tree, site_instance)

                    # Step 3. 다운로드 목록 생성
                    item['download'] = LogicFromSite.__get_download_list(data, tree, site_instance, item)

                    # Step 4. Torrent_info
                    item['torrent_info'] = LogicFromSite.__get_torrent_info(item['magnet'], scheduler_instance)

                    if has_sleep_5:
                        sleep(5)
                    if delay:
                        sleep(delay)
                except Exception as e:
                    logger.error('Exception:%s', e)
                    logger.error(traceback.format_exc())
                    item['magnet'] = None

                count += 1
                if count >= max_count:
                    break

            return bbs_list
        except Exception as e:
            logger.error('Exception:%s', e)
            logger.error(traceback.format_exc())
            return None

    @staticmethod
    def __extract_list_nodes(tree, raw_xpath, list_tag):
        if 'customer_table' in raw_xpath:
            return tree.xpath("//ul[contains(@class,'customer_table')]/li[ul[contains(@class,'td')]]")
        return tree.xpath(list_tag)

    @staticmethod
    def __get_bbs_list(site_instance, board, max_page, max_id, xpath_dict, is_test=False):
        bbs_list = []
        extra = site_instance.info.get('EXTRA', [])
        index_step = xpath_dict.get('INDEX_STEP', 1)
        index_start = xpath_dict.get('INDEX_START', 1)
        stop_by_maxid = False
        if 'FORCE_FIRST_PAGE' in extra:
            max_page = 1
        cookie = site_instance.info.get('COOKIE')
        site_flaresolverr_url = site_instance.info.get('FLARESOLVERR_URL')
        use_flaresolverr = LogicFromSite._should_use_flaresolverr(site_instance)

        for p in range(max_page):
            if p > 0:
                sleep(0.5)
            url = LogicFromSite.get_board_url(site_instance, board, str(p + 1))
            if not url:
                logger.warning('Invalid board URL for board=%s, page=%s, skip page', board, p + 1)
                continue

            raw_xpath = xpath_dict['XPATH']
            marker_idx = raw_xpath.find('[%s]')
            if marker_idx != -1:
                prefix = raw_xpath[:marker_idx]
                open_brackets = prefix.count('[') - prefix.count(']')
                list_tag = prefix + (']' * max(open_brackets, 0))
            else:
                list_tag = raw_xpath

            logger.debug('list_tag : %s', list_tag)
            logger.debug('Url : %s', url)

            tmp = None
            tree = None
            lists = []
            prev_len = None

            for retry in range(LogicFromSite.empty_list_retries + 1):
                if retry > 0:
                    sleep(LogicFromSite.empty_list_retry_delay)
                    host = LogicFromSite._get_host(url)
                    with LogicFromSite._flaresolverr_lock:
                        LogicFromSite._reset_host_session_locked(host=host, clear_cache=True, bump_profile=True)

                if 'USE_SELENIUM' in extra:
                    from system import SystemLogicSelenium
                    tmp = SystemLogicSelenium.get_pagesoruce_by_selenium(url, list_tag)
                else:
                    tmp = LogicFromSite.get_html(
                        url,
                        cookie=cookie,
                        flaresolverr_url=site_flaresolverr_url,
                        use_flaresolverr=use_flaresolverr,
                    )

                if not tmp:
                    logger.warning('Empty HTML for %s (retry=%s)', url, retry)
                    continue

                tree = html.fromstring(tmp)
                lists = LogicFromSite.__extract_list_nodes(tree, raw_xpath, list_tag)
                cur_len = len(tmp)
                logger.debug('Count : %s (len=%s, retry=%s)', len(lists), cur_len, retry)
                if len(lists) > 0:
                    break

                title_txt, head_txt = LogicFromSite._extract_title_and_head(tmp)
                logger.warning(
                    'Empty XPath retry=%s len=%s title=%r head=%r',
                    retry, cur_len, title_txt, head_txt
                )
                if LogicFromSite._is_challenge_response(200, tmp):
                    logger.warning('Challenge page detected on empty list, stop empty retries')
                    break
                if prev_len is not None and prev_len == cur_len and retry >= 1:
                    logger.warning('Repeated identical empty-list length (%s), stop empty retries', cur_len)
                    break
                prev_len = cur_len

            if not tmp or len(lists) == 0:
                logger.warning('No list nodes for %s after retries, skip page', url)
                continue

            for i in range(index_start, len(lists) + 1, index_step):
                try:
                    if 'customer_table' in raw_xpath:
                        a_tag = lists[i - 1].xpath(".//ul[contains(@class,'td')]/li[contains(@class,'tit')]/a")
                    else:
                        a_tag = tree.xpath(raw_xpath % i)
                        if not a_tag:
                            a_tag = lists[i - 1].xpath(".//a[contains(@href,'/topic/') or contains(@href,'torrent')][1]")

                    a_tag_index = len(a_tag) - 1
                    if a_tag_index == -1:
                        logger.debug('a_tag_index : %s', a_tag_index)
                        continue

                    item = {}
                    if 'TITLE_XPATH' in xpath_dict:
                        if xpath_dict['TITLE_XPATH'].endswith('text()'):
                            logger.debug(a_tag[a_tag_index].xpath(xpath_dict['TITLE_XPATH']))
                            item['title'] = py_urllib.unquote(a_tag[a_tag_index].xpath(xpath_dict['TITLE_XPATH'])[-1]).strip()
                        else:
                            item['title'] = py_urllib.unquote(a_tag[a_tag_index].xpath(xpath_dict['TITLE_XPATH'])[0].text_content()).strip()
                    else:
                        item['title'] = py_urllib.unquote(a_tag[a_tag_index].text_content()).strip()

                    if 'TITLE_SUB' in xpath_dict:
                        item['title'] = re.sub(xpath_dict['TITLE_SUB'][0], xpath_dict['TITLE_SUB'][1], item['title']).strip()

                    if 'TITLE_REGEX' in xpath_dict:
                        match = re.compile(xpath_dict['TITLE_REGEX']).search(item['title'])
                        if match:
                            item['title'] = match.group('title')

                    item['url'] = a_tag[a_tag_index].attrib['href']
                    if 'DETAIL_URL_SUB' in site_instance.info:
                        item['url'] = re.sub(
                            site_instance.info['DETAIL_URL_SUB'][0],
                            site_instance.info['DETAIL_URL_SUB'][1].format(URL=site_instance.info['TORRENT_SITE_URL']),
                            item['url']
                        )

                    if not item['url'].startswith('http'):
                        form = '%s%s' if item['url'].startswith('/') else '%s/%s'
                        item['url'] = form % (site_instance.info['TORRENT_SITE_URL'], item['url'])

                    item['id'] = ''
                    if 'ID_REGEX' in site_instance.info:
                        id_regexs = [site_instance.info['ID_REGEX']]
                    else:
                        id_regexs = [r'wr_id\=(?P<id>\d+)', r'\/(?P<id>\d+)\.html', r'\/(?P<id>\d+)$']

                    for regex in id_regexs:
                        match = re.compile(regex).search(item['url'])
                        if match:
                            item['id'] = match.group('id')
                            break
                    if item['id'] == '':
                        for regex in id_regexs:
                            match = re.compile(regex).search(item['url'].split('?')[0])
                            if match:
                                item['id'] = match.group('id')
                                break
                    if item['id'] == '':
                        topic_match = re.search(r'/topic/(?P<id>\d+)', item['url'])
                        if topic_match:
                            item['id'] = topic_match.group('id')

                    logger.debug('ID : %s, TITLE : %s', item['id'], item['title'])
                    if item['id'].strip() == '':
                        continue

                    if is_test:
                        bbs_list.append(item)
                    else:
                        if 'USING_BOARD_CHAR_ID' in extra:
                            from .model import ModelBbs2
                            entity = ModelBbs2.get(site=site_instance.info['NAME'], board=board, board_char_id=item['id'])
                            if entity is None:
                                bbs_list.append(item)
                                logger.debug('> Append..')
                            else:
                                logger.debug('> exist..')
                        else:
                            try:
                                if 'NO_BREAK_BY_MAX_ID' in extra:
                                    if int(item['id']) <= max_id:
                                        continue
                                    bbs_list.append(item)
                                else:
                                    if int(item['id']) <= max_id:
                                        logger.debug('STOP by MAX_ID(%s)', max_id)
                                        stop_by_maxid = True
                                        break
                                    bbs_list.append(item)
                            except Exception as e:
                                logger.error('Exception:%s', e)
                                logger.error(traceback.format_exc())
                except Exception as e:
                    logger.error('Exception:%s', e)
                    logger.error(traceback.format_exc())
                    logger.error(site_instance.info)
            if stop_by_maxid:
                break
        logger.debug('Last count :%s', len(bbs_list))
        return bbs_list

    # Step 2. 마그넷 목록을 생성한다.
    @staticmethod
    def __get_magnet_list(html_text, tree, site_instance):
        magnet_list = []
        extra = site_instance.info.get('EXTRA', [])
        try:
            if 'MAGNET_REGAX' not in site_instance.info:
                try:
                    link_element = tree.xpath("//a[starts-with(@href,'magnet')]")
                    if link_element:
                        for magnet in link_element:
                            if 'MAGNET_EXIST_ON_LIST' in extra:
                                if magnet.text is None or not magnet.text.startswith('magnet'):
                                    break
                            tmp = (magnet.attrib['href']).lower()[:60]
                            if tmp not in magnet_list:
                                magnet_list.append(tmp)
                    if len(magnet_list) > 3:
                        magnet_list = magnet_list[:3]
                except Exception as e:
                    logger.debug('Exception:%s', e)
                    logger.debug(traceback.format_exc())
            else:
                try:
                    match = re.compile(site_instance.info['MAGNET_REGAX'][0]).findall(html_text)
                    for m in match:
                        tmp = (site_instance.info['MAGNET_REGAX'][1] % m).lower()
                        if tmp not in magnet_list:
                            magnet_list.append(tmp)
                except Exception as e:
                    logger.debug('Exception:%s', e)
                    logger.debug(traceback.format_exc())
            if 'MAGNET_ONLY_ONE_LAST' in extra and magnet_list:
                magnet_list = [magnet_list[-1]]
        except Exception as e:
            logger.debug('Exception:%s', e)
            logger.debug(traceback.format_exc())
        return magnet_list

    # Step 3. 다운로드 목록 생성
    @staticmethod
    def __get_download_list(html_text, tree, site_instance, item):
        download_list = []
        try:
            if 'DOWNLOAD_REGEX' not in site_instance.info:
                return download_list
            tmp = re.compile(site_instance.info['DOWNLOAD_REGEX'], re.MULTILINE).finditer(html_text)
            for t in tmp:
                if t.group('filename').strip() == '':
                    continue
                entity = {}
                entity['link'] = unescape(py_urllib.unquote(t.group('url').strip()).strip())
                logger.debug(entity['link'])
                entity['filename'] = unescape(py_urllib.unquote(t.group('filename').strip()))
                if 'DOWNLOAD_URL_SUB' in site_instance.info:
                    logger.debug(entity['link'])
                    entity['link'] = re.sub(
                        site_instance.info['DOWNLOAD_URL_SUB'][0],
                        site_instance.info['DOWNLOAD_URL_SUB'][1].format(URL=site_instance.info['TORRENT_SITE_URL']),
                        entity['link']
                    ).strip()
                if not entity['link'].startswith('http'):
                    form = '%s%s' if entity['link'].startswith('/') else '%s/%s'
                    entity['link'] = form % (site_instance.info['TORRENT_SITE_URL'], entity['link'])
                if 'FILENAME_SUB' in site_instance.info:
                    entity['filename'] = re.sub(
                        site_instance.info['FILENAME_SUB'][0],
                        site_instance.info['FILENAME_SUB'][1],
                        entity['filename']
                    ).strip()
                exist = any(tt['link'] == entity['link'] for tt in download_list)
                if not exist:
                    if app.config['config']['is_server'] and len(item.get('magnet') or []) > 0:
                        try:
                            ext = os.path.splitext(entity['filename'])[1].lower()
                            if ext in ['.smi', '.srt', '.ass']:
                                if 'USE_SELENIUM' in site_instance.info.get('EXTRA', []):
                                    from system import SystemLogicSelenium
                                    driver = SystemLogicSelenium.get_driver()
                                    driver.get(entity['link'])
                                    time.sleep(10)
                                    files = SystemLogicSelenium.get_downloaded_files()
                                    logger.debug(files)
                                    filename_no_ext = os.path.splitext(entity['filename'].split('/')[-1])
                                    file_index = 0
                                    for idx, value in enumerate(files):
                                        if value.find(filename_no_ext[0]) != -1:
                                            file_index = idx
                                            break
                                    logger.debug('fileindex : %s', file_index)
                                    content = SystemLogicSelenium.get_file_content(files[file_index])
                                    byteio = io.BytesIO(content)
                                else:
                                    resp = LogicFromSite.get_html(
                                        entity['link'],
                                        referer=item['url'],
                                        stream=True,
                                        flaresolverr_url=site_instance.info.get('FLARESOLVERR_URL'),
                                        use_flaresolverr=LogicFromSite._should_use_flaresolverr(site_instance),
                                    )
                                    if resp is None:
                                        continue
                                    byteio = io.BytesIO()
                                    try:
                                        for chunk in resp.iter_content(8192):
                                            byteio.write(chunk)
                                    finally:
                                        resp.close()
                                from tool_expand import ToolExpandDiscord
                                entity['direct_url'] = ToolExpandDiscord.discord_cdn(
                                    byteio=byteio,
                                    filename=entity['filename'],
                                    webhook_url=app.config['DEFINE']['RSS_SUBTITLE_UPLOAD_WEBHOOK'],
                                    content='%s\n<%s>' % (item['title'], item['url'])
                                )
                        except Exception as e:
                            logger.debug('Exception:%s', e)
                            logger.debug(traceback.format_exc())
                    download_list.append(entity)
            return download_list
        except Exception as e:
            logger.debug('Exception:%s', e)
            logger.debug(traceback.format_exc())
        return download_list

    # Step 4. Torrent Info
    @staticmethod
    def __get_torrent_info(magnet_list, scheduler_instance):
        ret = None
        try:
            if scheduler_instance is not None:
                if not scheduler_instance.use_torrent_info:
                    return ret
            else:
                if not ModelSetting.get_bool('use_torrent_info'):
                    return ret

            ret = []
            from torrent_info import Logic as TorrentInfoLogic
            for m in magnet_list:
                logger.debug('Get_torrent_info:%s', m)
                tmp = None
                try:
                    tmp = TorrentInfoLogic.parse_magnet_uri(m, no_cache=True)
                except Exception:
                    logger.debug('Timeout..')
                if tmp is not None:
                    ret.append(tmp)
        except Exception as e:
            logger.debug('Exception:%s', e)
            logger.debug(traceback.format_exc())
        return ret

    @staticmethod
    def get_data(url):
        import ssl
        data = None
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        for _ in range(2):
            try:
                request = py_urllib2.Request(url, headers=headers)
                logger.debug(url)
                data = py_urllib2.urlopen(request, context=ctx, timeout=LogicFromSite.http_timeout).read()
                if data is not None:
                    return data
            except Exception as e:
                logger.debug('Exception:%s', e)
                logger.debug(traceback.format_exc())
            sleep(1)
        return data

    @staticmethod
    def set_proxy(scheduler_instance):
        try:
            flag = False
            proxy_url = ModelSetting.get('proxy_url')

            if scheduler_instance:
                logger.debug('USE_PROXY : %s', scheduler_instance.use_proxy)
                if scheduler_instance.use_proxy:
                    flag = True
            else:
                flag = ModelSetting.get_bool('use_proxy')
            if flag and proxy_url:
                LogicFromSite.proxyes = {
                    'http': proxy_url,
                    'https': proxy_url,
                }
            else:
                LogicFromSite.proxyes = None
        except Exception as e:
            logger.error('Exception:%s', e)
            logger.error(traceback.format_exc())

    @staticmethod
    def _get_flaresolverr_url(site_flaresolverr_url=None):
        if site_flaresolverr_url:
            val = str(site_flaresolverr_url).strip()
            if val:
                return val.rstrip('/')
        if LogicFromSite.flaresolverr_url:
            return LogicFromSite.flaresolverr_url.rstrip('/')
        try:
            val = (ModelSetting.get('flaresolverr_url') or '').strip()
            if val:
                return val.rstrip('/')
        except Exception:
            pass
        return os.environ.get('FLARESOLVERR_URL', '').strip().rstrip('/')

    @staticmethod
    def _is_challenge_response(status_code, text):
        if status_code in LogicFromSite._transient_status_codes:
            return True
        low = (text or '').lower()
        return any(m in low for m in (
            'just a moment...',
            '_cf_chl_opt',
            'challenges.cloudflare.com',
            '/cdn-cgi/challenge-platform/',
        ))

    @staticmethod
    def _solve_with_flaresolverr(url, flaresolverr_url=None):
        solver_base = LogicFromSite._get_flaresolverr_url(flaresolverr_url)
        if not solver_base:
            return None

        payload = {
            'cmd': 'request.get',
            'url': url,
            'maxTimeout': LogicFromSite.flaresolverr_timeout_ms,
        }
        proxy_url = (LogicFromSite.proxyes or {}).get('https') or (LogicFromSite.proxyes or {}).get('http')
        if proxy_url:
            payload['proxy'] = {'url': proxy_url}

        try:
            resp = LogicFromSite.solver_session.post(
                f'{solver_base}/v1',
                json=payload,
                timeout=(LogicFromSite.flaresolverr_timeout_ms / 1000.0) + 15,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get('status') != 'ok':
                raise RuntimeError(data.get('message') or 'FlareSolverr non-ok')
            return data.get('solution') or {}
        except Exception:
            with LogicFromSite._flaresolverr_lock:
                LogicFromSite._reset_solver_session_locked()
            raise

    @staticmethod
    def _apply_flaresolverr_solution_to_host(host, solution, url=None):
        if not solution or not HAS_CURL_CFFI or not host:
            return False
        ua = solution.get('userAgent')
        cookies = solution.get('cookies') or []
        entry = LogicFromSite._get_or_create_host_session_locked(host)
        sess = entry['session']
        if sess is None:
            return False

        applied = False
        for c in cookies:
            name = c.get('name')
            if not name:
                continue
            try:
                sess.cookies.set(
                    name,
                    c.get('value', ''),
                    domain=c.get('domain'),
                    path=c.get('path') or '/',
                )
                applied = True
            except Exception:
                try:
                    sess.cookies.set(name, c.get('value', ''))
                    applied = True
                except Exception:
                    pass

        entry['ua'] = ua
        entry['applied'] = applied
        LogicFromSite.flaresolverr_ua = ua
        LogicFromSite._flaresolverr_applied = applied
        LogicFromSite.cffi_session = sess

        if applied:
            LogicFromSite._flaresolverr_cache[host] = {
                'expires': time.time() + LogicFromSite.flaresolverr_cache_ttl,
                'ua': ua,
                'cookies': cookies,
            }
        return applied

    @staticmethod
    def _try_apply_cached_solution_locked(host, url):
        if not HAS_CURL_CFFI or not host:
            return False
        entry = LogicFromSite._flaresolverr_cache.get(host)
        if not entry or entry.get('expires', 0) <= time.time():
            LogicFromSite._flaresolverr_cache.pop(host, None)
            return False
        host_sess = LogicFromSite._get_or_create_host_session_locked(host)
        if host_sess.get('applied') and host_sess.get('session') is not None:
            LogicFromSite.flaresolverr_ua = host_sess.get('ua')
            LogicFromSite._flaresolverr_applied = True
            LogicFromSite.cffi_session = host_sess['session']
            return True
        return LogicFromSite._apply_flaresolverr_solution_to_host(
            host,
            {'userAgent': entry.get('ua'), 'cookies': entry.get('cookies'), 'url': url},
            url=url,
        )

    @staticmethod
    def _request_with_curl_cffi(
        url,
        referer=None,
        cookie=None,
        max_retries=3,
        retry_delay=0.8,
        flaresolverr_url=None,
        use_flaresolverr=False,
    ):
        if not url:
            raise ValueError('Empty URL for curl_cffi request')

        host = LogicFromSite._get_host(url)
        manual_cookie = (cookie or os.environ.get('TORRENTSEE_COOKIE') or '').strip()
        active_proxies = dict(LogicFromSite.proxyes) if LogicFromSite.proxyes else None

        with LogicFromSite._flaresolverr_lock:
            cached_applied = False
            if use_flaresolverr:
                cached_applied = LogicFromSite._try_apply_cached_solution_locked(host, url)
            host_entry = LogicFromSite._get_or_create_host_session_locked(host)
            sess = host_entry['session']
            if manual_cookie and not host_entry.get('cookie_applied'):
                LogicFromSite._apply_manual_cookie_to_session(sess, host, manual_cookie)
                host_entry['cookie_applied'] = True
            host_ua = host_entry.get('ua') if (use_flaresolverr and cached_applied) else None
            host_applied = bool(host_entry.get('applied')) if use_flaresolverr else False

        req_headers = {}
        if referer:
            req_headers['Referer'] = referer
        if host_ua:
            req_headers['User-Agent'] = host_ua
        if manual_cookie and not host_applied:
            req_headers['Cookie'] = manual_cookie

        kwargs = {
            'headers': req_headers if req_headers else None,
            'verify': False,
            'timeout': LogicFromSite.http_timeout,
        }
        if active_proxies:
            kwargs['proxies'] = active_proxies

        last_err = None
        text = ''
        need_solver = False
        effective_retries = max_retries

        for attempt in range(effective_retries):
            try:
                if sess is None:
                    raise RuntimeError('Session is closed, cannot send request.')
                resp = sess.get(url, **kwargs)
                text = resp.text or ''
                logger.info('HTTP %s (len=%d) %s', resp.status_code, len(text), url)
                if not LogicFromSite._is_challenge_response(resp.status_code, text):
                    return text
                logger.warning('Challenge/Transient (%s, len=%d) on %s', resp.status_code, len(text), url)
                need_solver = True
                with LogicFromSite._flaresolverr_lock:
                    next_idx = LogicFromSite._reset_host_session_locked(
                        host=host,
                        clear_cache=(attempt >= 1),
                        bump_profile=True,
                    )
                    host_entry = LogicFromSite._get_or_create_host_session_locked(host, profile_idx=next_idx)
                    sess = host_entry['session']
                    if manual_cookie:
                        LogicFromSite._apply_manual_cookie_to_session(sess, host, manual_cookie)
                        host_entry['cookie_applied'] = True
                if attempt < effective_retries - 1:
                    sleep(retry_delay * (attempt + 1))
            except Exception as e:
                last_err = e
                need_solver = True
                logger.warning('CURL/EXC attempt %d/%d for %s: %s', attempt + 1, effective_retries, url, e)
                is_closed = 'session is closed' in str(e).lower()
                with LogicFromSite._flaresolverr_lock:
                    next_idx = LogicFromSite._reset_host_session_locked(
                        host=host,
                        clear_cache=False,
                        bump_profile=not is_closed,
                    )
                    host_entry = LogicFromSite._get_or_create_host_session_locked(host, profile_idx=next_idx)
                    sess = host_entry['session']
                    if manual_cookie:
                        LogicFromSite._apply_manual_cookie_to_session(sess, host, manual_cookie)
                        host_entry['cookie_applied'] = True
                if is_closed:
                    try:
                        resp = sess.get(url, **kwargs)
                        text = resp.text or ''
                        logger.info('HTTP-RECOVER %s (len=%d) %s', resp.status_code, len(text), url)
                        if not LogicFromSite._is_challenge_response(resp.status_code, text):
                            return text
                    except Exception as e2:
                        last_err = e2
                        logger.warning('CURL/RECOVER failed for %s: %s', url, e2)
                if attempt < effective_retries - 1:
                    sleep(retry_delay * (attempt + 1))

        solver_url = LogicFromSite._get_flaresolverr_url(flaresolverr_url) if (use_flaresolverr and need_solver) else None
        if solver_url:
            with LogicFromSite._flaresolverr_lock:
                LogicFromSite._reset_host_session_locked(host=host, clear_cache=True, bump_profile=False)
            for attempt in range(1, LogicFromSite.flaresolverr_retries + 1):
                try:
                    sol = LogicFromSite._solve_with_flaresolverr(url, flaresolverr_url=solver_url)
                    sol_html = (sol or {}).get('response') or ''
                    with LogicFromSite._flaresolverr_lock:
                        LogicFromSite._apply_flaresolverr_solution_to_host(host, sol, url=url)
                        host_entry = LogicFromSite._get_or_create_host_session_locked(host)
                        verify_sess = host_entry['session']
                        verify_ua = host_entry.get('ua')

                    if sol_html and not LogicFromSite._is_challenge_response(200, sol_html):
                        return sol_html

                    verify_headers = {}
                    if referer:
                        verify_headers['Referer'] = referer
                    if verify_ua:
                        verify_headers['User-Agent'] = verify_ua

                    verify_kwargs = {
                        'headers': verify_headers if verify_headers else None,
                        'verify': False,
                        'timeout': LogicFromSite.http_timeout,
                    }
                    if active_proxies:
                        verify_kwargs['proxies'] = active_proxies

                    r2 = verify_sess.get(url, **verify_kwargs)
                    text2 = r2.text or ''
                    logger.info('HTTP-FS %s (len=%d) %s', r2.status_code, len(text2), url)
                    if not LogicFromSite._is_challenge_response(r2.status_code, text2):
                        return text2
                except Exception as e:
                    logger.warning(
                        'FlareSolverr retry %d/%d failed for %s: %s',
                        attempt, LogicFromSite.flaresolverr_retries, url, e
                    )
                    with LogicFromSite._flaresolverr_lock:
                        LogicFromSite._reset_host_session_locked(host=host, clear_cache=True, bump_profile=True)
                if attempt < LogicFromSite.flaresolverr_retries:
                    sleep(min(attempt * 1.5, 4))

        if last_err is not None and not text:
            raise last_err
        return text

    @staticmethod
    def get_html(
        url,
        referer=None,
        stream=False,
        cookie=None,
        selenium_tag=None,
        flaresolverr_url=None,
        use_flaresolverr=False,
    ):
        try:
            logger.debug('get_html :%s', url)
            if not url:
                return None if stream else ''
            if selenium_tag:
                from system import SystemLogicSelenium
                data = SystemLogicSelenium.get_pagesoruce_by_selenium(url, selenium_tag)
            elif stream:
                req_headers = headers.copy()
                req_headers['Referer'] = '' if referer is None else referer
                if cookie is not None:
                    req_headers['Cookie'] = cookie

                if LogicFromSite.proxyes:
                    page_content = LogicFromSite.session.get(
                        url,
                        headers=req_headers,
                        proxies=LogicFromSite.proxyes,
                        stream=True,
                        verify=False,
                        timeout=LogicFromSite.http_timeout,
                    )
                else:
                    page_content = LogicFromSite.session.get(
                        url,
                        headers=req_headers,
                        stream=True,
                        verify=False,
                        timeout=LogicFromSite.http_timeout,
                    )
                return page_content
            else:
                if HAS_CURL_CFFI:
                    data = LogicFromSite._request_with_curl_cffi(
                        url,
                        referer=referer,
                        cookie=cookie,
                        max_retries=3,
                        flaresolverr_url=flaresolverr_url,
                        use_flaresolverr=use_flaresolverr,
                    )
                else:
                    req_headers = headers.copy()
                    req_headers['Referer'] = '' if referer is None else referer
                    if cookie is not None:
                        req_headers['Cookie'] = cookie

                    if LogicFromSite.proxyes:
                        page_content = LogicFromSite.session.get(
                            url,
                            headers=req_headers,
                            proxies=LogicFromSite.proxyes,
                            stream=False,
                            verify=False,
                            timeout=LogicFromSite.http_timeout,
                        )
                    else:
                        page_content = LogicFromSite.session.get(
                            url,
                            headers=req_headers,
                            stream=False,
                            verify=False,
                            timeout=LogicFromSite.http_timeout,
                        )
                    logger.info('HTTP-REQ %s (len=%d) %s', page_content.status_code, len(page_content.text or ''), url)
                    data = page_content.text
        except Exception as e:
            logger.error('Exception:%s', e)
            logger.error(traceback.format_exc())
            logger.error('Known..')
            if stream:
                return None
            data = LogicFromSite.get_data(url) or ''
        return data

    @staticmethod
    def get_board_url(site_instance, board, page):
        try:
            if board == 'NONE' or board is None:
                board = ''
            info = getattr(site_instance, 'info', None) or {}
            base_url = (info.get('TORRENT_SITE_URL') or '').rstrip('/')
            rule = info.get('BOARD_URL_RULE')

            board_str = str(board).strip()
            if '&' in board_str:
                parts = board_str.split('&')
            elif ',' in board_str:
                parts = board_str.split(',')
            else:
                parts = [board_str] if board_str else []

            board_name_1 = parts[0].strip() if len(parts) > 0 else ''
            board_name_2 = parts[1].strip() if len(parts) > 1 else ''

            if rule:
                fmt_kwargs = {
                    'URL': base_url,
                    'BOARD': board_str,
                    'BOARD_NAME_1': board_name_1,
                    'BOARD_NAME_2': board_name_2,
                    'PAGE': page,
                }
                for k, v in info.items():
                    if isinstance(v, (str, int, float)) and k not in fmt_kwargs:
                        fmt_kwargs[k] = v

                return re.sub(
                    r'\{([A-Za-z0-9_]+)\}',
                    lambda m: str(fmt_kwargs.get(m.group(1), '')),
                    rule,
                )

            if board_name_1 and board_name_2:
                return f'{base_url}/topic/index?category1={board_name_1},&category{board_name_2}=&page={page}'
            if board_str:
                sep = '&' if '?' in board_str else '?'
                return f'{base_url}/{board_str.lstrip("/")}{sep}page={page}'
            return f'{base_url}/?page={page}'
        except Exception as e:
            logger.error('Exception:%s', e)
            logger.error(traceback.format_exc())
            return None
