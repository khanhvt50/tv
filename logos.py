"""Look up artwork by TV channel ID and feed, then verify that the link is an image."""
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
import json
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


def valid_image(url):
    # Read a bounded prefix, including when a server ignores Range.
    for _ in range(3):
        if not trusted(url):
            return False
        cmd=['curl','-qgsS','--proto','=https','--connect-timeout','4','--max-time','8',
             '--fail','--max-filesize','12000000','-r','0-4095','-w','\n%{response_code}\n%{redirect_url}',url]
        try:
            with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
                data=proc.stdout.read(4096)
                proc.stdout.close()
                proc.wait(timeout=10)
            if image_header(data):
                return True
            parts=data.rsplit(b'\n',2)
            if len(parts)!=3 or not parts[1].startswith(b'3') or not parts[2]:
                return False
            url=parts[2].decode()
        except (OSError,ValueError,subprocess.SubprocessError):
            return False
    return False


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


def resolve(keys, meta, config, previous, download):
    try:
        choices=catalogue(json.loads(download(CATALOGUE,12000000)))
    except (OSError,ValueError,TypeError,subprocess.SubprocessError):
        choices={}
    candidates={}
    for k in keys:
        row=config[k]
        ref=row['iptv']+'.vn' if row.get('iptv') else k
        base=ref.partition('@')[0]
        # Never select another feed's artwork, even if the display names match.
        options=[meta[k][1],row.get('logo',''),previous.get(k,'')]
        options.extend(choices.get(ref,[]))
        if base!=ref:
            options.extend(choices.get(base,[]))
        candidates[k]=[u for u in dict.fromkeys(options) if u and u!=DEFAULT and trusted(u)]
    checks={}
    with ThreadPoolExecutor(6) as pool:
        for k,urls in candidates.items():
            if urls and urls[0] not in checks:
                checks[urls[0]]=pool.submit(valid_image,urls[0])
        for k,urls in candidates.items():
            logo=DEFAULT
            for url in urls:
                if url not in checks:
                    checks[url]=pool.submit(valid_image,url)
                if checks[url].result():
                    logo=url
                    break
            meta[k]=(meta[k][0],logo)
    return [k for k in keys if meta[k][1]==DEFAULT]
