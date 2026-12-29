"""Authenticated cinema adapter for the optional packaged hometheater integration."""
import importlib
import json
import urllib.parse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from quark_vod.api.dependencies import playback_for
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.coordination import Busy
from quark_vod.application.cinema.state import (
    CinemaOperationError,
    valid_handle,
    valid_inspection_batch,
)
from quark_vod.engine.matching.source_bindings import BindingConflict
from quark_vod.engine.matching.source_resolution import IdentityResolutionError

_OPERATIONS = {
    'catalogue': ('catalogue', {'id', 'media_type', 'season', 'episode', 'variant', 'refresh_variety'}),
    'sources': ('source_search', {'id', 'media_type', 'season', 'episode', 'variant', 'deep', 'prefer_saved'}),
    'files': ('list_source_files', {'token'}),
    'inspect-batch': ('inspect_batch', {'tokens', 'force'}),
    'raw-files': ('inspect_raw_share', {'token'}),
    'add': ('add_to_library', {'token'}),
    'replace': ('replace_to_library', {'token', 'reason', 'apply_season'}),
    'populate-season': ('populate_season', {'token'}),
    'subscribe': ('subscribe_season', {'id', 'media_type', 'season', 'episode', 'variant', 'follow'}),
    'unsubscribe': ('unsubscribe_season', {'id', 'media_type', 'season', 'episode', 'variant'}),
    'identity-preview': ('preview_source_identity', {'token'}),
    'identity-confirm': ('confirm_source_identity', {'token'}),
    'identity-revoke': ('revoke_source_identity', {'token'}),
    'identity-resolve': ('resolve_source_identity', {'token'}),
    'identity-status': ('source_identity_status', {'token'}),
}


_HANDLERS = {
    'add_to_library': 'jobs',
    'catalogue': 'catalog',
    'confirm_source_identity': 'confirmation',
    'discovery': 'catalog',
    'library': 'catalog',
    'inspect_batch': 'sources',
    'inspect_raw_share': 'sources',
    'job_status': 'jobs',
    'list_source_files': 'sources',
    'populate_season': 'library',
    'preview_source_identity': 'confirmation',
    'raw_pan_search': 'sources',
    'replace_to_library': 'jobs',
    'resolve_source_identity': 'confirmation',
    'revoke_source_identity': 'confirmation',
    'search_all': 'catalog',
    'source_identity_status': 'confirmation',
    'source_search': 'sources',
    'subscribe_season': 'catalog',
    'unsubscribe_season': 'catalog',
}


def _integration(name):
    module = _HANDLERS[name]
    return importlib.import_module(f"quark_vod.application.cinema.{module}")


def _link_result(result, public_prefix=''):
    if not isinstance(result, dict):
        raise TypeError('invalid integration result')
    result = dict(result)
    play_url = result.get('play_url')
    if play_url:
        parsed = urllib.parse.urlsplit(play_url)
        if parsed.path in ('/play', '/services/vod/play'):
            result['play_url'] = public_prefix + '/play' + ('?' + parsed.query if parsed.query else '')
        else:
            result['play_url'] = ''
    item_id = result.get('jellyfin_item_id')
    public_jellyfin = config.get_jellyfin_public_url().rstrip('/')
    parsed_jellyfin = urllib.parse.urlsplit(public_jellyfin)
    if item_id and parsed_jellyfin.scheme in ('http', 'https') and parsed_jellyfin.netloc and not parsed_jellyfin.username and not parsed_jellyfin.password:
        result['jellyfin_url'] = public_jellyfin + '/web/index.html#!/details?id=' + urllib.parse.quote(str(item_id), safe='')
    return result


def _call(name, *args, public_prefix='', **options):
    try:
        result = getattr(_integration(name), name)(*args, **options)
        return _link_result(result, public_prefix)
    except CinemaOperationError as exc:
        return JSONResponse(
            {"error": exc.code, "code": exc.code},
            status_code=exc.status,
            headers=exc.headers,
        )
    except (ImportError, ModuleNotFoundError):
        return JSONResponse({'error': 'cinema_integration_unavailable'}, status_code=503)
    except Busy:
        return JSONResponse({'error': 'cinema_busy'}, status_code=409)
    except BindingConflict:
        return JSONResponse({'error': 'source_identity_conflict'}, status_code=409)
    except IdentityResolutionError as exc:
        return JSONResponse({'error': exc.code}, status_code=400)
    except (ValueError, TypeError, KeyError):
        return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
    except Exception:
        return JSONResponse({'error': 'cinema_temporarily_unavailable'}, status_code=503)
    finally:
        db.close()


