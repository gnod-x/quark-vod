"""Bounded Range cache for MP4 files with widely separated audio/video chunks.

The cache never downloads a complete movie. It retains at most 24 MiB for five
minutes, coalesces identical block reads, pipelines bounded sequential read-ahead
across multiple blocks and reserves upstream slots for immediate foreground seeks.
The HTTP adapter accepts a saved transfer ID and version, never an arbitrary URL.
"""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit
from . import cleaner, config, download_http

BLOCK_SIZE = 2 * 1024 * 1024
MAX_BYTES = 24 * 1024**2
TTL = 300
PREFETCH_BLOCKS = 3
PREFETCH_WORKERS = 3
FETCH_SLOTS = 5


def version(row):
    from .drive_plugins import fingerprint
    from .drives import persisted_drive_id
    drive_id = persisted_drive_id(row)
    identity = (drive_id + "\0" + str(row["id"]) + "\0"
                + row["remote_path"] + "\0" + str(row["file_size"]))
    generation = fingerprint(drive_id)
    if generation:
        identity += "\0" + generation
    settings = config._saved_runtime_doc()
    if settings == 'unavailable':
        raise cleaner.CleanStreamError(503,'playback configuration unavailable')
    backend = (config.OPENLIST_API, config.OPENLIST_PUBLIC,
               config.OPENLIST_ADMIN_USER, config.OPENLIST_ADMIN_PASS,
               config.QUARK_MOUNT, config.QUARK_VOD_ROOT,
               config.QUARK_PLAY_MOUNT, config.QUARK_PLAY_ROOT)
    if isinstance(settings, dict):
        fields = ('openlist_api', 'openlist_public', 'openlist_admin_user',
                  'openlist_admin_pass', 'quark_mount', 'quark_vod_root',
                  'quark_play_mount', 'quark_play_root')
        backend += tuple(settings.get(key) for key in fields)
    identity += '\0backend:' + hashlib.sha256(json.dumps(backend).encode()).hexdigest()
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


def player_url(row, url):
    """HEAD and GET expose the same versioned range route for MP4 containers."""
    if not row["remote_path"].lower().endswith((".mp4", ".m4v", ".mov", ".mp41")):
        return url
    parsed = urlsplit(url)
    skip = int(parse_qs(parsed.query).get("skip", ["0"])[0]) if parsed.path.endswith("/clean") else 0
    return playback_url(row, skip)


def playback_url(row, skip=0):
    return f"{config.PENDING_BASE_URL}/media/{row['id']}?v={version(row)}&skip={skip}"


