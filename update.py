"""Build a single IPTV playlist and a matching XMLTV guide. Python 3.11+, curl."""
import gzip
import logos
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
VN_CHECKS = json.loads((HERE / 'vn_checks.json').read_text(encoding='utf-8'))
GEO_RESTRICTED = set()
EPG_URL = 'https://raw.githubusercontent.com/khanhvt50/tv/main/epg.xml'
GUIDES = ['https://epg.io.vn/epg.xml.gz', 'https://lichphatsong.io.vn/epg.xml']
FEEDS = ['https://raw.githubusercontent.com/iptv-org/iptv/master/streams/vn.m3u',
         'https://iptv-org.github.io/iptv/countries/vn.m3u',
         'https://iptv-org.github.io/iptv/languages/vie.m3u',
         'https://raw.githubusercontent.com/cuncon150413-cmd/tl-ottiptv/main/VTVGo.m3u',
         'https://raw.githubusercontent.com/khanh71/All-In-One-IPTV/main/http-iptv.m3u',
         'https://raw.githubusercontent.com/kilirushi/iptv/master/vn.m3u',
         'https://raw.githubusercontent.com/IMAN-Py/open-tv-atlas/main/playlists/vie/hd.m3u']
# Only contact reviewed public TV providers. Never execute content from a feed.
HOSTS = {urlsplit(u).hostname for ch in CONFIG.values() for u in ch['urls']}
HOSTS.update({'dethich.pw','livefta.malimarcdn.com','amg01868-amg01868c3-tvbanywhere-us-4491.playouts.now.amagi.tv',
              's1.canthotv.vn','s2.canthotv.vn','s3.canthotv.vn',
              'liveh12.vtvprime.vn','liveh34.vtvprime.vn','live.baoquangninh.vn'})
# Only follow these CDNs during a probe. Their temporary paths must never be published.
MEDIA_HOSTS = {'livecdn-vthcm-bp.vieon.vn'}
DAYS = 7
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
        return (u.scheme == 'https' and (u.hostname in HOSTS or (not public and u.hostname in MEDIA_HOSTS))
                and (u.port in (None,443,8443)
                or (u.hostname.endswith('.worldcast.tv') and u.port in (7443,9443))
                or (u.hostname,u.port) in {('video1.getstreamhosting.com',1936),
                   ('stream.az-multimedia.com',3325), ('tv.mediacp.eu',8081)})
                and not u.username and not u.password and not u.fragment
                and not re.search(r'[\s\x00-\x1f"<>|\\]', url)
                and (not public or (re.fullmatch(r'(?:(?:ads\.xumo_channelId|network_id)=[0-9]{1,12})?',u.query)
                     and u.path.endswith('.m3u8') and 'eyJ' not in url and len(url)<420)))
    except ValueError:
        return False


def read_hls(url, sample=False):
    """Manually validate redirects. Limit video sampling to a prefix of one segment."""
    for _ in range(4):
        if not allowed(url):
            raise ValueError('Nguồn nằm ngoài danh mục')
        cmd = ['curl', '-qg', '-sS', '--proto', '=https', '--connect-timeout','5',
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
                if len(parts)==3 and re.fullmatch(rb'[45][0-9]{2}',parts[1]):
                    raise subprocess.CalledProcessError(22,['curl'],stderr=parts[1])
                if len(parts)!=3 or parts[1] not in (b'200', b'206') or proc.returncode:
                    raise ValueError('Không đọc được phân đoạn')
                data=parts[0]
            if sample in ('video-init','audio-init','fragment'):
                if not valid_mp4(data,sample):
                    raise ValueError('Thiếu dữ liệu fMP4 công khai')
            elif not valid_video(data):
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
                or '#EXT-X-STREAM-DENIED' in text or '#EXT-X-KEY:' in text or '#EXT-X-SESSION-KEY:' in text):
            raise ValueError('Không phải luồng trực tiếp công khai')
        return url, text
    raise ValueError('Quá nhiều chuyển hướng')


