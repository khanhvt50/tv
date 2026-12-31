"""Build the Vietnamese IPTV playlists and a matching XMLTV guide. Python 3.11+, curl."""
import gzip
import io
import unicodedata
import json
import re
import subprocess
import time
import hashlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

TZ = timezone(timedelta(hours=7))
HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / 'channels.json').read_text(encoding='utf-8'))
EPG_URL = 'https://raw.githubusercontent.com/khanhvt50/tv/main/epg.xml'
GUIDES = ['https://epg.io.vn/epg.xml.gz', 'https://lichphatsong.io.vn/epg.xml']
FEEDS = ['https://raw.githubusercontent.com/iptv-org/iptv/master/streams/vn.m3u',
         'https://iptv-org.github.io/iptv/countries/vn.m3u']
# Only contact reviewed public TV providers. Never execute content from a feed.
HOSTS = {urlsplit(u).hostname for ch in CONFIG.values() for u in ch['urls']}
HOSTS.update({'s1.canthotv.vn','s2.canthotv.vn','s3.canthotv.vn',
              'liveh12.vtvprime.vn','liveh34.vtvprime.vn','live.baoquangninh.vn'})
XML_TIME = '%Y%m%d%H%M%S %z'


def download(url, limit=16000000, timeout=35, raw=False):
    result = subprocess.run(['curl', '-q', '--fail', '--silent', '--show-error',
        '--max-filesize', str(limit), '--max-time', str(timeout), '--connect-timeout', '7',
        '--proto', '=https', '--location', '--max-redirs', '3', '--compressed', url],
        capture_output=True, timeout=timeout+3, check=True)
    data = result.stdout
    if raw:
        return data
    if data[:2] == b'\x1f\x8b':
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as zipped:
            data = zipped.read(30000001)
    if len(data) > 30000000:
        raise ValueError('Tệp nguồn quá lớn')
    return data


def allowed(url, public=False):
    try:
        u = urlsplit(url)
        return (u.scheme == 'https' and u.hostname in HOSTS and u.port in (None,443,8443)
                and not u.username and not u.password and not u.fragment
                and not re.search(r'[\s\x00-\x1f"<>|\\]', url)
                and (not public or (u.query in ('','ads.xumo_channelId=88896001','network_id=37')
                     and u.path.endswith('.m3u8') and 'eyJ' not in url and len(url)<420)))
    except ValueError:
        return False