class RangeCache:
    def __init__(self, block_size=BLOCK_SIZE, max_bytes=MAX_BYTES, ttl=TTL,
                 prefetch_blocks=PREFETCH_BLOCKS, prefetch_workers=PREFETCH_WORKERS,
                 fetch_slots=FETCH_SLOTS):
        self.block_size=block_size;self.max_bytes=max_bytes;self.ttl=ttl
        self.prefetch_blocks=max(0,int(prefetch_blocks))
        self.prefetch_workers=max(1,int(prefetch_workers))
        self._entries=OrderedDict();self._bytes=0;self._lock=threading.Lock()
        self._key_locks={}
        self._fetch_slots=threading.BoundedSemaphore(max(1,int(fetch_slots)))
        self._prefetching=set()
        self._prefetch_pool=None
        self._closed=False
        self._epoch=0

    def invalidate(self):
        """An old in-flight fetch cannot repopulate the current cache epoch."""
        with self._lock:
            self._epoch += 1
            self._entries.clear()
            self._bytes=0

    def _prefetch_ahead(self):
        if self.prefetch_blocks<=0 or self.block_size<=0:
            return 0
        # Keep at least two cache slots free of read-ahead so audio/video/moov
        # blocks are not evicted before the consumer reads them.
        return min(self.prefetch_blocks,max(0,(self.max_bytes//self.block_size)-2))

    def _lookup(self,key):
        with self._lock:
            entry=self._entries.get(key)
            if not entry:return None
            if entry[0]<=time.monotonic():
                self._bytes-=len(entry[1]);del self._entries[key];return None
            self._entries.move_to_end(key)
            return entry[1:]

    def _block_lock(self, key):
        cache = self

        class KeyLock:
            def __enter__(self):
                with cache._lock:
                    entry = cache._key_locks.get(key)
                    if entry is None:
                        entry = [threading.Lock(), 0]
                        cache._key_locks[key] = entry
                    entry[1] += 1
                    self.entry = entry
                entry[0].acquire()
                return self

            def __exit__(self, *_):
                entry = self.entry
                entry[0].release()
                with cache._lock:
                    entry[1] -= 1
                    if entry[1] == 0 and cache._key_locks.get(key) is entry:
                        cache._key_locks.pop(key, None)

        return KeyLock()

    def block(self,identity,url,skip,index,*,epoch=None):
        with self._lock:
            if epoch is None:
                epoch=self._epoch
            elif epoch != self._epoch:
                raise cleaner.CleanStreamError(409,'playback configuration changed')
        key=(epoch,identity,url,skip,index)
        cached=self._lookup(key)
        if cached is not None:return cached
        with self._block_lock(key):
            cached=self._lookup(key)
            if cached is not None:return cached
            start=index*self.block_size
            with self._fetch_slots:
                stream=cleaner.open_clean_stream(
                    url, skip, f'bytes={start}-{start+self.block_size-1}',
                    opener=download_http.urlopen,
                )
                try:
                    match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',stream.headers.get('Content-Range',''))
                    if stream.status!=206 or not match or int(match[1])!=start or stream.discard>8:
                        raise cleaner.CleanStreamError(502,'media source must support bounded byte ranges')
                    data=b''.join(stream.chunks())
                    if not data or len(data)>self.block_size or len(data)!=int(match[2])-start+1:
                        raise cleaner.CleanStreamError(502,'invalid media block length')
                    total=int(match[3])
                finally:stream.close()
            with self._lock:
                if epoch != self._epoch:
                    return data,total
                now=time.monotonic()
                for old in list(self._entries):
                    if self._entries[old][0]<=now:
                        self._bytes-=len(self._entries.pop(old)[1])
                while self._entries and self._bytes+len(data)>self.max_bytes:
                    self._bytes-=len(self._entries.popitem(last=False)[1][1])
                if len(data)<=self.max_bytes:
                    self._entries[key]=(now+self.ttl,data,total);self._bytes+=len(data)
            return data,total

    def _prefetch_one(self,identity,url,skip,index,epoch):
        key=(epoch,identity,url,skip,index)
        try:
            self.block(identity,url,skip,index,epoch=epoch)
        except Exception:
            pass
        finally:
            with self._lock:
                self._prefetching.discard(key)

    def _schedule_prefetch(self,identity,url,skip,start_index,end_index,epoch):
        ahead=self._prefetch_ahead()
        if ahead<=0 or start_index>end_index:
            return
        max_inflight=self.prefetch_workers*2
        to_submit=[]
        with self._lock:
            if self._closed or epoch != self._epoch:
                return
            now=time.monotonic()
            for idx in range(start_index,min(start_index+ahead,end_index+1)):
                if len(self._prefetching)>=max_inflight:
                    break
                key=(epoch,identity,url,skip,idx)
                entry=self._entries.get(key)
                if entry and entry[0]>now:
                    continue
                if key in self._prefetching:
                    continue
                self._prefetching.add(key)
                to_submit.append(idx)
            if to_submit and self._prefetch_pool is None:
                self._prefetch_pool=ThreadPoolExecutor(
                    max_workers=self.prefetch_workers,
                    thread_name_prefix='media-prefetch',
                )
            pool=self._prefetch_pool
        if not to_submit or pool is None:
            return
        for idx in to_submit:
            try:
                pool.submit(self._prefetch_one,identity,url,skip,idx,epoch)
            except Exception:
                with self._lock:
                    self._prefetching.discard((epoch,identity,url,skip,idx))

    def start(self):
        with self._lock:
            self._closed=False

    def close(self):
        with self._lock:
            self._closed=True
            pool=self._prefetch_pool
            self._prefetch_pool=None
        if pool is not None:
            pool.shutdown(wait=False,cancel_futures=True)

    def open(self,identity,url,skip,range_header=''):
        with self._lock:
            epoch=self._epoch
        selected=cleaner.parse_range_header(range_header)
        # Fetch the requested block first when possible. A suffix/whole request
        # needs the total size; block zero supplies it without a separate HEAD.
        index=selected[0]//self.block_size if selected and selected[0] is not None else 0
        first,total=self.block(identity,url,skip,index,epoch=epoch)
        if selected is None:start,end=0,total-1
        elif selected[0] is None:start,end=max(0,total-selected[1]),total-1
        else:start,end=selected[0],min(selected[1],total-1) if selected[1] is not None else total-1
        if start>=total:
            raise cleaner.CleanStreamError(416,'range not satisfiable',{'Content-Range':f'bytes */{total}'})
        headers={'Accept-Ranges':'bytes','Content-Type':'video/mp4','Content-Length':str(end-start+1),'Cache-Control':'private, no-store'}
        if selected is not None:headers['Content-Range']=f'bytes {start}-{end}/{total}'
        end_block=end//self.block_size
        def chunks():
            position=start
            prefetched_for=None
            while position<=end:
                current=position//self.block_size
                if current!=prefetched_for:
                    self._schedule_prefetch(identity,url,skip,current+1,end_block,epoch)
                    prefetched_for=current
                data,size=(first,total) if current==index else self.block(identity,url,skip,current,epoch=epoch)
                if size!=total:raise OSError('media size changed during playback')
                offset=position%self.block_size
                count=min(len(data)-offset,end-position+1,128*1024)
                if count<=0:raise OSError('incomplete media block')
                yield data[offset:offset+count]
                position+=count
        return 206 if selected is not None else 200,headers,chunks()


cache=RangeCache()
# Jellyfin opens parallel video/audio ranges while building a seek index.  Queue
# a bounded number briefly instead of rejecting those bursts with an immediate
# 503; the cache and upstream fetch semaphore still cap memory and requests.
stream_slots=threading.BoundedSemaphore(32)


def bind_clean_url(row, url):
    """Bind newly issued VOD cleaning routes to the saved owner and generation."""
    from urllib.parse import urlunsplit, urlencode
    parsed = urlsplit(url)
    if parsed.path.rstrip("/").endswith("/clean"):
        query = parsed.query + ("&" if parsed.query else "") + urlencode({
            "transfer_id": row["id"], "v": version(row),
        })
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))
    return url
