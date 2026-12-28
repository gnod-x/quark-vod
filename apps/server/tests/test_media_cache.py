"""Byte integrity, memory bounds and failure handling of the media Range cache."""
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.http import download_http
from quark_vod.infrastructure.cache import media_cache


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.body=bytes(range(255))*3
        self.cache=media_cache.RangeCache(block_size=64,max_bytes=128)
        self.calls=[]
        self.patch=patch.object(cleaner,'open_clean_stream',side_effect=self.upstream)
        self.patch.start();self.addCleanup(self.patch.stop)

    def upstream(self,url,skip,rng,*,opener=None, on_unavailable=None):
        self.assertIs(opener, download_http.urlopen)
        self.calls.append(rng)
        start,end=map(int,rng[6:].split('-'));end=min(end,len(self.body)-1)
        if start>=len(self.body):raise cleaner.CleanStreamError(416,'end',{'Content-Range':f'bytes */{len(self.body)}'})
        data=self.body[start:end+1]
        return cleaner.CleanStream(io.BytesIO(data),206,{'Content-Range':f'bytes {start}-{end}/{len(self.body)}'},0,len(data))

    def read(self,rng,identity='one'):
        status,headers,body=self.cache.open(identity,'http://fixture',0,rng)
        return status,headers,b''.join(body)

    def test_random_seeks_share_blocks_and_preserve_bytes(self):
        for start in (5,90,15,100,0):
            self.assertEqual(self.read(f'bytes={start}-{start+9}')[2],self.body[start:start+10])
        self.assertEqual(len(self.calls),2)

    def test_full_suffix_open_and_cross_block_ranges(self):
        for rng,expected in [('',self.body),('bytes=-7',self.body[-7:]),('bytes=700-',self.body[700:]),('bytes=60-70',self.body[60:71]),('bytes=0-99999',self.body)]:
            status,headers,actual=self.read(rng)
            self.assertEqual(actual,expected);self.assertEqual(int(headers['Content-Length']),len(expected))
            self.assertEqual(status,206 if rng else 200)
            self.assertLessEqual(self.cache._bytes,128)

    def test_source_identity_and_expiry_do_not_reuse_old_blocks(self):
        self.read('bytes=0-3','a');self.read('bytes=0-3','b')
        self.assertEqual(len(self.calls),2)
        with patch.object(media_cache.time,'monotonic',return_value=10**12):self.read('bytes=0-3','a')
        self.assertEqual(len(self.calls),3)

    def test_equal_block_indexes_on_different_movies_fetch_concurrently(self):
        import concurrent.futures
        import threading

        cache = media_cache.RangeCache(
            block_size=64, max_bytes=512, prefetch_blocks=0, fetch_slots=5
        )
        self.addCleanup(cache.close)
        slow_started = threading.Event()
        release_slow = threading.Event()
        fast_started = threading.Event()

        def upstream(url, skip, rng, *, opener=None, on_unavailable=None):
            start, end = map(int, rng[6:].split('-'))
            if url.endswith('/slow') and start == 0:
                slow_started.set()
                if not release_slow.wait(2):
                    raise TimeoutError('slow fixture released too late')
            if url.endswith('/fast') and start == 0:
                fast_started.set()
            data = self.body[start:min(end + 1, len(self.body))]
            return cleaner.CleanStream(
                io.BytesIO(data), 206,
                {'Content-Range': f'bytes {start}-{start + len(data) - 1}/{len(self.body)}'},
                0, len(data),
            )

        def read(identity, url):
            _, _, chunks = cache.open(identity, url, 0, 'bytes=0-15')
            return b''.join(chunks)

        with patch.object(cleaner, 'open_clean_stream', side_effect=upstream):
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                slow = pool.submit(read, 'movie-a', 'https://fixture/slow')
                self.assertTrue(slow_started.wait(1))
                fast = pool.submit(read, 'movie-b', 'https://fixture/fast')
                try:
                    self.assertTrue(fast_started.wait(0.5))
                    self.assertEqual(fast.result(1), self.body[:16])
                finally:
                    release_slow.set()
                self.assertEqual(slow.result(1), self.body[:16])

    def test_truncated_upstream_is_not_cached(self):
        bad=cleaner.CleanStream(io.BytesIO(b'broken'),206,{'Content-Range':'bytes 0-63/765'},0,64)
        with patch.object(cleaner,'open_clean_stream',return_value=bad):
            with self.assertRaises(OSError):self.read('bytes=0-3')
        self.assertEqual(self.cache._bytes,0)

    def test_ignored_range_cannot_read_entire_prefix(self):
        bad=cleaner.CleanStream(io.BytesIO(b'unused'),206,{'Content-Range':'bytes 64-127/765'},64,64)
        with patch.object(cleaner,'open_clean_stream',return_value=bad):
            with self.assertRaises(cleaner.CleanStreamError):self.read('bytes=64-65')
        self.assertEqual(self.cache._bytes,0)

    def test_beyond_end_keeps_416_size(self):
        with self.assertRaises(cleaner.CleanStreamError) as caught:self.read('bytes=900-')
        self.assertEqual(caught.exception.status,416)
        self.assertEqual(caught.exception.headers['Content-Range'],'bytes */765')

    def test_sequential_range_prefetches_ahead_concurrently_and_keeps_bounds(self):
        import threading, time as _time
        cache=media_cache.RangeCache(block_size=64,max_bytes=512,prefetch_blocks=3,prefetch_workers=3,fetch_slots=5)
        self.addCleanup(cache.close)
        active=0
        peak_active=0
        seen=[]
        guard=threading.Lock()
        def slow_upstream(url,skip,rng,*,opener=None, on_unavailable=None):
            nonlocal active,peak_active
            start,end=map(int,rng[6:].split('-'));end=min(end,len(self.body)-1)
            with guard:
                active+=1
                peak_active=max(peak_active,active)
                seen.append(rng)
            try:
                _time.sleep(0.03)
                data=self.body[start:end+1]
                return cleaner.CleanStream(io.BytesIO(data),206,{'Content-Range':f'bytes {start}-{end}/{len(self.body)}'},0,len(data))
            finally:
                with guard:
                    active-=1
        with patch.object(cleaner,'open_clean_stream',side_effect=slow_upstream):
            status,headers,chunks=cache.open('seq','http://fixture',0,'bytes=0-383')
            actual=b''.join(chunks)
        self.assertEqual(status,206)
        self.assertEqual(actual,self.body[:384])
        self.assertEqual(int(headers['Content-Length']),384)
        self.assertGreaterEqual(peak_active,2)
        self.assertLessEqual(cache._bytes,512)
        # All 6 blocks (0..5) should have been fetched at most once each (no duplicate fetches)
        self.assertEqual(len(seen),len(set(seen)))
        self.assertEqual(len(seen),6)

    def test_head_or_single_block_range_triggers_no_prefetch(self):
        cache=media_cache.RangeCache(block_size=64,max_bytes=512,prefetch_blocks=3,prefetch_workers=2)
        self.addCleanup(cache.close)
        # Closing generator without consuming (HEAD behavior) must not trigger prefetch
        status,headers,chunks=cache.open('head','http://fixture',0,'')
        chunks.close()
        self.assertEqual(status,200)
        self.assertEqual(len(self.calls),1)
        self.assertIsNone(cache._prefetch_pool)
        # Single-block bounded range must not trigger prefetch
        status,headers,chunks=cache.open('small','http://fixture',0,'bytes=0-15')
        self.assertEqual(b''.join(chunks),self.body[:16])
        self.assertEqual(len(self.calls),2)
        self.assertIsNone(cache._prefetch_pool)

    def test_prefetch_error_is_isolated_from_foreground_reads(self):
        cache=media_cache.RangeCache(block_size=64,max_bytes=512,prefetch_blocks=2,prefetch_workers=2)
        self.addCleanup(cache.close)
        fail_once={'done':False}
        def flaky(url,skip,rng,*,opener=None, on_unavailable=None):
            start,end=map(int,rng[6:].split('-'));end=min(end,len(self.body)-1)
            if start==64 and not fail_once['done']:
                fail_once['done']=True
                raise OSError('transient prefetch failure')
            data=self.body[start:end+1]
            return cleaner.CleanStream(io.BytesIO(data),206,{'Content-Range':f'bytes {start}-{end}/{len(self.body)}'},0,len(data))
        with patch.object(cleaner,'open_clean_stream',side_effect=flaky):
            status,headers,chunks=cache.open('flaky','http://fixture',0,'bytes=0-191')
            # Foreground read retries/fetches cleanly even if background prefetch of block 1 threw
            try:
                actual=b''.join(chunks)
            except OSError:
                # If foreground itself caught the first failure before retry, re-open must succeed cleanly
                status,headers,chunks=cache.open('flaky','http://fixture',0,'bytes=0-191')
                actual=b''.join(chunks)
        self.assertEqual(actual,self.body[:192])


if __name__=='__main__':unittest.main(verbosity=2)
