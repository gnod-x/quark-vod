"""Private UI demo over an owned, synthetic installed API/worker fixture.

Cinema responses are simulated here; all other pages use the real isolated API.
This helper never loads operator settings and is not part of the application.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
import io
import json
from pathlib import Path
import secrets
import time
import wave

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import uvicorn

TOKEN = 'jellyfin2-one-synthetic-acceptance'
ITEMS = [
    {'id': 42, 'media_type': 'tv', 'title': '群山回响（演示）', 'year': 2026,
     'overview': '一段虚构的山间旅程。选择第一集体验准备播放，第二集查看保留原入口，第三集查看失败后的提示。'},
    {'id': 43, 'media_type': 'movie', 'title': '星海航程（演示）', 'year': 2026,
     'overview': '用于体验找片、选择片源和网页试播的虚构电影。所有点播均为合成演示。'},
]


def sample_audio():
    """A short silent WAV, generated locally without a media dependency."""
    output = io.BytesIO()
    with wave.open(output, 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b'\0\0' * 8000 * 8)
    return output.getvalue()


def create_preview(root: Path, port: int):
    marker = root / 'SYNTHETIC_FIXTURE'
    state = json.loads((root / 'fixture.json').read_text())
    if not marker.is_file() or state.get('production_data') is not False or state.get('synthetic_token') != TOKEN:
        raise ValueError('An owned synthetic fixture is required')
    backend = int(state['api_port'])
    if backend == port:
        raise ValueError('Preview and backend ports must differ')
    sources, jobs = {}, {}
    subscribed = set()
    media = sample_audio()

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{backend}', timeout=30, trust_env=False) as client:
            app.state.client = client
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.api_route('/{path:path}', methods=['GET', 'POST', 'PUT', 'DELETE'])
    async def route(path: str, request: Request):
        session_endpoint = path in (
            'api/session/status', 'api/session/login', 'api/session/logout',
            'api/setup/admin-token',
        )
        public = (path in ('admin', 'health', 'play') or path.startswith('admin-assets/')
                  or session_endpoint or 'qv_admin_session' in request.cookies)
        if not public and request.headers.get('authorization') != 'Bearer ' + TOKEN:
            return JSONResponse({'error': 'unauthorized'}, 401)
        if path == 'play':
            # Demonstrates the browser's media path; this is synthetic silence, not a movie stream.
            return Response(media, media_type='audio/wav', headers={'Cache-Control': 'no-store'})
        if path.startswith('api/admin/cinema/'):
            op = path.rsplit('/', 1)[-1]
            body = await request.json() if request.method == 'POST' else {}
            if op == 'discovery':
                return {'saved': ITEMS, 'watching': [ITEMS[0]] if subscribed else [], 'trending': ITEMS}
            if op == 'search':
                return {'data': ITEMS}
            if op == 'raw-search':
                return {'query': request.query_params.get('kw', ''), 'items': [], 'total': 0, 'partial': False}
            if op == 'catalogue':
                item = next((item for item in ITEMS if item['id'] == body.get('id')), ITEMS[0])
                return {'item': item, 'season': 1, 'seasons': [{'number': 1, 'name': '第一季'}],
                        'episodes': [{'number': n, 'name': label, 'aired': True} for n, label in
                                     [(1, '准备播放'), (2, '保留原入口'), (3, '失败与恢复')]] if item['media_type'] == 'tv' else []}
            if op == 'sources':
                await asyncio.sleep(1.6)
                rows = []
                for label in ('标准版本', '备用片源'):
                    token = secrets.token_hex(12)
                    sources[token] = body
                    rows.append({'token': token, 'name': f'合成分享 · 第 {body.get("episode") or 1} 集 · {label}',
                                 'quality': {'level': '1080p'}, 'score': 90, 'size': 2147483648})
                return {'candidates': rows}
            if op == 'files':
                if body.get('token') not in sources:
                    return JSONResponse({'code': 1, 'msg': '候选已失效，请重新查找。'}, 400)
                return {'files': [{'token': body['token'], 'name': '合成目标文件.mkv', 'size': 2147483648}]}
            if op in ('add', 'replace'):
                work = sources.get(body.get('token'))
                if not work:
                    return JSONResponse({'code': 1, 'msg': '候选已失效，请重新查找。'}, 400)
                job_id = secrets.token_hex(6)
                jobs[job_id] = {'work': work, 'start': time.monotonic()}
                return {'job': job_id, 'msg': '合成点播任务已排队。'}
            if op == 'job':
                job = jobs.get(request.query_params.get('id'))
                if not job:
                    return JSONResponse({'code': 1, 'msg': '演示已重置，请重新点播。'}, 404)
                elapsed = time.monotonic() - job['start']
                episode = job['work'].get('episode', 1)
                if elapsed < 2:
                    return {'state': 'checking', 'message': '合成演示：正在核对目标文件。'}
                if elapsed < 5:
                    return {'state': 'saving', 'message': '合成演示：正在等待转存结果。'}
                if elapsed < 7:
                    return {'state': 'preparing', 'message': '合成演示：正在检查播放入口。'}
                if episode == 3:
                    return {'state': 'failed', 'message': '合成演示：转存结果需要核实。请先查看转存记录，避免重复保存。'}
                if episode == 2:
                    return {'state': 'preserved', 'message': '合成演示：已保持原入口；未重新转存或验证可读性。',
                            'play_url': '/play?id=one-demo'}
                return {'state': 'ready', 'message': '合成演示：入口已就绪。网页试播仅播放 8 秒静音样本。',
                        'play_url': '/play?id=one-demo'}
            if op == 'subscribe':
                subscribed.add(42)
                return {'msg': '合成演示：已订阅本季追更。'}
            return JSONResponse({'error': 'demo_endpoint_unavailable'}, 404)
        if session_endpoint or 'qv_admin_session' in request.cookies:
            forwarded_headers = {
                'Content-Type': request.headers.get('content-type', 'application/json'),
                'Host': request.headers.get('host', f'127.0.0.1:{backend}'),
                'X-Forwarded-Proto': request.url.scheme,
            }
            if request.headers.get('cookie'):
                forwarded_headers['Cookie'] = request.headers['cookie']
            if request.headers.get('origin'):
                forwarded_headers['Origin'] = request.headers['origin']
            response = await app.state.client.request(
                request.method,
                '/' + path,
                params=request.query_params,
                content=await request.body(),
                headers=forwarded_headers,
            )
            forwarded_response_headers = {
                key: value for key, value in response.headers.items()
                if key.lower() in (
                    'content-type', 'content-security-policy', 'referrer-policy',
                    'cache-control', 'x-content-type-options', 'set-cookie',
                )
            }
            return Response(
                response.content,
                status_code=response.status_code,
                headers=forwarded_response_headers,
            )
        if path.startswith('api/') or public:
            # This fallback only serves the owned synthetic backend with its fixture token.
            response = await app.state.client.request(request.method, '/' + path,
                params=request.query_params, content=await request.body(),
                headers={'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json'})
            content = response.content
            if path == 'admin' and response.status_code == 200:
                banner = '<aside class="notice" aria-label="合成预览">one 合成预览 · 操作仅处理演示数据，网页试播为静音样本。</aside>'
                content = content.replace(b'<body>', b'<body>' + banner.encode())
            headers = {key: value for key, value in response.headers.items()
                       if key.lower() in ('content-type', 'content-security-policy', 'referrer-policy',
                                          'cache-control', 'x-content-type-options')}
            return Response(content, status_code=response.status_code, headers=headers)
        return JSONResponse({'error': 'not_found'}, 404)

    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--port', type=int, default=19199)
    args = parser.parse_args()
    uvicorn.run(create_preview(args.root, args.port), host='127.0.0.1', port=args.port, access_log=False)
