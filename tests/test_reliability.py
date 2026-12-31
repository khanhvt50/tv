import gzip
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import call, patch

import guard
import logos
import update as app


class ReliabilityTests(unittest.TestCase):
    @patch('update.time.sleep')
    @patch('update.inspect_stream',side_effect=ValueError('down'))
    def test_retries_are_shared_and_no_dead_channel(self,probe,sleep):
        keys=['vtv1hd','vtv3hd']
        result=app.probe_channels(keys,{}, {}, {})
        self.assertEqual(sleep.call_args_list,[call(30),call(30)])
        self.assertTrue(all(not link for link,state in result.values()))
        self.assertEqual(probe.call_count,3*sum(len(app.CONFIG[k]['urls']) for k in keys))

    @patch('update.time.sleep')
    @patch('update.time.time',return_value=1000000)
    @patch('update.inspect_stream')
    def test_sliding_window_and_backups(self,probe,clock,sleep):
        urls=app.CONFIG['vtv1hd']['urls']
        bad,good=urls[:2]
        probe.side_effect=lambda url,last:dict(ms=400 if url==bad else 700,marker=last+'m',video=last+'v',height=1080)
        prev={'history':{app.fingerprint(bad):{'samples':[[999999-i,0,0,0] for i in range(10)]},
              app.fingerprint(good):{'samples':[[1,0,0,0],[950000,1,300,1080]]}}}
        picked,state=app.select('vtv1hd',bad,prev,[])
        self.assertEqual(picked,good)
        self.assertEqual(len(state['backups']),5)
        self.assertNotIn(picked,state['backups'])
        self.assertEqual(len(state['history'][app.fingerprint(good)]['samples']),2)

    @patch('update.time.sleep')
    @patch('update.inspect_stream')
    def test_reuse_verified_alternative_after_catalogue_disappears(self,check,sleep):
        a=app.CONFIG['htv5']['urls'][0]
        b=a.replace('playlist.m3u8','alternate.m3u8')
        check.side_effect=lambda u,last:dict(height=1080,ms=400,marker=last+'m',video=last+'v')
        picked,state=app.select('htv5',a,{},[b])
        self.assertEqual(picked,a)
        check.side_effect=lambda u,last:dict(height=720,ms=500,marker=last+'m2',video=last+'v2') if u==b else None
        picked,state=app.select('htv5',a,state,[])
        self.assertEqual(picked,b)
        self.assertNotIn(a,state['backups'])

    def test_no_cross_region_matching(self):
        with patch.dict(app.CONFIG,{'One.us@East':{'name':'One'}}):
            self.assertEqual(app.match_id('One.us','#EXTINF:-1,One'),'')
            self.assertEqual(app.match_id('One.us@West','#EXTINF:-1,One'),'One.us@West')

    def test_region_block_and_group_drop(self):
        old={'VN':set(range(40)),'QT':set(range(200))}
        current={'VN':set(range(9,40)),'QT':old['QT']}
        guard.guard_groups(old,current,{})
        with self.assertRaises(RuntimeError):
            guard.guard_groups(old,current,{i:{'denied':True} for i in range(8)})
        with self.assertRaises(RuntimeError):
            guard.guard_groups(old,dict(current,VN=set(range(10,40))),{})

    def test_xmltv_seven_days_only(self):
        data=b'<tv>'+b''.join((f'<programme channel="ex" start="2026010{i}090000 +0700" '
                f'stop="2026010{i}100000 +0700"><title>Film</title></programme>').encode()
                for i in range(1,9))+b'</tv>'
        today=datetime(2026,1,1,tzinfo=app.TZ)
        self.assertEqual(len(app.parse_guide(data,['ex'],today)[1]['ex']),7)
        rows=app.english_schedule(lambda label:gzip.compress(data),{'k':['UK1','ex']},['k'],today)
        self.assertEqual(len(rows['k']),7)

    def test_keep_last_valid_logo_during_outage(self):
        url='https://i.imgur.com/example.png'
        cache={}
        with tempfile.TemporaryDirectory() as tmp, patch('logos.download_image',return_value=Path('tv.png').read_bytes()) as get:
            args=(['k'],{'k':('Station',url)},{'k':{'logo':url}}, {},lambda *a:'[]',Path(tmp),cache)
            self.assertEqual(logos.resolve(*args,100),[])
            get.side_effect=OSError('offline')
            self.assertEqual(logos.resolve(*args,200),[])
            get.assert_called_once()
            self.assertEqual(logos.resolve(*args,100+logos.CACHE_SECONDS),[])
            self.assertEqual(get.call_count,2)
            self.assertTrue((Path(tmp)/logos.path_for('k')).is_file())

    def test_recover_from_corrupted_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            def git(*args):
                subprocess.run(['git','-C',tmp,'-c','user.name=Test','-c','user.email=test@example.org',
                                *args],check=True,capture_output=True)
            git('init')
            guard.copy_release(Path('.'),root)
            git('add','--',*guard.OUTPUT)
            if (root/'logos').exists():
                git('add','--','logos')
            git('commit','-m','valid')
            (root/'listtv.m3u').write_text('#EXTM3U\n')
            git('commit','-am','damaged')
            with patch('builtins.print'):
                self.assertTrue(guard.recover(root))
            self.assertEqual((root/'listtv.m3u').read_bytes(),Path('listtv.m3u').read_bytes())
            self.assertFalse(guard.recover(root))