def _valid_payload(operation, payload):
    if not isinstance(payload, dict) or set(payload) - _OPERATIONS[operation][1]:
        return False
    if operation == 'inspect-batch':
        return valid_inspection_batch(payload)
    if operation in ('files', 'raw-files', 'add', 'replace', 'populate-season') or operation.startswith('identity-'):
        if not valid_handle(payload.get("token")):
            return False
        if operation == 'replace' and payload.get('reason', 'corrupted') not in ('dv_color_issue', 'wrong_audio', 'wrong_episode', 'hardcoded_ad', 'corrupted'):
            return False
        if operation == 'replace' and 'apply_season' in payload and type(payload['apply_season']) is not bool:
            return False
        return True
    if type(payload.get('id')) is not int or not 0 < payload['id'] < 2**53:
        return False
    if payload.get('media_type') not in ('movie', 'tv'):
        return False
    if operation == 'unsubscribe' and (payload['media_type'] != 'tv' or 'season' not in payload):
        return False
    if any(key in payload and type(payload[key]) is not bool for key in ('deep', 'prefer_saved')):
        return False
    if 'refresh_variety' in payload and type(payload['refresh_variety']) is not bool:
        return False
    if 'follow' in payload:
        from quark_vod.engine.matching.variety import SCOPES
        if not isinstance(payload['follow'], str) or payload['follow'] not in SCOPES:
            return False
    for key in ('season', 'episode'):
        if key in payload and (type(payload[key]) is not int or not 0 <= payload[key] <= 10000):
            return False
    if 'variant' in payload and (not isinstance(payload['variant'], str) or len(payload['variant']) > 32):
        return False
    return True


def create_router(require_admin):
    router = APIRouter(prefix='/api/admin/cinema', tags=['Cinema'], dependencies=[Depends(require_admin)])

    @router.get('/discovery')
    def discovery(request: Request):
        return _call('discovery', public_prefix=request.scope.get('root_path', '').rstrip('/'))

    @router.get('/library')
    def library(q: str = '', category: str = 'all', saved_only: str = '0',
                sort: str = 'default', offset: int = 0, limit: int = 60):
        if (len(q) > 100 or any(ord(c) < 32 for c in q)
                or category not in ('all', 'movie', 'tv', 'variety')
                or saved_only not in ('0', '1') or sort not in ('default', 'year', 'title')
                or offset < 0 or not 1 <= limit <= 120):
            return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
        return _call('library', q.strip(), category, saved_only == '1', sort, offset, limit)

    @router.get('/search')
    def search(kw: str = '', smart: int = 0):
        cleaned = kw.strip()
        if not cleaned or len(cleaned) > 100 or any(ord(c) < 32 for c in cleaned):
            return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
        try:
            integration = _integration('search_all')
            results = integration.search_all(cleaned)
            meta = {
                'original_query': cleaned,
                'corrected_query': None,
                'correction_source': None,
                'reason': '',
                'ai_enabled': False,
            }
            if (not results or smart) and hasattr(integration, 'search_fallback'):
                fb = integration.search_fallback(cleaned, force_ai=bool(smart))
                if isinstance(fb, dict):
                    fb_items = fb.get('items') or []
                    if fb_items:
                        if results:
                            seen = {(r.get('media_type'), r.get('id')) for r in results if isinstance(r, dict)}
                            results = list(results) + [x for x in fb_items if isinstance(x, dict) and (x.get('media_type'), x.get('id')) not in seen]
                        else:
                            results = fb_items[:20]
                    meta = {
                        'original_query': cleaned,
                        'corrected_query': fb.get('corrected_query'),
                        'correction_source': fb.get('correction_source'),
                        'reason': fb.get('reason', ''),
                        'ai_enabled': bool(fb.get('ai_enabled')),
                    }
            return {'code': 0, 'data': results, 'meta': meta}
        except (ImportError, ModuleNotFoundError):
            return JSONResponse({'error': 'cinema_integration_unavailable'}, status_code=503)
        except Exception:
            return JSONResponse({'error': 'cinema_search_unavailable'}, status_code=503)
        finally:
            db.close()

    @router.get('/raw-search')
    def raw_search(kw: str = ''):
        cleaned = kw.strip()
        if not cleaned or len(cleaned) > 100 or any(ord(c) < 32 for c in cleaned):
            return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
        try:
            return _integration('raw_pan_search').raw_pan_search(cleaned)
        except (ImportError, ModuleNotFoundError):
            return JSONResponse({'error': 'cinema_integration_unavailable'}, status_code=503)
        except ValueError:
            return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
        except Exception:
            return JSONResponse({'error': 'cinema_search_unavailable'}, status_code=503)
        finally:
            db.close()

    @router.get('/job')
    def job(request: Request, id: str = ''):
        if not valid_handle(id):
            return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
        return _call('job_status', id, public_prefix=request.scope.get('root_path', '').rstrip('/'))

    def endpoint(operation):
        async def post(request: Request):
            if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                return JSONResponse({'error': 'cinema_invalid_request'}, status_code=415)
            try:
                length = int(request.headers.get('content-length', '0'))
                if length < 0 or length > 16384:
                    return JSONResponse({'error': 'cinema_request_too_large'}, status_code=413)
                raw = bytearray()
                async for chunk in request.stream():
                    if len(chunk) > 16384 - len(raw):
                        return JSONResponse({'error': 'cinema_request_too_large'}, status_code=413)
                    raw.extend(chunk)
                payload = json.loads(raw)
            except (ValueError, UnicodeDecodeError, RecursionError):
                return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
            if not _valid_payload(operation, payload):
                return JSONResponse({'error': 'cinema_invalid_request'}, status_code=400)
            options = {}
            if operation == 'sources' and payload.get('prefer_saved') is True:
                playback = await playback_for(request)
                options['remote_exists'] = playback.backend.remote_still_exists
            return await run_in_threadpool(
                _call, _OPERATIONS[operation][0], payload,
                public_prefix=request.scope.get('root_path', '').rstrip('/'), **options,
            )
        post.__name__ = 'cinema_' + operation
        return post

    for operation in _OPERATIONS:
        router.add_api_route('/' + operation, endpoint(operation), methods=['POST'])
    return router
