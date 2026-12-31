import unittest
from unittest.mock import patch
import update as app


def box(tag,payload):
    return (8+len(payload)).to_bytes(4,'big')+tag+payload


class FragmentTests(unittest.TestCase):
    def test_init_checks_track_and_encryption(self):
        ftyp=box(b'ftyp',b'iso5')
        video=ftyp+box(b'moov',b'vide avc1')
        audio=ftyp+box(b'moov',b'soun mp4a')
        self.assertTrue(app.valid_mp4(video,'video-init'))
        self.assertTrue(app.valid_mp4(audio,'audio-init'))
        for bad in [audio,video[:-1],ftyp+box(b'moov',b'vide avc1 sinf'),b'<html>vide avc1']:
            self.assertFalse(app.valid_mp4(bad,'video-init'))

    def test_real_fragment_header_and_payload_required(self):
        media=box(b'mdat',bytes(210000))
        head=box(b'styp',b'msdh')+box(b'moof',box(b'traf',box(b'trun',bytes(8))))
        self.assertTrue(app.valid_mp4((head+media)[:196608],'fragment'))
        for bad in [media,head+media[:2000],head+box(b'mdat',b''),head,b'html'+media,
                    box(b'moof',b'traf trun senc')+media]:
            self.assertFalse(app.valid_mp4(bad,'fragment'))

    def test_cdn_is_not_a_public_source(self):
        uri='https://livecdn-vthcm-bp.vieon.vn/live.m3u8'
        self.assertTrue(app.allowed(uri))
        self.assertFalse(app.allowed(uri,public=True))
        self.assertFalse(app.allowed(uri.replace('.vn/','.vn.example.org/')))

    @patch('update.read_hls')
    def test_default_audio_and_advancing_video_required(self,read):
        root=app.CONFIG['vtv4hd']['urls'][-1]
        master=('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="other.m3u8"\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",DEFAULT=YES,URI="sound.m3u8"\n'
                '#EXT-X-STREAM-INF:RESOLUTION=1920x1080,AUDIO="a"\nhd.m3u8')
        media=('#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:19\n#EXT-X-MAP:URI="init.mp4"\n'
               '#EXTINF:4,\n19.m4s\n#EXTINF:4,\n20.m4s')
        def load(url,sample=False):
            if not sample:
                return url, master if url==root else media
            return b"video sample"
        read.side_effect=load
        result=app.inspect_stream(root)
        self.assertEqual(result['height'],1080)
        read.assert_any_call(app.urljoin(root,'sound.m3u8'))
        self.assertEqual([c.kwargs['sample'] for c in read.call_args_list if c.kwargs],
                         ['video-init','fragment','audio-init','fragment'])
        with self.assertRaisesRegex(ValueError,'không tiến'):
            app.inspect_stream(root,result['marker'])
        with self.assertRaises(ValueError):
            app.check_mp4_track(root,media.replace('URI=','BAD='),'video')
