import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
import update as app


def event(a,b,title):
    el = ET.Element('programme')
    ET.SubElement(el,'title').text = title
    now = datetime(2026,1,1,0,0,tzinfo=app.TZ)
    return now+timedelta(minutes=a),now+timedelta(minutes=b),el


class RefreshTests(unittest.TestCase):
    def test_catalogue(self):
        self.assertEqual(len(app.CONFIG),len({row['iptv'].lower() for row in app.CONFIG.values()}))
        urls = [url for row in app.CONFIG.values() for url in row['urls']]
        self.assertTrue(all(app.allowed(u, public=True) for u in urls))
        self.assertEqual(len(urls),len(set(urls)))

    def test_foreign_url_rejected(self):
        for url in ['http://qpvn.vn/a.m3u8','https://qpvn.vn.example.org/a.m3u8',
                    'https://bad@qpvn.vn/a.m3u8','https://127.0.0.1/a.m3u8',
                    'https://qpvn.vn/a.m3u8?token=1','file:///anything']:
            self.assertFalse(app.allowed(url,public=True))

    def test_filters_html_audio_and_wrong_format(self):
        self.assertFalse(app.valid_video(b'<html>'+b'X'*2000))
        self.assertFalse(app.valid_video((b'G'+bytes(187))*10))

    @patch('update.inspect_stream')
    def test_repair_and_prefer_fast_hd(self, check):
        main,backup,alt=app.CONFIG['vtv1hd']['urls']
        def score(url,last):
            if url==main:
                raise ValueError('down')
            return dict(ms=1500 if url==backup else 1900, height=720 if url==backup else 1080,failures=0)
        check.side_effect=score
        pick,_=app.select('vtv1hd',main,{},[main,backup])
        self.assertEqual(pick,alt)
        self.assertEqual(check.call_count,3)
        check.side_effect=lambda url,last:dict(ms=300 if url==backup else 3000,height=1080)
        self.assertEqual(app.select('vtv1hd',main,{},[])[0],backup)

    @patch('update.inspect_stream',side_effect=ValueError('down'))
    def test_grace_and_recovery(self, check):
        url=app.CONFIG['vtv1hd']['urls'][0]
        prev={}
        for attempt in (1,2,3):
            pick,prev=app.select('vtv1hd',url,prev,[])
            self.assertEqual(pick,url if attempt<3 else '')
        check.side_effect=None
        check.return_value=dict(height=1080,ms=500,failures=0)
        self.assertEqual(app.select('vtv1hd','',prev,[])[0],url)

    @patch('builtins.print')
    @patch('update.select',return_value=('',{'failures':3}))
    def test_runner_outage_keeps_prior_playlist(self,check,output):
        old={k:ch['urls'][0] for k,ch in app.CONFIG.items() if ch['urls']}
        cur,_=app.refresh_streams(old,{}, {})
        self.assertEqual(cur,old)

    def test_guide_fills_gaps_and_avoids_duplicates(self):
        fresh=[event(0,30,'Tin mới'),event(60,100,'Phim'),event(90,120,'Thể thao')]
        old=[event(0,30,'Tin cũ'),event(30,60,'Thời tiết'),event(35,65,'Không khớp')]
        rows=app.merge_shows(fresh,old)
        self.assertEqual([p.findtext('title') for _,_,p in rows],['Tin mới','Thời tiết','Phim','Thể thao'])
        self.assertEqual(rows[2][1],rows[3][0])
        data=app.output_guide(['vn'],{'vn':('Kênh Việt','')},{'vn':rows})
        self.assertIn(b'+0700',data)
        self.assertEqual(len(ET.fromstring(data).findall('programme[@channel="vn"]')),4)

    def test_extra_groups_idempotent(self):
        src=Path('listtv.m3u').read_text(encoding='utf-8')
        extras=app.keep_extras(src)
        raw='\n'.join(x for pair in extras.values() for x in pair)
        self.assertEqual(app.keep_extras(raw),extras)
        self.assertTrue(extras)

    @patch('update.inspect_stream',side_effect=app.subprocess.CalledProcessError(22,['curl'],stderr=b'error: 403'))
    def test_restriction_is_not_removal(self,check):
        src=app.CONFIG['vtv2hd']['urls'][0]
        state=dict(failures=2,height=1080)
        picked,state=app.select('vtv2hd',src,state,[])
        self.assertEqual(picked,src)
        self.assertTrue(state['restricted'])

    def test_vietnam_wall_time_on_share_export(self):
        data = """<tv><channel id="VTV1.HD.vn"><display-name>VTV1</display-name></channel>
        <programme channel="VTV1.HD.vn" start="20261231190000 -0600" stop="20261231194000 -0600">
        <title>Thời sự</title></programme></tv>"""
        _,rows=app.share_guide(data.encode(),['vtv1hd'],datetime(2026,12,31,tzinfo=app.TZ))
        self.assertEqual(rows['vtv1hd'][0][0].strftime('%H%M %z'),'1900 +0700')
