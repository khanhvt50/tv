"""Look up artwork by TV channel ID and feed, then verify that the link is an image."""
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
import json
import hashlib
import io
from PIL import Image
import re
import subprocess
from urllib.parse import urlsplit

DEFAULT = 'https://raw.githubusercontent.com/khanhvt50/tv/main/tv.png'
CATALOGUE = 'https://iptv-org.github.io/api/logos.json'
HOSTS = set("""
s7729.cdn.mytvnet.vn pickleballtv.com thainguyentv.vn
r2.epg.io.vn i.imgur.com images.pluto.tv upload.wikimedia.org thumb.wikimedia.org
provider-static.plex.tv m.media-amazon.com jiotvimages.cdn.jio.com
xstreamcp-assets-msp.streamready.in spiintl.com encrypted-tbn0.gstatic.com
static.wikia.nocookie.net hebbkx1anhila5yf.public.blob.vercel-storage.com
d2n0069hmnqmmx.cloudfront.net dtil.tmsimg.com image.tmdb.org tv.lovenature.com
i.ibb.co cdn.uc.assets.prezly.com resources.cricket-australia.pulselive.com
raw.githubusercontent.com images.fubo.tv africa24tv.com botflix.tv
cdn.onlineradiobox.com yt3.googleusercontent.com www.freeview.co.uk i.postimg.cc
www.fetchtv.com.au cdn.tvpassport.com d1y2dphb29uhu6.cloudfront.net
""".split())


def trusted(url):
    try:
        p=urlsplit(url)
        return (p.scheme=='https' and p.hostname in HOSTS and p.port in (443,None)
                and not p.username and not p.password and not p.fragment
                and len(url)<650 and 'removed.png' not in p.path
                and not re.search(r'[\s\x00-\x1f"<>|\\{}[\]]',url))
    except (ValueError,TypeError):
        return False


def image_header(data):
    return (data.startswith((b'\x89PNG\r\n\x1a\n',b'\xff\xd8\xff',b'GIF87a',b'GIF89a'))
            or (data[:4]==b'RIFF' and data[8:12]==b'WEBP')
            or re.match(rb'\s*(?:<\?xml[^>]*>\s*)?(?:<!--.*?-->\s*)*<svg[\s>]',data,re.S) is not None)


LOCAL = DEFAULT.rsplit('/',1)[0] + '/logos/'
CACHE_SECONDS = 7*86400


def path_for(key):
    # No part of an external channel ID is used as a filesystem path.
    return hashlib.sha256(key.encode()).hexdigest()[:24]+'.png'


def download_image(url):
    for _ in range(3):
        if not trusted(url) or url.startswith(LOCAL):
            break
        cmd=['curl','-qgsS','--proto','=https','--connect-timeout','4','--max-time','12',
             '--fail','--max-filesize','10000000','-w','\n%{response_code}\n%{redirect_url}',url]
        result=subprocess.run(cmd,capture_output=True,timeout=15,check=True)
        data,code,redirect=result.stdout.rsplit(b'\n',2)
        if code==b'200' and image_header(data):
            return data
        if not code.startswith(b'3') or not redirect:
            break
        url=redirect.decode()
    raise ValueError('Ảnh không hợp lệ')


def png(data):
    """Decode and re-encode only a bounded static image. Do not publish scripts or metadata."""
    if data.lstrip().startswith(b'<'):
        if len(data)>1500000:
            raise ValueError('SVG quá lớn')
        from cairosvg.surface import PNGSurface
        def no_external(*args,**kwargs):
            raise ValueError('SVG tham chiếu tệp ngoài')
        data=PNGSurface.convert(bytestring=data,output_width=400,output_height=240,
                                url_fetcher=no_external,unsafe=False)
    with Image.open(io.BytesIO(data),formats=('PNG','JPEG','GIF','WEBP')) as src:
        w,h=src.size
        if min(w,h)<12 or w*h>16000000:
            raise ValueError('Kích thước logo không phù hợp')
        src.thumbnail((480,320),Image.Resampling.LANCZOS)
        clean=src.convert('RGBA')
        clean.info.clear()
        dest=io.BytesIO()
        clean.save(dest,'PNG')
        return dest.getvalue()


def catalogue(rows):
    choices=defaultdict(list)
    for row in rows:
        if not isinstance(row,dict) or not row.get('in_use') or not trusted(row.get('url','')):
            continue
        key=row.get('channel','')
        if row.get('feed'):
            key+='@'+row['feed']
        choices[key].append(row['url'])
    return choices


def resolve(keys, meta, config, previous, download, directory, cache, now):
    directory.mkdir(exist_ok=True)
    try:
        choices=catalogue(json.loads(download(CATALOGUE,12000000)))
    except (OSError,ValueError,TypeError,subprocess.SubprocessError):
        choices={}
    def one(k):
        name=path_for(k)
        path=directory/name
        record=cache.get(k,{})
        valid=(path.is_file() and not path.is_symlink() and
               hashlib.sha256(path.read_bytes()).hexdigest()==record.get('sha256'))
        if valid and 0<=now-record.get('checked',0)<CACHE_SECONDS:
            return LOCAL+name,record
        row=config[k]
        ref=row['iptv']+'.vn' if row.get('iptv') else k
        base=ref.partition('@')[0]
        options=[meta[k][1],row.get('logo',''),previous.get(k,''),record.get('url','')]
        options.extend(choices.get(ref,[]))
        if base!=ref:
            options.extend(choices.get(base,[]))
        for url in dict.fromkeys(options):
            if not url or url==DEFAULT or url.startswith(LOCAL) or not trusted(url):
                continue
            try:
                data=png(download_image(url))
            except Exception:
                # A malformed or unavailable image must never take down the playlist.
                continue
            if path.is_symlink():
                raise ValueError('Đường dẫn ảnh không hợp lệ')
            path.write_bytes(data)
            return LOCAL+name,dict(url=url,checked=now,sha256=hashlib.sha256(data).hexdigest())
        return (LOCAL+name,record) if valid else (DEFAULT,{})
    with ThreadPoolExecutor(6) as pool:
        for k,(url,record) in zip(keys,pool.map(one,keys)):
            meta[k]=(meta[k][0],url)
            if record:
                cache[k]=record
    return [k for k in keys if meta[k][1]==DEFAULT]
