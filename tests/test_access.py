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

    @patch('update.inspect_stream',side_effect=error(403))
    def test_restore_only_independently_proven_url(self,probe,sleep):
        link,state=app.select(self.key,'',self.observed(),[])
        self.assertEqual(link,self.url)
        self.assertEqual(probe.call_count,3)
        self.assertEqual(state['access'],'retained')
        self.assertEqual(state['http'],'403')
        record=state['history'][state['source']]
        self.assertEqual(record['samples'][-1][1],0)
        self.assertTrue(app.can_retain(self.key,link,record))
        self.assertFalse(app.can_retain(self.key,link+'?other',record))
        self.assertEqual(app.select(self.key,link,state,[])[1]['last_verified'],123)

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
            return dict(marker='video',height=720,ms=700,cc=[])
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
        probe.side_effect=None
        probe.return_value=dict(height=720,ms=900,marker='three')
        link,state=app.select(self.key,'',{},[])
        probe.side_effect=error(451)
        link,state=app.select(self.key,link,state,[])
        self.assertEqual(state['access'],'retained')
        self.assertEqual(state['observed_by'],'actions')
        probe.side_effect=None
        probe.return_value=dict(height=1080,ms=800,marker='four')
        link,state=app.select(self.key,link,state,[])
        self.assertEqual(state['access'],'live')
        self.assertFalse(state.get('denied'))
