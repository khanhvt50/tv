import unittest
import tempfile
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

    @patch('update.time.sleep')
    @patch('update.inspect_stream')
    def test_repair_and_prefer_fast_hd(self, check, sleep):
        main,backup,alt=app.CONFIG['vtv1hd']['urls'][:3]
        def score(url,last):
            if url==main:
                raise ValueError('down')
            return dict(marker=last+"a",video=last+"b",ms=1500 if url==backup else 1900, height=720 if url==backup else 1080,failures=0)
        check.side_effect=score
        pick,_=app.select('vtv1hd',main,{},[main,backup])
        self.assertEqual(pick,alt)
        self.assertEqual(check.call_count,2*len(app.CONFIG['vtv1hd']['urls']))
        check.side_effect=lambda url,last:dict(marker=last+'a',video=last+'b',ms=300 if url==backup else 3000,height=1080)
        self.assertEqual(app.select('vtv1hd',main,{},[])[0],backup)

    @patch('update.inspect_stream',side_effect=ValueError('down'))
    @patch('update.time.sleep')
    def test_drop_and_recovery(self, sleep, check):
        url=app.CONFIG['vtv1hd']['urls'][0]
        pick,prev=app.select('vtv1hd',url,{},[])
        self.assertEqual(pick,'')
        self.assertEqual(check.call_count,3*len(app.CONFIG['vtv1hd']['urls']))
        self.assertNotIn('height',prev)
        check.side_effect=lambda u,last:dict(height=1080,ms=500,marker=last+'a',video=last+'b')
        self.assertEqual(app.select('vtv1hd','',prev,[])[0],url)

    @patch('builtins.print')
    @patch('update.probe_channels',return_value={})
    def test_runner_outage_aborts_instead_of_publishing_empty_file(self,check,output):
        old={k:ch['urls'][0] for k,ch in app.CONFIG.items() if ch['urls']}
        with self.assertRaises(RuntimeError):
            app.refresh_streams(old,{}, {})

    @patch('update.time.sleep')
    @patch('update.inspect_stream')
    def test_same_run_retry_and_frozen_marker(self, check, sleep):
        url=app.CONFIG['htv5']['urls'][0]
        check.side_effect=[ValueError('down'),dict(height=720,ms=200,marker='a',video='1'),
                           dict(height=720,ms=220,marker='b',video='2')]
        self.assertEqual(app.select('htv5',url,{},[])[0],url)
        check.side_effect=ValueError('stale')
        _,state=app.select('htv5',url,{'marker':'abc'},[])
        self.assertFalse(app.select('htv5','',state,[])[0])
        check.assert_called_with(url,'abc')

    def test_guide_fills_gaps_and_avoids_duplicates(self):
        fresh=[event(0,30,'Tin mới'),event(60,100,'Phim'),event(90,120,'Thể thao')]
        old=[event(0,30,'Tin cũ'),event(30,60,'Thời tiết'),event(35,65,'Không khớp')]
        rows=app.merge_shows(fresh,old)
        self.assertEqual([p.findtext('title') for _,_,p in rows],['Tin mới','Thời tiết','Phim','Thể thao'])
        self.assertEqual(rows[2][1],rows[3][0])
        data=app.output_guide(['vn'],{'vn':('Kênh Việt','')},{'vn':rows})
        self.assertIn(b'+0700',data)
        self.assertEqual(len(ET.fromstring(data).findall('programme[@channel="vn"]')),4)

    def test_legacy_channels_use_the_same_validation(self):
        with patch.dict(app.CONFIG), patch.object(app,'HOSTS',app.HOSTS.copy()):
            app.init_international({})
            key='ArirangTV.kr@World'
            self.assertTrue(app.CONFIG[key]['legacy'])
            with patch('update.inspect_stream',side_effect=ValueError('no video')),patch('update.time.sleep'):
                self.assertFalse(app.select(key,app.CONFIG[key]['urls'][0],{},[])[0])

    @patch.dict(app.VN_CHECKS,domestic={})
    @patch('update.time.sleep')
    @patch('update.inspect_stream',side_effect=app.subprocess.CalledProcessError(22,['curl'],stderr=b'error: 403'))
    def test_no_unverified_stream_when_forbidden(self,check,sleep):
        src=app.CONFIG['vtv2hd']['urls'][0]
        picked,state=app.select('vtv2hd',src,dict(failures=2,height=1080),[])
        self.assertEqual(picked,'')
        self.assertNotIn('restricted',state)

    def test_correct_logo_or_default_and_recovery(self):
        key='Example.us@East'
        original='https://i.imgur.com/west.png'
        correct='https://i.imgur.com/east.png'
        feed=[dict(channel='Example.us',feed='West',url=original,in_use=True)]
        meta={key:('Example','')}
        with tempfile.TemporaryDirectory() as folder, patch('logos.download_image',return_value=Path('tv.png').read_bytes()) as check:
            download=lambda *args:app.json.dumps(feed)
            self.assertEqual(app.logos.resolve([key],meta,{key:{}},{},download,Path(folder),{},100),[key])
            check.assert_not_called()
            self.assertEqual(meta[key][1],app.logos.DEFAULT)
            feed.append(dict(channel='Example.us',feed='East',url=correct,in_use=True))
            self.assertEqual(app.logos.resolve([key],meta,{key:{}},{},download,Path(folder),{},100),[])
            check.assert_called_once_with(correct)
            self.assertEqual(meta[key][1],app.logos.LOCAL+app.logos.path_for(key))
            self.assertFalse(app.logos.trusted('https://i.imgur.com.bad.net/file.png'))
            self.assertFalse(app.logos.image_header(b'<html>no logo</html>'))

    def test_vietnam_wall_time_on_share_export(self):
        data = """<tv><channel id="VTV1.HD.vn"><display-name>VTV1</display-name></channel>
        <programme channel="VTV1.HD.vn" start="20261231190000 -0600" stop="20261231194000 -0600">
        <title>Thời sự</title></programme></tv>"""
        _,rows=app.share_guide(data.encode(),['vtv1hd'],datetime(2026,12,31,tzinfo=app.TZ))
        self.assertEqual(rows['vtv1hd'][0][0].strftime('%H%M %z'),'1900 +0700')

    def test_subtitles_are_not_audio(self):
        text = '''#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,LANGUAGE="vi",NAME="Tiếng Việt"
#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,LANGUAGE="eng",NAME="CC"
#EXT-X-MEDIA:TYPE=SUBTITLES,LANGUAGE="fr",NAME="Français"'''
        self.assertEqual(app.caption_languages(text),{'en'})
        self.assertEqual(app.caption_languages(text+'\n#EXT-X-MEDIA:TYPE=SUBTITLES,LANGUAGE="vi-VN"'),{'en','vi'})

    def test_international_offsets_and_ids(self):
        xml = b'''<tv><programme channel="BBC.us" start="20261231120000 +0000" stop="20261231123000 +0000">
        <title>News</title></programme></tv>'''
        rows=app.english_schedule(lambda label:app.gzip.compress(xml),
                {'bbc':['US2','BBC.us']},['bbc'],datetime(2026,12,31,tzinfo=app.TZ))
        self.assertEqual(rows['bbc'][0][0].hour,19)
        self.assertEqual(len(rows['bbc']),1)

    def test_reject_untrusted_source(self):
        self.assertFalse(app.world_host('www.amagi.tv.invalid'))
        self.assertFalse(app.world_host('127.0.0.1'))
        self.assertTrue(app.world_host('live.amagi.tv'))

    def test_single_playlist(self):
        self.assertEqual([x.name for x in Path('.').glob('*.m3u')],['listtv.m3u'])
        text=Path('listtv.m3u').read_text(encoding='utf-8')
        self.assertIn(app.EPG_URL,text.splitlines()[0])
        pairs=list(app.entries(text))
        self.assertEqual(len(pairs),len({a['tvg-id'] for a,i,u in pairs}))
        self.assertEqual(len(pairs),len({u for a,i,u in pairs}))
        state=app.json.loads(Path('status.json').read_text())['channels']
        for a,info,u in pairs:
            self.assertEqual(a['group-title'],'VN' if 'tvg-chno' in a else 'QT')
            self.assertEqual('[CC ' in info,bool(state[a['tvg-id']].get('cc')))
        self.assertEqual({a['group-title'] for a,_,_ in pairs},{'VN','QT'})