def valid_video(data):
    return (len(data) >= 188 * 8 and all(data[i] == 0x47 for i in range(0,188*8,188))
            and re.search(rb'\x00\x00\x01[\xe0-\xef]', data) is not None)


def valid_mp4(data, kind):
    """Inspect complete ISO BMFF headers. Only the final mdat payload may be sampled."""
    pos=0
    header=False
    while pos+8<=len(data):
        size=int.from_bytes(data[pos:pos+4],'big')
        box=data[pos+4:pos+8]
        if size<8:
            return False
        end=pos+size
        if kind=='fragment' and box==b'mdat':
            return header and min(end,len(data))-pos-8>=1504 and (end<=len(data) or len(data)==196608)
        if end>len(data):
            return False
        payload=data[pos+8:end]
        if kind=='fragment':
            if box==b'moof':
                header=b'traf' in payload and b'trun' in payload and b'senc' not in payload
        elif box==b'ftyp':
            header=True
        elif box==b'moov' and header:
            if any(tag in payload for tag in (b'pssh',b'sinf',b'encv',b'enca',b'tenc')):
                return False
            if kind=='audio-init':
                return b'soun' in payload and b'mp4a' in payload
            return b'vide' in payload and any(tag in payload for tag in (b'avc1',b'avc3',b'hvc1',b'hev1',b'av01'))
        pos=end
    return False


