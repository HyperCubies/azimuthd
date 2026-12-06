"""Compact note-service MCP read output; caches keep the original response."""
from urllib.parse import urlsplit
from .social_cache import NOTE_PLATFORM


def _select(obj, keys):
    return {key: obj[key] for key in keys.split() if obj.get(key) is not None}


def _comment(obj):
    result = _select(obj, 'comment_id content likes sub_comment_count')
    if isinstance(obj.get('author'), dict):
        result['author'] = _select(obj['author'], 'nickname')
    if isinstance(obj.get('sub_comments'), list) and obj['sub_comments']:
        result['sub_comments'] = _project_list(obj['sub_comments'], _comment)
    return result


def _project_list(items, projector):
    return [projector(item) if isinstance(item, dict) else item for item in items]


def _note(obj):
    result = _select(obj, 'feed_id note_id feed_ref xsec_token note_type title description desc content '
                         'published_at ip_location source_url url comments_has_more cache_status image_urls')
    author = obj.get('author')
    if isinstance(author, dict):
        result['author'] = _select(author, 'nickname name')
    elif author is not None:
        result['author'] = author
    for key in ('metrics', 'interact_info'):
        if isinstance(obj.get(key), dict):
            result[key] = _select(obj[key], 'likes collections comments shares liked_count collected_count '
                                             'comment_count share_count')
    if isinstance(obj.get('images'), list):
        result['images'] = _project_list(obj['images'], _image)
    if isinstance(obj.get('comments'), list):
        result['comments'] = _project_list(obj['comments'], _comment)
    return result


def _image(obj):
    result = _select(obj, 'image_ref file_path local_path')
    for key in ('source_url', 'download_url', 'preview_url'):
        if obj.get(key):
            result[key] = obj[key]
            break
    return result


def project_xhs_response(result, *, path, method, prefix='/social-access'):
    """Mutate only understood successful search/detail envelopes."""
    if method.upper() != 'POST' or result.get('status') != 'ok' or not isinstance(result.get('body'), dict):
        return
    endpoint = urlsplit(path).path
    body = result['body']
    if endpoint == f'{prefix}/v1/{NOTE_PLATFORM}/search' and isinstance(body.get('items'), list):
        projection = _select(body, 'state keyword count has_more next_cursor')
        projection['items'] = _project_list(body['items'], _note)
    elif endpoint == f'{prefix}/v1/{NOTE_PLATFORM}/feeds/detail' and ('feed_id' in body or 'note_id' in body):
        projection = {**_select(body, 'state'), **_note(body)}
    else:
        return
    result['body'] = projection
    cache = result.get('cache')
    if isinstance(cache, dict):
        result['cache'] = dict(cache)
        for key in ('already_pushed', 'visited_unpushed', 'rejected'):
            if isinstance(cache.get(key), list):
                result['cache'][key] = _project_list(cache[key], lambda entry: _select(
                    entry, 'item_key item_id pushed_at_cst visited_at_cst skip_reason'))