def read_hls(url, sample=False):
    """Manually validate redirects. Limit video sampling to a prefix of one segment."""
    for _ in range(4):
        if not allowed(url):
            raise ValueError('Nguồn nằm ngoài danh mục')
        cmd = ['curl', '-q', '-sS', '--proto', '=https', '--connect-timeout','5',
               '--max-time','12', '--fail', '--max-filesize', '12000000' if sample else '524288']
        if sample:
            # Close the pipe early when the origin ignores a range request.
            with subprocess.Popen([*cmd, '-r', '0-196607', '-w', '\n%{response_code}\n%{redirect_url}', url],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as proc:
                data = proc.stdout.read(196608)
                proc.stdout.close()
                proc.wait(timeout=14)
            if len(data)<196608:
                parts=data.rsplit(b'\n',2)
                if len(parts)==3 and parts[1].startswith(b'3') and parts[2]:
                    url=parts[2].decode()
                    continue
                if len(parts)==3 and parts[1] in (b'403',b'451',b'429'):
                    raise subprocess.CalledProcessError(22,['curl'],stderr=parts[1])
            if not valid_video(data):
                raise ValueError('Không có gói video MPEG-TS')
            return data
        result = subprocess.run([*cmd, '-w', '\n%{response_code}\n%{redirect_url}', url],
                                capture_output=True, check=True, timeout=15)
        data, code, redir = result.stdout.rsplit(b'\n', 2)
        if code.startswith(b'3') and redir:
            url = redir.decode()
            continue
        text = data.decode('utf-8-sig').strip()
        if (not text.startswith('#EXTM3U') or '#EXT-X-ENDLIST' in text
                or '#EXT-X-STREAM-DENIED' in text or '#EXT-X-KEY:' in text):
            raise ValueError('Không phải luồng trực tiếp công khai')
        return url, text
    raise ValueError('Quá nhiều chuyển hướng')


def valid_video(data):
    return (len(data) >= 188 * 8 and all(data[i] == 0x47 for i in range(0,188*8,188))
            and re.search(rb'\x00\x00\x01[\xe0-\xef]', data) is not None)


def height_from_sps(data):
    """Read the height from a normal H.264 SPS. No codec or media player is needed."""
    match = re.search(rb'\x00\x00\x01[\x27\x47\x67]', data)
    if not match:
        return 0
    sps = data[match.end():match.end()+100].replace(b'\x00\x00\x03',b'\x00\x00')
    bits = iter(''.join(f'{v:08b}' for v in sps))

    def read(n):
        value = 0
        for _ in range(n):
            value = 2*value + int(next(bits))
        return value

    def code():
        zeros = 0
        while not read(1):
            zeros += 1
            if zeros > 24:
                raise ValueError('SPS')
        return (1<<zeros)-1+read(zeros)

    try:
        profile = read(8)
        read(16)
        code()
        chroma = 1
        if profile in (100,110,122,244,44,83,86,118,128,138,139,134,135):
            chroma = code()
            if chroma == 3:
                read(1)
            code()
            code()
            read(1)
            if read(1):
                return 0
        code()
        poc = code()
        if poc==0:
            code()
        elif poc==1:
            read(1)
            code()
            code()
            for _ in range(min(code(),256)):
                code()
        code()
        read(1)
        code()
        rows = code()+1
        unit = 2-read(1)
        if unit==2:
            read(1)
        read(1)
        crop = 0
        if read(1):
            code()
            code()
            crop = (code()+code()) * (2 if chroma==1 else 1)
        height = unit*(16*rows-crop)
        return height if 120 <= height <= 4320 else 0
    except (StopIteration,ValueError):
        return 0


def inspect_stream(url, last=''):
    started = time.monotonic()
    captions = set()
    declared = 0
    if not allowed(url, public=True):
        return None
    for _ in range(3):
        base, body = read_hls(url)
        captions.update(caption_languages(body))
        items = [s.strip() for s in body.splitlines() if s.strip() and not s.startswith('#')]
        if '#EXTINF:' in body and len(items) >= 2:
            sequence = re.search(r'#EXT-X-MEDIA-SEQUENCE:(\d+)', body)
            marker = (sequence[1] if sequence else '') + '/' + urlsplit(items[-1]).path.split('/')[-1]
            marker = hashlib.sha256(marker.encode()).hexdigest()[:16]
            if marker == last:
                raise ValueError('Luồng không tiến')
            sample = read_hls(urljoin(base, items[-2]), sample=True)
            return {'marker':marker, 'height':height_from_sps(sample) or declared, 'cc': sorted(captions),
                    'ms':round(1000*(time.monotonic()-started)), 'failures':0}
        if '#EXT-X-STREAM-INF:' not in body or not items:
            break
        variants = re.findall(r'#EXT-X-STREAM-INF:([^\r\n]+)\s*\n([^#\r\n]+)', body)
        if not variants:
            break
        def quality(variant):
            m = re.search(r'RESOLUTION=\d+x(\d+)', variant[0])
            return int(m[1]) if m else 0
        best = max(variants, key=quality)
        declared = quality(best)
        url = urljoin(base, best[1].strip())
    raise ValueError('Thiếu phân đoạn')


def entries(text):
    info = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#EXTINF:'):
            info = line
        elif info and line.startswith(('http://','https://')):
            yield dict(re.findall(r'([a-zA-Z0-9-]+)="([^"]*)"', info)), info, line
            info = None



def caption_languages(playlist):
    languages = set()
    for line in playlist.splitlines():
        if line.startswith('#EXT-X-MEDIA:') and re.search('TYPE=(?:CLOSED-CAPTIONS|SUBTITLES)',line):
            lang = re.search(r'LANGUAGE="([^"]+)"',line,re.I)
            if lang:
                code = lang[1].lower().split('-')[0]
                if code in ('eng','en'):
                    languages.add('en')
                elif code in ('vi','vie','vietnamese'):
                    languages.add('vi')
    return languages


def norm(text):
    return re.sub('[^a-z0-9]','',unicodedata.normalize('NFD',text.lower().replace('đ','d')))


def world_host(host):
    return bool(host and host.endswith(('.amagi.tv','.wurl.com','.wurl.tv','.frequency.stream',
        '.akamaized.net','.cloudfront.net','.sofast.tv','.stingray.com','.getaj.net',
        '.cbsivideo.com','.pbskids.org','.nbcuni.com','.otteravision.com','.transmit.live')))


def init_international(saved):
    source = json.loads((HERE/'international.json').read_text(encoding='utf-8'))
    for key,row in source['channels'].items():
        HOSTS.update(row['hosts'])
        CONFIG[key] = dict(row,international=True)
    for key,row in saved.items():
        if key in CONFIG:
            continue
        if row.get('international'):
            HOSTS.update(urlsplit(u).hostname for u in row['urls'] if world_host(urlsplit(u).hostname))
        CONFIG[key]=row
    return source['epg']


def clean_name(info):
    return cleaned(re.split(r'\s*(?:\[|\(\d{3,4}[pi]\))',info.split(',',1)[-1])[0])


def find_english(found, legacy, guide_ids, plex):
    rows = download('https://iptv-org.github.io/iptv/languages/eng.m3u',8000000).decode('utf-8-sig')
    used = {x.split('@')[0] for x in [*CONFIG,*legacy]}
    known_names = {norm(c['name']) for c in CONFIG.values()}
    known_urls = {u for ch in CONFIG.values() for u in ch['urls']}
    accepted = 0
    items = list(entries(rows))
    # Rotate the discovery window, including when individual endpoints stay offline.
    offset = (datetime.now(TZ).date().toordinal()*97) % max(1,len(items))
    for attrs,info,url in items[offset:]+items[:offset]:
        key = attrs.get('tvg-id','')
        host = urlsplit(url).hostname
        if not key or not world_host(host):
            continue
        HOSTS.add(host)
        if not allowed(url,public=True):
            continue
        if key in CONFIG:
            if CONFIG[key].get('international') and url not in CONFIG[key]['urls']:
                found[key].append(url)
            continue
        if key in legacy:
            if url != legacy[key][1]:
                found[key].append(url)
            continue
        name = clean_name(info)
        base = key.split('@')[0]
        suffix = key.split('@')[-1]
        if (accepted>=24 or base in used or norm(name) in known_names or url in known_urls
                or suffix not in ('SD','HD','US','EN') or not re.fullmatch(r'[a-zA-Z0-9.]+@[a-zA-Z0-9]+',key)):
            continue
        group = attrs.get('group-title','').lower().split(';')
        if set(group)&{'xxx','adult','shop','religious','music','legislative','casino','gambling'}:
            continue
        match = plex.get(norm(name)) or plex.get(norm(key.split('.')[0]))
        if not match or match in guide_ids.values():
            continue
        logo = attrs.get('tvg-logo','')
        if not logo.startswith('https://') or not name:
            continue
        CONFIG[key] = dict(name=name,logo=logo,group='Quốc tế',urls=[url],international=True,
                           auto=True,epg=match)
        accepted+=1
        used.add(base)
        known_names.add(norm(name))
        known_urls.add(url)
        guide_ids[key] = match


def discover():
    lookup = {ch['iptv'].casefold()+'.vn': k for k,ch in CONFIG.items() if 'iptv' in ch}
    found = defaultdict(list)
    for source in FEEDS:
        try:
            for attrs, info, url in entries(download(source, 2000000).decode('utf-8-sig')):
                key = lookup.get(attrs.get('tvg-id','').split('@')[0].casefold())
                ref = attrs.get('tvg-id','').split('@')[0]
                if (not key and re.fullmatch(r'[a-zA-Z0-9]+\.vn',ref) and allowed(url,public=True)
                    and not re.search('drm|paid|radio',url,re.I)
                    and not any(url in row['urls'] for row in CONFIG.values())):
                    name = clean_name(info)
                    if not name or norm(name) in {norm(row['name']) for row in CONFIG.values()}:
                        continue
                    key = norm(ref)
                    CONFIG[key] = dict(name=name,logo=attrs.get('tvg-logo',''),group='Việt Nam',
                                       iptv=ref[:-3],urls=[url],auto=True)
                    lookup[ref.casefold()]=key
                if key and allowed(url, public=True) and url not in found[key]:
                    found[key].append(url)
        except Exception as error:
            print('Không đọc được danh mục', urlsplit(source).hostname, type(error).__name__)
    return found


def rank(result, incumbent):
    # Prefer definition unless the HD stream takes several seconds longer.
    # Small time differences should not cause repeated URL changes.
    height = result['height'] or 360
    subtitles = result.get('cc',[])
    return (min(height,2160) - 70*result['ms']/1000 + (110 if incumbent else 0)
            + 60*('en' in subtitles) + 75*('vi' in subtitles))


def select(key, old_url, prev, more):
    options = list(dict.fromkeys(([old_url] if old_url else []) + CONFIG[key]['urls'] + more))
    denied = False
    players = []
    for url in options[:9]:
        if not allowed(url,public=True):
            continue
        try:
            result = inspect_stream(url, prev.get('marker','') if old_url == url else '')
            if result:
                result['streak'] = min(prev.get('streak',0)+1,12) if url==old_url else 1
                players.append((url,result))
        except subprocess.CalledProcessError as error:
            if url==old_url and any(code in (error.stderr or b'') for code in [b'403',b'451',b'429']):
                denied = True
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    # A location restriction on the runner is not proof of a dead channel.
    if denied and old_url and prev.get('height',0)>0:
        if all(r['height']<prev['height'] for u,r in players):
            return old_url, dict(prev, failures=0, restricted=True)
    if players:
        return max(players, key=lambda x:rank(x[1],x[0]==old_url)+x[1]['streak']*5)
    if old_url and denied:
        return old_url, dict(prev, failures=0, restricted=True)
    # Ignore a short-lived outage. A disabled channel is tried again at every run.
    failures = min(prev.get('failures',0) + 1, 3)
    return (old_url if failures < 3 else ''), dict(prev, failures=failures)


def refresh_streams(old, state, discovered):
    def one(k):
        return select(k, old.get(k,''), state.get(k,{}), discovered.get(k,[]))
    with ThreadPoolExecutor(12) as pool:
        results = dict(zip(CONFIG, pool.map(one, CONFIG)))
    current = {k:v[0] for k,v in results.items() if v[0]}
    status = {k:v[1] for k,v in results.items()}
    ok = sum(not s['failures'] and not s.get('restricted') for s in status.values())
    print('Hạn chế theo mạng', sum(bool(s.get('restricted')) for s in status.values()))
    # Never shrink the playlist during a widespread outage or a runner location change.
    if old and ok < len(old)*0.60:
        print('::warning::Nhiều nguồn lỗi cùng lúc. Giữ các kênh cũ, vẫn cập nhật lịch.')
        for k,u in old.items():
            if k in CONFIG and status[k]['failures'] and allowed(u,True):
                current[k] = u
                status[k] = state.get(k,{'failures':1})
    if not current or (not old and ok<10):
        raise RuntimeError('Không đủ nguồn hoạt động để tạo bản đầu')
    print('Đọc được video', ok, '• có trong danh sách', len(current))
    for k,url in current.items():
        if old.get(k) != url:
            print('Đổi nguồn' if k in old else 'Thêm', CONFIG[k]['name'], urlsplit(url).hostname)
    return current, status


def stamp(text):
    return datetime.strptime(text, XML_TIME).astimezone(TZ)


def cleaned(text):
    return ' '.join((text or '').replace('"', '’').split())[:140]


def parse_guide(data, wanted, today):
    root = ET.fromstring(data)
    if root.tag != 'tv':
        raise ValueError('Không phải XMLTV')
    meta, shows = {}, defaultdict(list)
    for ch in root.findall('channel'):
        key = ch.get('id')
        if key in wanted:
            pic = ch.find('icon')
            logo = pic.get('src','') if pic is not None else ''
            if not re.fullmatch(r'https://[a-zA-Z0-9.\-]+/[^\s"<>|]+',logo):
                logo = ''
            meta[key] = (cleaned(ch.findtext('display-name')),logo)
    for p in root.findall('programme'):
        key = p.get('channel')
        if key not in wanted or not (p.findtext('title') or '').strip():
            continue
        try:
            a,b = stamp(p.attrib['start']), stamp(p.attrib['stop'])
        except (KeyError, ValueError):
            continue
        if a < b and b > today-timedelta(days=1) and a < today+timedelta(days=4):
            shows[key].append((a,b,p))
    return meta,shows


def extra_guide(key, today):
    try:
        data = json.loads(download('https://epg.io.vn/api/v1/guide?channel='+key, 5000000))
        if data['channel'] != key:
            return []
        result = []
        for item in data['data']:
            a,b = (datetime.fromisoformat(item[f]).astimezone(TZ) for f in ['start','stop'])
            title = (item.get('title') or '').strip()
            if not title or a>=b or a<today or a>=today+timedelta(days=3):
                continue
            p = ET.Element('programme', channel=key)
            ET.SubElement(p,'title',lang='vi').text = title
            if item.get('description'):
                ET.SubElement(p,'desc',lang='vi').text = item['description']
            result.append((a,b,p))
        return result
    except (ValueError, TypeError, OSError, KeyError, subprocess.SubprocessError):
        return []


def merge_shows(*sources):
    """Prefer fresh data. Only use lower-priority programmes that fit a real gap."""
    chosen = []
    for rows in sources:
        batch = []
        for start,stop,p in sorted(rows,key=lambda r:(r[0],r[1]), reverse=True):
            if batch:
                stop = min(stop,batch[-1][0])
            if start >= stop or any(start < b and stop > a for a,b,_ in chosen):
                continue
            batch.append((start,stop,p))
        chosen.extend(batch)
    return sorted(chosen,key=lambda row:row[0])


def has_gap(rows, now, until):
    end = now
    for a,b,_ in rows:
        if a > end+timedelta(minutes=15):
            break
        end = max(end,b)
        if end >= until:
            return False
    return end < until


SHARE = 'https://epgshare01.online/epgshare01/epg_ripper_VN1.xml.gz'
MYTV = 'https://apigw.mytv.vn/api/v1/channel'
OTHER_SHARE = {'arirang':'Arirang.vn', 'dw':'DW-HD.vn', 'cna':'Channel.News.Asia.HD.vn'}


def share_guide(data, wanted, today):
    # This export labels Vietnamese local wall times with the export server's offset.
    # Guard the conversion against a change of source format using VTV1's news slot.
    root = ET.fromstring(data)
    news = [p.get('start','') for p in root.findall('programme[@channel="VTV1.HD.vn"]')
            if (p.findtext('title') or '').strip().casefold().startswith('thời sự')]
    wall_time = any(t[8:14]=='190000' for t in news)
    if not wall_time and not any(stamp(t).hour==19 and stamp(t).minute==0 for t in news):
        raise ValueError('Không xác nhận được múi giờ EPGShare')
    ids = {CONFIG.get(k,{}).get('share',OTHER_SHARE.get(k)):k for k in wanted}
    doc = ET.Element('tv')
    for node in root:
        attr = 'id' if node.tag=='channel' else 'channel'
        key = ids.get(node.get(attr,''))
        if not key:
            continue
        node.set(attr,key)
        if node.tag=='programme' and wall_time:
            for f in ['start','stop']:
                node.set(f,node.get(f,'')[:14]+' +0700')
        doc.append(node)
    return parse_guide(ET.tostring(doc,encoding='utf-8'),wanted,today)


def mytv_day(key, day):
    number = CONFIG.get(key,{}).get('mytv')
    if not number:
        return []
    try:
        data = json.loads(download(f'{MYTV}/{number}/schedule?date={day.date()}',1000000,15))
        times = {}
        for rec in data['data']['schedule']:
            h,m = map(int,rec['time'].split(':')[:2])
            t = day.replace(hour=h,minute=m)
            title = (rec.get('title') or '').strip()
            if title:
                times[t] = title
        ordered = sorted(times)
        result = []
        for a,b in zip(ordered,ordered[1:]+[day+timedelta(days=1)]):
            if b-a>timedelta(hours=6):
                continue
            node = ET.Element('programme',channel=key)
            ET.SubElement(node,'title',lang='vi').text = times[a]
            result.append((a,b,node))
        return result
    except (ValueError, TypeError, OSError, KeyError, subprocess.SubprocessError):
        return []


def get_programmes(wanted, now):
    today = now.replace(hour=0,minute=0,second=0,microsecond=0)
    old = HERE/'epg.xml'
    previous,saved = {},{}
    if old.exists():
        doc = ET.parse(old)
        for node in doc.getroot():
            attr = 'id' if node.tag=='channel' else 'channel'
            if node.get(attr) in EXTRA_IDS:
                node.set(attr,EXTRA_IDS[node.get(attr)])
        previous,saved = parse_guide(ET.tostring(doc.getroot(),encoding='utf-8'), wanted, today)
    meta = previous.copy()
    feeds = []
    for site in GUIDES:
        try:
            names,rows = parse_guide(download(site,25000000,60), wanted,today)
            if not any(b>now for events in rows.values() for a,b,p in events):
                continue
            for k,(name,logo) in names.items():
                oldname,oldlogo = meta.get(k,('',''))
                if not feeds or k not in meta:
                    meta[k] = (name or oldname, logo or oldlogo)
            feeds.append(rows)
            if all(not has_gap(merge_shows(rows.get(k,[])),now,now+timedelta(hours=6)) for k in wanted):
                break
        except (ValueError, ET.ParseError, OSError, subprocess.SubprocessError) as error:
            print('Không đọc được EPG',urlsplit(site).hostname,type(error).__name__)
    has_vnepg = bool(feeds)
    if has_vnepg:
        print('VNEPG • lịch mới',len(feeds[0]))
    if not has_vnepg or any(not any(b>now for a,b,p in feeds[0].get(k,[])) for k in wanted):
        try:
            names,rows = share_guide(download(SHARE),wanted,today)
            for k,(name,logo) in names.items():
                original,icon = meta.get(k,('',''))
                meta[k] = (original or CONFIG.get(k,{}).get('name') or name,icon or logo)
            print('EPGShare • có chương trình sắp phát',sum(any(b>now for a,b,p in events) for events in rows.values()))
            feeds.append(rows)
        except (ValueError, ET.ParseError, OSError, subprocess.SubprocessError) as error:
            print('Không đọc được EPGShare',type(error).__name__)
    merged = {k:merge_shows(*(f.get(k,[]) for f in feeds)) for k in wanted}
    gaps = [k for k in wanted if has_gap(merged[k],now,now+timedelta(hours=5))]
    if has_vnepg:
        with ThreadPoolExecutor(4) as pool:
            for k,extra in zip(gaps,pool.map(lambda k:extra_guide(k,today),gaps)):
                merged[k] = merge_shows(merged[k], extra)
    missing = [(k,d) for k in wanted if CONFIG.get(k,{}).get('mytv')
               for d in [today,today+timedelta(days=1)]
               if d<now+timedelta(hours=9) and not any(d<=a<d+timedelta(days=1) and b>now
                       for a,b,p in merged[k])]
    if missing:
        fetched = 0
        with ThreadPoolExecutor(4) as pool:
            for (k,d),extra in zip(missing,pool.map(lambda args:mytv_day(*args),missing)):
                if extra:
                    merged[k] = merge_shows(merged[k], extra)
                    fetched += 1
        print('MyTV • bổ sung lịch', fetched)
    for k in wanted:
        merged[k] = merge_shows(merged[k], saved.get(k,[]))
    if not feeds:
        print('::warning::Nguồn XMLTV lỗi. Dùng lịch từng kênh và bản gần nhất.')
    if not any(b>now for events in merged.values() for a,b,p in events):
        raise RuntimeError('Không còn lịch hợp lệ, dừng để bảo toàn bản trước')
    return meta,merged


def output_guide(keys, meta, listings):
    root = ET.Element('tv',{'generator-info-name':'TV Việt','source-info-name':'VNEPG, EPGShare, MyTV'})
    for key in keys:
        name,logo = meta[key]
        ch = ET.SubElement(root,'channel',id=key)
        ET.SubElement(ch,'display-name',lang='vi').text = name
        if logo:
            ET.SubElement(ch,'icon',src=logo)
    for key in keys:
        for a,b,p in listings[key]:
            prog = ET.SubElement(root,'programme',start=a.strftime(XML_TIME),stop=b.strftime(XML_TIME),channel=key)
            for item in ['title','sub-title','desc','category','icon']:
                for child in p.findall(item):
                    if item=='icon':
                        url = child.get('src','')
                        if url.startswith('https://') and url != meta[key][1]:
                            ET.SubElement(prog,'icon',src=url)
                    elif child.text:
                        ET.SubElement(prog,item,lang=child.get('lang','vi')).text = child.text.strip()
    ET.indent(root,space='  ')
    return ET.tostring(root,encoding='utf-8',xml_declaration=True) + b'\n'


# Exact equivalents only. Different country feeds may have different schedules.
EXTRA_IDS = {'ARIRANG':'arirang', 'CNA.sg@SD':'cna', 'CGTN.cn@SD':'cgtn',
             'DW.de@English':'dw', 'CinemaxAsia.sg@HD':'cinemaxhd', 'HBOAsia.sg@HD':'hbohd'}


def keep_extras(text):
    extra = {}
    urls = set()
    for attrs,info,url in entries(text):
        if attrs.get('group-title') not in ('Quốc Tế','Kids'):
            continue
        key = attrs.get('tvg-id','')
        if key in ('K-CINE','CNA') and any(s in url for s in
                ('newidco-rakutenviki-2-eu.rakuten.wurl.tv/2000.m3u8',
                 'd2e1asnsl7br7b.cloudfront.net/7782e205e72f43aeb4a48ec97f66ebbe/index_5.m3u8')):
            continue
        if key and key not in extra and url not in urls:
            extra[key] = (info,url)
            urls.add(url)
    return extra


def international_guides():
    # Country-specific XMLTV files use real UTC offsets. The VN1 correction is local to VN1.
    from functools import lru_cache
    @lru_cache(maxsize=6)
    def load(label):
        if label not in ('PLEX1','SG1','UK1','US2','AU1'):
            raise ValueError('Nguồn lịch chưa hỗ trợ')
        try:
            raw = download(f'https://epgshare01.online/epgshare01/epg_ripper_{label}.xml.gz',
                           16000000,55,raw=True)
            if not raw.startswith(b'\x1f\x8b'):
                raise ValueError('Không phải XMLTV nén')
            return raw
        except Exception as error:
            print('Không tải được lịch', label, type(error).__name__)
            return b''
    return load


def plex_names(catalogue):
    names = {}
    try:
        raw=catalogue('PLEX1')
        if not raw:
            return names
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            for _,node in ET.iterparse(stream):
                if node.tag=='programme':
                    break
                if node.tag=='channel':
                    name=norm(node.findtext('display-name',''))
                    if len(name)>=4:
                        names[name]=['PLEX1',node.get('id')]
    except (OSError,EOFError,ET.ParseError):
        pass
    return names


def english_schedule(catalogue, refs, requested, today):
    lookups=defaultdict(dict)
    collected=defaultdict(list)
    for key,(which,code) in refs.items():
        if key in requested:
            lookups[which][code]=key
    for label,ids in sorted(lookups.items()):
        try:
            raw = catalogue(label)
            if not raw:
                continue
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                for _,p in ET.iterparse(stream):
                    if stream.tell()>160000000:
                        raise ValueError('Tệp EPG quá lớn')
                    if p.tag!='programme':
                        continue
                    k = ids.get(p.get('channel'))
                    if k and (p.findtext('title') or '').strip():
                        try:
                            a = stamp(p.get('start',''))
                            b = stamp(p.get('stop',''))
                            if a<b and b>today and a<today+timedelta(days=3):
                                collected[k].append((a,b,p))
                                continue
                        except ValueError:
                            pass
                    p.clear()
        except (ET.ParseError,EOFError,OSError,ValueError) as error:
            print('Không đọc được',label,type(error).__name__)
    return collected


def produce(streams, state, extras, now, english, refs, catalogue):
    matched = {k:v for k,v in EXTRA_IDS.items() if k in extras or k in english}
    keys = list(streams)+list(matched.values())
    meta,programmes = get_programmes(keys,now)
    for k in keys:
        name,logo = meta.get(k,('',''))
        meta[k] = (name or CONFIG.get(k,{}).get('name') or k,logo or CONFIG.get(k,{}).get('logo',''))
    header = f'#EXTM3U url-tvg="{EPG_URL}" x-tvg-url="{EPG_URL}"'
    lines = [header]
    missing = []
    for number,(k,url) in enumerate(streams.items(),1):
        name,logo = meta[k]
        group = CONFIG[k]['group']
        lines.extend([f'#EXTINF:-1 tvg-id="{k}" tvg-name="{name}" tvg-chno="{number}" tvg-logo="{logo}" group-title="{group}",{name}', url])
        if not any(b>now for a,b,p in programmes[k]):
            missing.append(name)
    today=now.replace(hour=0,minute=0,second=0,microsecond=0)
    requested = list(english)+list(extras)
    fresh = english_schedule(catalogue,refs,requested,today)
    prior = {}
    if (HERE/'epg.xml').exists():
        _,prior = parse_guide((HERE/'epg.xml').read_bytes(), requested, today)
    for k in requested:
        default = programmes.get(matched.get(k,''),[])
        programmes[k]=merge_shows(fresh.get(k,[]),default,prior.get(k,[]))
    def has_info(k):
        return any(b>now for a,b,p in programmes[k])
    count_cc=0
    for k in sorted(english, key=lambda k: (not bool(state[k].get('cc')),not has_info(k),CONFIG[k]['group'],CONFIG[k]['name'])):
        ch = CONFIG[k]
        name,logo = ch['name'],ch['logo']
        group = 'EN • '+ch['group']
        cc = state[k].get('cc',[])
        label = ' [CC '+ '/'.join(c.upper() for c in cc)+']' if cc else ''
        count_cc+=bool(cc)
        meta[k]=(name,logo)
        lines.extend([f'#EXTINF:-1 tvg-id="{k}" tvg-name="{name}" tvg-language="English" tvg-logo="{logo}" group-title="{group}",{name}{label}', english[k]])
    for key,(info,url) in extras.items():
        lines.extend([info,url])
        if key in matched and meta.get(matched[key],('',''))[0]:
            meta[key]=meta[matched[key]]
        else:
            logo = re.search('tvg-logo="([^"]+)"',info)
            meta[key]=(clean_name(info),logo[1] if logo else '')
    full = '\n'.join(lines)+'\n'
    guide = output_guide([*streams,*(k for k in requested if programmes[k])],meta,programmes)
    root = ET.fromstring(guide)
    ids = {c.get('id') for c in root.findall('channel')}
    if not set(streams).issubset(ids) or len(ids)!=len(root.findall('channel')):
        raise RuntimeError('Mã kênh XMLTV không hợp lệ')
    pairs = list(entries(full))
    count = len(streams)+len(requested)
    if (len(pairs)!=count or len({u for _,_,u in pairs})!=count
            or len({a['tvg-id'] for a,_,_ in pairs})!=count):
        raise RuntimeError('Trùng hoặc thiếu kênh')
    print('EPG kênh Việt',len(streams)-len(missing),'/',len(streams),'• tổng số chương trình',len(root.findall('programme')))
    print('Quốc tế chọn lọc',len(english),'• có phụ đề',count_cc,'• có lịch',sum(map(has_info,english)))
    if missing:
        print('::warning::Chưa có lịch mới cho ' + ', '.join(missing))
    print('Tổng số kênh',len(streams)+len(requested))
    report = {'channels':state,'missing_epg':missing,
              'discovered':{k:c for k,c in CONFIG.items() if c.get('auto') and (k in streams or k in english)}}
    files = {'listtv.m3u':full.encode(),'epg.xml':guide,
             'status.json':(json.dumps(report,ensure_ascii=False,indent=2)+'\n').encode()}
    for fn,data in files.items():
        (HERE/fn).write_bytes(data)


def collect():
    old = {}
    saved = {}
    existing = (HERE/'listtv.m3u').read_text(encoding='utf-8')
    if (HERE/'status.json').exists():
        saved = json.loads((HERE/'status.json').read_text(encoding='utf-8'))
    extras = keep_extras(existing)
    catalogue = international_guides()
    refs=init_international(saved.get('discovered',{}))
    for a,_,url in entries(existing):
        key=a.get('tvg-id')
        if key in CONFIG and key not in extras and allowed(url,True):
            old[key]=url
    for k,c in CONFIG.items():
        if c.get('epg'):
            refs[k]=c['epg']
    found=discover()
    try:
        find_english(found,extras,refs,plex_names(catalogue))
    except Exception as error:
        print('Không tải được danh mục tiếng Anh',type(error).__name__)
    streams,status=refresh_streams(old,saved.get('channels',{}),found)
    english={k:u for k,u in streams.items() if CONFIG[k].get('international')}
    vietnam={k:u for k,u in streams.items() if k not in english}
    if len(vietnam)<10 or not english:
        raise RuntimeError('Phát hiện sụt giảm bất thường')
    for k in list(extras):
        if k in streams or extras[k][1] in streams.values():
            del extras[k]
        elif k in found and k not in CONFIG:
            for u in found[k]:
                if u in streams.values() or u in [x[1] for x in extras.values()]:
                    continue
                try:
                    if inspect_stream(u):
                        extras[k]=(extras[k][0],u)
                        break
                except (OSError,ValueError,subprocess.SubprocessError):
                    pass
    return vietnam,status,extras,datetime.now(TZ),english,refs,catalogue


if __name__ == '__main__':
    produce(*collect())
