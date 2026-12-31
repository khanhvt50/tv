import unittest
import subprocess
from unittest.mock import patch
import update as app


def error(code):
    return subprocess.CalledProcessError(22,['curl'],stderr=f'curl: (22) error: {code}'.encode())


@patch('update.time.sleep')
class AccessTests(unittest.TestCase):
    key='htv5'
    url=app.CONFIG[key]['urls'][0]

    def observed(self):
        proof={'checked':123,'height':1080,'ms':800,'marker':'two','prior_marker':'one',
               'observed_by':'independent','cc':[]}
        record={'url':self.url,'marker':'two','verified':proof,'samples':[[123,0,0,0]]}
        return dict(history={app.fingerprint(self.url):record})

    def setUp(self):
        config=patch.object(app,'VN_CHECKS',{'excluded':{},'available':[],'domestic':{}})
        config.start()
        self.addCleanup(config.stop)

    def confirm(self):
        sid=app.fingerprint(self.url)
        proof=self.observed()['history'][sid]['verified']
        now=int(app.time.time())
        proof.update(key=self.key,checked=now,prior_checked=now-20,video='v2',prior_video='v1')
        app.VN_CHECKS['domestic'][sid]=proof
        return proof

    @patch('update.inspect_stream',side_effect=error(403))
    def test_only_current_local_video_can_confirm_denied_url(self,probe,sleep):
        self.assertFalse(app.select(self.key,'',self.observed(),[])[0])
        proof=self.confirm()
        link,state=app.select(self.key,'',self.observed(),[])
        self.assertEqual(link,self.url)
        self.assertEqual(state['access'],'retained')
        self.assertEqual(state['http'],'403')
        record=state['history'][state['source']]
        self.assertEqual(record['samples'][-1][1],0)
        self.assertTrue(app.can_retain(self.key,link,record))
        self.assertFalse(app.can_retain(self.key,link+'?other',record))
        proof['checked']-=app.VN_PROOF_TTL+1
        self.assertFalse(app.select(self.key,link,state,[])[0])

    @patch('update.inspect_stream')
    def test_different_names_for_the_same_segment_or_one_success_do_not_count(self,probe,sleep):
        probe.side_effect=lambda u,last:dict(height=720,ms=100,marker=last+'x',video='same')
        self.assertFalse(app.select(self.key,'',{},[])[0])
        probe.side_effect=[error(503),error(503),dict(height=720,ms=100,marker='m',video='v')]
        self.assertFalse(app.select(self.key,'',{},[])[0])

    @patch('update.inspect_stream')
    def test_rejected_endpoint_stays_out_even_when_in_history(self,probe,sleep):
        app.VN_CHECKS['excluded'][app.fingerprint(self.url)]=['403','403','403']
        other=self.url.replace('playlist.m3u8','other.m3u8')
        probe.side_effect=lambda u,last:dict(height=720,ms=400,marker=last+'m',video=last+'v')
        link,state=app.select(self.key,self.url,self.observed(),[other])
        self.assertEqual(link,other)
        self.assertTrue(all(call.args[0]==other for call in probe.call_args_list))
        self.assertNotIn(self.url,state['backups'])

    @patch('update.inspect_stream',side_effect=error(451))
    def test_no_unproven_or_frozen_source(self,probe,sleep):
        for prior in [{},self.observed()]:
            if prior:
                prior['history'][app.fingerprint(self.url)]['verified']['prior_marker']='two'
            link,state=app.select(self.key,'',prior,[])
            self.assertEqual(link,'')
            self.assertEqual(state['access'],'blocked_unverified')

    @patch('update.inspect_stream')
    def test_dead_or_invalid_revokes_observation(self,probe,sleep):
        for reason in [error(404),error(410),error(401),ValueError('frozen')]:
            self.confirm()
            probe.side_effect=reason
            link,state=app.select(self.key,self.url,self.observed(),[])
            self.assertFalse(link)
            self.assertNotIn('verified',state['history'][app.fingerprint(self.url)])
            probe.side_effect=error(403)
            self.assertEqual(app.select(self.key,'',state,[])[0],'')

    @patch('update.inspect_stream')
    def test_prefer_fresh_video_even_if_lower_resolution(self,probe,sleep):
        other=self.url.replace('playlist.m3u8','fallback.m3u8')
        def test(u,last):
            if u==self.url:
                raise error(403)
            return dict(marker=last+'a',video=last+'b',height=720,ms=700,cc=[])
        probe.side_effect=test
        link,state=app.select(self.key,self.url,self.observed(),[other])
        self.assertEqual(link,other)
        self.assertEqual(state['access'],'live')
        self.assertNotIn(self.url,state['backups'])

    @patch('update.inspect_stream')
    def test_regain_access_and_separate_failures(self,probe,sleep):
        probe.side_effect=[error(404),error(403),error(403)]
        self.assertFalse(app.select(self.key,self.url,self.observed(),[])[0])
        probe.side_effect=error(429)
        self.assertFalse(app.select(self.key,self.url,self.observed(),[])[0])
        probe.side_effect=lambda u,last:dict(height=720,ms=900,marker=last+'a',video=last+'b')
        link,state=app.select(self.key,'',{},[])
        probe.side_effect=error(451)
        link,state=app.select(self.key,link,state,[])
        self.assertFalse(link)
        self.assertEqual(state['access'],'blocked_unverified')
        probe.side_effect=lambda u,last:dict(height=1080,ms=800,marker=last+'c',video=last+'d')
        link,state=app.select(self.key,link,state,[])
        self.assertEqual(state['access'],'live')
        self.assertFalse(state.get('denied'))