def check_mp4_track(base,body,kind):
    # Use the map applying to the penultimate segment, even after a discontinuity.
    init=None
    segments=[]
    for line in body.splitlines():
        if line.startswith('#EXT-X-MAP:'):
            uri=re.search(r'[:,]URI="([^"]+)"',line)
            init=uri[1] if uri and 'BYTERANGE=' not in line else None
        elif line.strip() and not line.startswith('#'):
            segments.append((init,line.strip()))
    if len(segments)<2 or not segments[-2][0] or '#EXTINF:' not in body or '#EXT-X-BYTERANGE:' in body:
        raise ValueError('Thiếu phân đoạn fMP4')
    init,segment=segments[-2]
    read_hls(urljoin(base,init),sample=kind+'-init')
    return read_hls(urljoin(base,segment),sample='fragment')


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
    audio = None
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
            if '#EXT-X-MAP:' in body:
                sample=check_mp4_track(base,body,'video')
                if audio:
                    audio_base,audio_body=read_hls(audio)
                    check_mp4_track(audio_base,audio_body,'audio')
                height=declared
            else:
                sample = read_hls(urljoin(base, items[-2]), sample=True)
                height=height_from_sps(sample) or declared
            return {'marker':marker, 'video':hashlib.sha256(sample).hexdigest()[:16],
                    'height':height, 'cc': sorted(captions),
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
        group=re.search(r'(?:^|,)AUDIO="([^"]+)"',best[0])
        if group:
            tracks=[line for line in body.splitlines() if line.startswith('#EXT-X-MEDIA:')
                    and 'TYPE=AUDIO' in line and f'GROUP-ID="{group[1]}"' in line]
            if tracks:
                track=max(tracks,key=lambda line:'DEFAULT=YES' in line)
                uri=re.search(r'[:,]URI="([^"]+)"',track)
                audio=urljoin(base,uri[1]) if uri else None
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
    HOSTS.update(source['legacy_hosts'])
    for key,row in source['legacy'].items():
        CONFIG.setdefault(key, dict(row,international=True,legacy=True))
    for key,row in saved.items():
        if key in CONFIG:
            continue
        if row.get('international'):
            HOSTS.update(urlsplit(u).hostname for u in row['urls'] if world_host(urlsplit(u).hostname))
        CONFIG[key]=row
    return source['epg']


def clean_name(info):
    return cleaned(re.split(r'\s*(?:\[|\(\d{3,4}[pi]\))',info.split(',',1)[-1])[0])


WORLD_FEEDS = (
    'https://iptv-org.github.io/iptv/index.m3u',
    'https://iptv-org.github.io/iptv/languages/eng.m3u',
    'https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8',
    'https://raw.githubusercontent.com/iptv-org/iptv/master/streams/us.m3u',
    'https://raw.githubusercontent.com/iptv-org/iptv/master/streams/uk.m3u',
    'https://raw.githubusercontent.com/iptv-org/iptv/master/streams/au.m3u',
    'https://raw.githubusercontent.com/iptv-org/iptv/master/streams/ca.m3u',
    'https://raw.githubusercontent.com/nexonic-technologies/nexonic-iptv/main/playlists/languages/en.m3u',
    'https://raw.githubusercontent.com/IMAN-Py/open-tv-atlas/main/playlists/eng/hd.m3u',
    'https://raw.githubusercontent.com/AdeelWajid/iptv_validated_list/main/playlists/languages/eng.m3u',
)


def fetch_world(source):
    try:
        return list(entries(download(source,8000000,22).decode('utf-8-sig')))
    except (ValueError,OSError,subprocess.SubprocessError):
        print('Không đọc được danh mục',source)
        return []


def match_id(key,info):
    if '@' in key:
        return key
    # Never infer regional or timeshifted editions from a bare channel name.
    plain=[k for k in (key+'@SD',key+'@HD') if k in CONFIG]
    if len(plain)==1 and norm(clean_name(info))==norm(CONFIG[plain[0]]['name']):
        return plain[0]
    return ''


def find_replacements(found):
    with ThreadPoolExecutor(4) as pool:
        sources=list(pool.map(fetch_world,WORLD_FEEDS))
    print('Danh mục quốc tế',sum(bool(x) for x in sources),'/',len(sources))
    by_url={u:a.get('tvg-id') for a,i,u in sources[1] if a.get('tvg-id')}
    english=list(sources[1])
    verified=set(by_url.values())
    master={a.get('tvg-id') for a,_,_ in sources[0]}
    used=set(by_url)
    for i,items in enumerate(sources):
        for attrs,info,url in items:
            if 'http-referrer' in info or 'http-user-agent' in info or 'drm' in url.lower():
                continue
            if 'geo-blocked' in info.lower():
                GEO_RESTRICTED.add(fingerprint(url))
            key=attrs.get('tvg-id','')
            if not key or key=='MovieSphereGold.us@WFXT':
                continue
            k=match_id(key,info)
            if not k and by_url.get(url,'').partition('@')[0]==key:
                k=by_url[url]
            try:
                host=urlsplit(url).hostname
            except ValueError:
                continue
            if world_host(host):
                HOSTS.add(host)
            if not allowed(url,True):
                continue
            if CONFIG.get(k,{}).get('international') and url not in CONFIG[k]['urls']:
                found[k].append(url)
            elif i>=2 and k and k not in CONFIG and url not in used and (k in verified or
                    (k in master and attrs.get('tvg-language','').lower() in ('english','en','eng'))):
                english.append((dict(attrs,**{'tvg-id':k}),info,url))
                used.add(url)
    return english


def find_english(found, guide_ids, plex, items):
    used = {x.split('@')[0] for x in CONFIG}
    known_names = {norm(c['name']) for c in CONFIG.values()}
    known_urls = {u for ch in CONFIG.values() for u in ch['urls']}
    accepted = 0
    # Rotate the discovery window, including when individual endpoints stay offline.
    offset = (datetime.now(TZ).date().toordinal()*97) % max(1,len(items))
    for attrs,info,url in items[offset:]+items[:offset]:
        key = attrs.get('tvg-id','')
        try:
            host = urlsplit(url).hostname
        except ValueError:
            continue
        if not key or key=='MovieSphereGold.us@WFXT' or not world_host(host) or 'http-referrer' in info or 'http-user-agent' in info:
            continue
        HOSTS.add(host)
        if not allowed(url,public=True):
            continue
        if key in CONFIG:
            if CONFIG[key].get('international') and url not in CONFIG[key]['urls']:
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
        if not name:
            continue
        CONFIG[key] = dict(name=name,logo=logo if logo.startswith('https://') else '',group='Quốc tế',urls=[url],international=True,
                           auto=True,epg=match)
        accepted+=1
        used.add(base)
        known_names.add(norm(name))
        known_urls.add(url)
        guide_ids[key] = match


def discover():
    lookup = {ch['iptv'].casefold()+'.vn': k for k,ch in CONFIG.items() if 'iptv' in ch}
    found = defaultdict(list)
    with ThreadPoolExecutor(4) as pool:
        feeds=list(pool.map(fetch_world,FEEDS))
    print('Danh mục Việt Nam',sum(bool(x) for x in feeds),'/',len(feeds))
    for source,items in zip(FEEDS,feeds):
        try:
            for attrs,info,url in items:
                if any(token in info for token in ('http-user-agent','http-referrer')) or 'drm' in url.lower():
                    continue
                key = lookup.get(attrs.get('tvg-id','').split('@')[0].casefold())
                ref = attrs.get('tvg-id','').split('@')[0]
                if ref in CONFIG and not CONFIG[ref].get('international'):
                    key=ref
                if key and any(url in c['urls'] for other,c in CONFIG.items() if other!=key):
                    continue
                if (not key and re.fullmatch(r'[a-zA-Z0-9]+\.vn',ref) and norm(ref) not in CONFIG and allowed(url,public=True)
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


WINDOW = 7 * 86400
RETRY_DELAY = 30
BACKUPS = 5


def fingerprint(url):
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def rank(result, incumbent, samples=()):
    """A sample contains UTC time, successful attempt (0 for failure), latency and height."""
    height = result['height'] or 360
    subtitles = result.get('cc', [])
    latency = sorted(ms for _,attempt,ms,_ in samples if attempt)
    median = latency[len(latency)//2] if latency else result['ms']
    delayed = sum((attempt-1)/4 if attempt else 1 for _,attempt,_,_ in samples)
    # A new URL gets a small prior. A long series of drops should outweigh a resolution bump.
    penalty = 900 * (delayed + 0.25) / (len(samples)+2)
    return (min(height,2160) - 0.07*(result['ms']*0.5+median*0.5)
            - penalty + (90 if incumbent else 0)
            + 60*('en' in subtitles) + 75*('vi' in subtitles))


DENIED={'403','451'}
GONE={'404','410'}
RETRIES=3


def failure_kind(codes):
    """Only repeated conclusive failures can invalidate a confirmed VN stream."""
    if len(codes)!=RETRIES:
        return 'unconfirmed'
    if all(code in DENIED for code in codes):
        return 'access_denied'
    if all(code in GONE for code in codes):
        return 'gone'
    if all(code in GONE or code in ('invalid','401') for code in codes):
        return 'invalid'
    return 'unconfirmed'


def excluded_in_vn(key,url):
    # Match the exact endpoint, never ban a whole channel or CDN.
    sid=fingerprint(url)
    if sid in VN_CHECKS['excluded']:
        return True
    return (CONFIG[key].get('international') and sid in GEO_RESTRICTED
            and sid not in VN_CHECKS['available'])


def valid_vn_proof(key,proof,now):
    """Check identity, chronology and playback evidence without expiring it by age."""
    return bool(proof and proof.get('key')==key and not CONFIG.get(key,{}).get('international')
                and proof.get('observed_by')=='independent'
                and 0<proof.get('prior_checked',0)<proof.get('checked',0)<=now
                and proof.get('prior_marker') and proof.get('marker')
                and proof['prior_marker']!=proof['marker']
                and (not proof.get('video') or proof.get('prior_video')!=proof['video']))


def local_proof(key,url,now):
    proof=VN_CHECKS['domestic'].get(fingerprint(url))
    return proof if valid_vn_proof(key,proof,now) else None


def can_retain(key,url,record):
    # Also used by guard.py when reading older, already published snapshots.
    proof=record.get('verified',{})
    if (record.get('url')!=url or not proof.get('checked')
            or record.get('revoked_at',0)>=proof['checked']
            or not proof.get('marker') or proof.get('marker')!=record.get('marker')):
        return False
    if record.get('outcome')=='unconfirmed':
        checks=record.get('checks',[])
        return bool(len(checks)==RETRIES and failure_kind(checks)=='unconfirmed'
                    and record.get('samples') and valid_vn_proof(key,proof,record['samples'][-1][0]))
    if record.get('outcome')!='access_denied' or record.get('error') not in DENIED:
        return False
    # Independent observations require two advancing video segments. For a domestic
    # feed a prior successful probe of this exact URL on Actions also counts.
    if proof.get('observed_by')=='independent':
        return bool(proof.get('prior_marker') and proof['prior_marker']!=proof['marker'])
    return proof.get('observed_by')=='actions' and not CONFIG.get(key,{}).get('international')


def probe_channels(keys, old, state, discovered):
    """Run retry rounds for all channels together so there is no per-channel sleep."""
    now=int(time.time())
    candidates={}
    records={}
    for k in keys:
        prev=state.get(k,{})
        hist={sid:dict(r, samples=[s for s in r['samples'] if now-WINDOW<s[0]<=now])
              for sid,r in prev.get('history',{}).items()}
        # Revocation must survive the rolling latency window, even after a long outage.
        hist={sid:r for sid,r in hist.items() if sid not in VN_CHECKS['excluded']
              and (r['samples'] or r.get('verified')
                   or (r.get('revoked_at') and sid in VN_CHECKS['domestic']))}
        records[k]=hist
        # Recheck a previously working backup even when its catalogue is unavailable.
        options=[old.get(k,'')]+prev.get('backups',[])+CONFIG[k]['urls']+discovered.get(k,[])
        options.extend(r['url'] for r in hist.values() if r.get('url'))
        candidates[k]=[u for u in dict.fromkeys(options) if u and allowed(u,True) and not excluded_in_vn(k,u)]

    errors=defaultdict(list)
    first={}
    def check(item):
        k,url=item
        sid=fingerprint(url)
        prev=state.get(k,{})
        marker=records[k].get(sid,{}).get('marker','')
        if not marker and (sid==prev.get('source') or ('source' not in prev and old.get(k)==url)):
            marker=prev.get('marker','')
        prior=first.get(item)
        if prior:
            marker=prior['marker']
        try:
            result=inspect_stream(url,marker)
            if result and result.get('marker') and result['marker']!=marker and result.get('video'):
                if not prior or result['video']!=prior['video']:
                    return result
            code='invalid'
        except subprocess.CalledProcessError as exc:
            match=re.search(rb'\b([45][0-9]{2})\b',exc.stderr or b'')
            code=match[1].decode() if match else 'network'
        except ValueError:
            code='invalid'
        except (OSError,subprocess.SubprocessError):
            code='network'
        errors[item].append(code)
        return None

    live=defaultdict(dict)
    todo=[(k,url) for k in keys for url in candidates[k]]
    with ThreadPoolExecutor(16) as pool:
        for attempt in range(1,RETRIES+1):
            if not todo:
                break
            if attempt>1:
                time.sleep(RETRY_DELAY)
            for (k,url),result in zip(todo,pool.map(check,todo)):
                if not result:
                    continue
                if (k,url) not in first:
                    first[k,url]=result
                    continue
                prior=first[k,url]
                result['prior_marker']=prior['marker']
                result['prior_video']=prior['video']
                result['ms']=round((prior['ms']+result['ms'])/2)
                # Preserve the existing history scale: 1 means no retries.
                live[k][url]=(attempt-1,result)
            # Open the original URL again, not the transient CDN redirect.
            # Two distinct video samples on the same link are required.
            # Finish the checks on a VN-confirmed URL even if a replacement
            # is already live, so a dead primary cannot reappear on a later 403.
            todo=[(k,u) for k,u in todo if not live[k] or
                  (u not in live[k] and local_proof(k,u,now))]

    results={}
    for k in keys:
        hist=records[k]
        prev=state.get(k,{})
        choices=[]
        retained=[]
        outcomes=set()
        for url in candidates[k]:
            sid=fingerprint(url)
            record=hist.setdefault(sid,{'samples':[]})
            attempt,r=live[k].get(url,(0,{}))
            record['samples'].append([now,attempt,r.get('ms',0),r.get('height',0)])
            record.pop('checks',None)
            if attempt:
                record.pop('error',None)
                record.pop('revoked_at',None)
                record.update(url=url,marker=r.get('marker',''),outcome='live')
                record['verified']=dict(checked=now,observed_by='actions',marker=r['marker'],
                                        prior_marker=r['prior_marker'],video=r['video'],prior_video=r['prior_video'],
                                        height=r['height'],ms=r['ms'],cc=r.get('cc',[]))
                choices.append((rank(r,old.get(k)==url,record['samples']),url,r))
            else:
                codes=(['single_sample'] if (k,url) in first else [])+errors[k,url]
                outcome=failure_kind(codes)
                outcomes.add(outcome)
                record.update(outcome=outcome,error=codes[-1] if codes else 'invalid')
                record.pop('verified',None)
                proof=(local_proof(k,url,now) if len(codes)==RETRIES
                       and outcome in ('access_denied','unconfirmed') else None)
                if proof and record.get('revoked_at',0)<proof['checked']:
                    record.update(url=url,marker=proof['marker'],verified=proof,checks=codes)
                    retained.append((rank(proof,old.get(k)==url),url,proof))
                else:
                    if outcome in ('gone','invalid'):
                        record['revoked_at']=now
                    if not any(s[1] for s in record['samples']):
                        record.pop('url',None)
        if retained and (not choices or all(fingerprint(u) in VN_CHECKS.get('unstable',[]) for _,u,_ in choices)):
            _,url,proof=max(retained,key=lambda x:x[0])
            sid=fingerprint(url)
            results[k]=(url,dict(source=sid,marker=proof['marker'],height=proof['height'],
                ms=proof['ms'],cc=proof.get('cc',[]),history=hist,backups=[],failures=0,
                access='retained',denied=hist[sid]['outcome']=='access_denied',
                http=hist[sid]['error'],last_verified=proof['checked'],
                observed_by=proof['observed_by']))
            continue
        if not choices:
            failed={field:prev[field] for field in ('source','marker') if field in prev}
            failed['denied']='access_denied' in outcomes
            failed['access']=('blocked_unverified' if failed['denied'] else
                              'gone' if outcomes=={'gone'} else 'unavailable')
            if old.get(k):
                failed['source']=fingerprint(old[k])
                if failed['source'] in VN_CHECKS['excluded']:
                    failed['access']='excluded_vn'
            results[k]=('',dict(failed,history=hist,backups=[],failures=prev.get('failures',0)+1))
            continue
        choices.sort(key=lambda x:x[0],reverse=True)
        _,best,r=choices[0]
        # Prefer different providers, then keep other working alternatives.
        hosts={urlsplit(best).hostname}
        independent,others=[],[]
        for _,url,_ in choices[1:]:
            host=urlsplit(url).hostname
            (others if host in hosts else independent).append(url)
            hosts.add(host)
        results[k]=(best,dict(r,source=fingerprint(best),history=hist,failures=0,access="live",
                             backups=(independent+others)[:BACKUPS]))
    return results


def select(key, old_url, prev, more):
    return probe_channels([key],{key:old_url},{key:prev},{key:more})[key]


def refresh_streams(old, state, discovered):
    results=probe_channels(list(CONFIG),old,state,discovered)
    current,seen,names = {},set(),set()
    status = {k:v[1] for k,v in results.items()}
    for k,(url,_) in results.items():
        name=norm(CONFIG[k]['name'])
        if url and url not in seen and name not in names:
            current[k]=url
            seen.add(url)
            names.add(name)
    if not current:
        raise RuntimeError('Không đọc được video từ bất kỳ nguồn nào')
    retained=[k for k in current if status[k].get('access')=='retained']
    print('Giữ nguồn đã xác minh tại Việt Nam',len(retained),', '.join(retained))
    print('Đọc được video',len(current)-len(retained),'• đã gỡ',len(set(old)-set(current)),
          '• nguồn dự phòng dùng được',sum(len(status[k]['backups']) for k in current))
    for k,url in current.items():
        if old.get(k)!=url:
            print('Đổi nguồn' if k in old else 'Thêm',CONFIG[k]['name'],urlsplit(url).hostname)
    return current,status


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
        if a < b and b > today-timedelta(days=1) and a < today+timedelta(days=DAYS):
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
            if not title or a>=b or a<today or a>=today+timedelta(days=DAYS):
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
            if all(not has_gap(merge_shows(rows.get(k,[])),now,today+timedelta(days=3)) for k in wanted):
                break
        except (ValueError, ET.ParseError, OSError, subprocess.SubprocessError) as error:
            print('Không đọc được EPG',urlsplit(site).hostname,type(error).__name__)
    has_vnepg = bool(feeds)
    if has_vnepg:
        print('VNEPG • lịch mới',len(feeds[0]))
    if not has_vnepg or any(has_gap(merge_shows(feeds[0].get(k,[])),now,today+timedelta(days=3)) for k in wanted):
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
    gaps = [k for k in wanted if has_gap(merged[k],now,today+timedelta(days=3))]
    if has_vnepg:
        with ThreadPoolExecutor(4) as pool:
            for k,extra in zip(gaps,pool.map(lambda k:extra_guide(k,today),gaps)):
                merged[k] = merge_shows(merged[k], extra)
    # Keep previously downloaded future programmes. Fill missing days from MyTV.
    # The common public API often has no data beyond tomorrow, so probe days 4–7
    # once per day and avoid requesting dates already present.
    missing=[]
    for k in wanted:
        if not CONFIG.get(k,{}).get('mytv'):
            continue
        for delta in range(DAYS if now.hour<6 else 3):
            d=today+timedelta(days=delta)
            until=d+timedelta(days=1)
            if not any(d<=a<until and b>now for a,b,_ in merged[k]) and (
                    delta==0 or not any(d<=a<until for a,b,_ in saved.get(k,[]))):
                missing.append((k,d))
    missing.sort(key=lambda x:x[1])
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
EXTRA_IDS = {'ArirangTV.kr@World':'arirang', 'CNA.sg@SD':'cna', 'CGTN.cn@SD':'cgtn',
             'DW.de@English':'dw', 'CinemaxAsia.sg@HD':'cinemaxhd', 'HBOAsia.sg@HD':'hbohd'}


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
                            if a<b and b>today and a<today+timedelta(days=DAYS):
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
        lines.extend([f'#EXTINF:-1 tvg-id="{k}" tvg-name="{name}" tvg-chno="{number}" tvg-logo="" group-title="VN",{name}', url])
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
    for k in sorted(english, key=lambda k: (not bool(state[k].get('cc')),not has_info(k),CONFIG[k]['name'].casefold())):
        ch = CONFIG[k]
        name,logo = ch['name'],ch['logo']
        cc = state[k].get('cc',[])
        label = ' [CC '+ '/'.join(c.upper() for c in cc)+']' if cc else ''
        count_cc+=bool(cc)
        meta[k]=(name,logo)
        lines.extend([f'#EXTINF:-1 tvg-id="{k}" tvg-name="{name}" tvg-language="English" tvg-logo="" group-title="QT",{name}{label}', english[k]])
    for key,url in sorted(extras.items(),key=lambda x:CONFIG[x[0]]['name'].casefold()):
        ch=CONFIG[key]
        name,logo=ch['name'],ch['logo']
        meta[key]=(name,logo)
        cc=state[key].get('cc',[])
        label = ' [CC '+ '/'.join(c.upper() for c in cc)+']' if cc else ''
        lines.extend([f'#EXTINF:-1 tvg-id="{key}" tvg-name="{name}" tvg-logo="" group-title="QT",{name}{label}',url])
    previous={a['tvg-id']:a.get('tvg-logo','') for a,_,_ in entries((HERE/'listtv.m3u').read_text())}
    cache=json.loads((HERE/'status.json').read_text()).get('logo_cache',{}) if (HERE/'status.json').exists() else {}
    generic=logos.resolve([*streams,*requested],meta,CONFIG,previous,download,HERE/'logos',cache,int(now.timestamp()))
    print('Logo riêng',len(streams)+len(requested)-len(generic),'• biểu tượng TV',len(generic))
    for i in range(1,len(lines),2):
        key=re.search(r'tvg-id="([^"]+)"',lines[i])[1]
        lines[i]=re.sub(r'tvg-logo="[^"]*"',lambda _:f'tvg-logo="{meta[key][1]}"',lines[i])
    full = '\n'.join(lines)+'\n'
    guide = output_guide([*streams,*(k for k in requested if programmes[k])],meta,programmes)
    root = ET.fromstring(guide)
    ids = {c.get('id') for c in root.findall('channel')}
    if not set(streams).issubset(ids) or len(ids)!=len(root.findall('channel')):
        raise RuntimeError('Mã kênh XMLTV không hợp lệ')
    pairs = list(entries(full))
    count = len(streams)+len(requested)
    if any(a.get('group-title')!=('VN' if a['tvg-id'] in streams else 'QT') for a,_,_ in pairs):
        raise RuntimeError('Kênh sai nhóm VN hoặc QT')
    if (len(pairs)!=count or len({u for _,_,u in pairs})!=count
            or len({a['tvg-id'] for a,_,_ in pairs})!=count):
        raise RuntimeError('Trùng hoặc thiếu kênh')
    print('EPG kênh Việt',len(streams)-len(missing),'/',len(streams),'• tổng số chương trình',len(root.findall('programme')))
    print('Quốc tế chọn lọc',len(english),'• có phụ đề',count_cc,'• có lịch',sum(map(has_info,english)))
    if missing:
        print('::warning::Chưa có lịch mới cho ' + ', '.join(missing))
    print('Tổng số kênh',len(streams)+len(requested))
    retained=[k for k in [*streams,*requested] if state[k].get('access')=='retained']
    report = {'verification':'two_samples','channels':state,'retained':retained,'published':count,'logo_cache':cache,'updated':now.isoformat(),'missing_epg':missing,'generic_logo':generic,
              'discovered':{k:c for k,c in CONFIG.items() if c.get('auto') and (k in streams or k in english or any(s[1] for r in state[k]['history'].values() for s in r['samples']))}}
    files = {'listtv.m3u':full.encode(),'epg.xml':guide,
             'status.json':(json.dumps(report,ensure_ascii=False,separators=(',',':'))+'\n').encode()}
    for fn,data in files.items():
        (HERE/fn).write_bytes(data)


def collect():
    old = {}
    saved = {}
    existing = (HERE/'listtv.m3u').read_text(encoding='utf-8')
    if (HERE/'status.json').exists():
        saved = json.loads((HERE/'status.json').read_text(encoding='utf-8'))
    catalogue = international_guides()
    refs=init_international(saved.get('discovered',{}))
    for channel in saved.get('channels',{}).values():
        for record in channel.get('history',{}).values():
            host=urlsplit(record.get('url','')).hostname
            if world_host(host):
                HOSTS.add(host)
    for a,_,url in entries(existing):
        key=a.get('tvg-id')
        if key in CONFIG and allowed(url,True):
            old[key]=url
    for k,c in CONFIG.items():
        if c.get('epg'):
            refs[k]=c['epg']
    found=discover()
    items=find_replacements(found)
    try:
        find_english(found,refs,plex_names(catalogue),items)
    except Exception as error:
        print('Không tải được danh mục tiếng Anh',type(error).__name__)
    streams,status=refresh_streams(old,saved.get('channels',{}),found)
    extras={k:u for k,u in streams.items() if CONFIG[k].get('legacy')}
    english={k:u for k,u in streams.items() if CONFIG[k].get('international') and k not in extras}
    vietnam={k:u for k,u in streams.items() if not CONFIG[k].get('international')}
    if len(vietnam)<10 or not english:
        raise RuntimeError('Phát hiện lỗi kết nối diện rộng, hủy lần cập nhật này')
    return vietnam,status,extras,datetime.now(TZ),english,refs,catalogue


if __name__ == '__main__':
    from guard import recover,run
    recover(HERE)
    run(HERE)
