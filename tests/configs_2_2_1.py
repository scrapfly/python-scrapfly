"""Dicts `to_dict()` of version 2.2.1 wrote."""
from requests.structures import CaseInsensitiveDict

COOKIES = {
    'url': 'https://web-scraping.dev/products', 'retry': True, 'method': 'GET', 'country': None, 'render_js': False,
    'cache': False, 'cache_clear': False, 'ssl': False, 'dns': False, 'asp': False, 'debug': False,
    'raise_on_upstream_error': True, 'cache_ttl': None, 'proxy_pool': None, 'session': None, 'tags': [], 'format':
    None, 'format_options': None, 'extraction_template': None, 'extraction_ephemeral_template': None,
    'extraction_prompt': None, 'extraction_model': None, 'correlation_id': None, 'cookies':
    CaseInsensitiveDict({'a': 'b', 'c': 'd'}), 'body': None, 'data': None, 'headers': CaseInsensitiveDict({'cookie':
    'a=b; c=d'}), 'js': None, 'rendering_wait': None, 'wait_for_selector': None, 'session_sticky_proxy': None,
    'screenshots': None, 'screenshot_flags': None, 'webhook': None, 'timeout': None, 'js_scenario': None, 'extract':
    None, 'lang': None, 'os': None, 'auto_scroll': None, 'cost_budget': None, 'browser_brand': None
}

COOKIES_BESIDE_HEADER = {
    'url': 'https://web-scraping.dev/products', 'retry': True, 'method': 'GET', 'country': None, 'render_js': False,
    'cache': False, 'cache_clear': False, 'ssl': False, 'dns': False, 'asp': False, 'debug': False,
    'raise_on_upstream_error': True, 'cache_ttl': None, 'proxy_pool': None, 'session': None, 'tags': [], 'format':
    None, 'format_options': None, 'extraction_template': None, 'extraction_ephemeral_template': None,
    'extraction_prompt': None, 'extraction_model': None, 'correlation_id': None, 'cookies':
    CaseInsensitiveDict({'a': 'b'}), 'body': None, 'data': None, 'headers': CaseInsensitiveDict({'cookie':
    'x=y;a=b'}), 'js': None, 'rendering_wait': None, 'wait_for_selector': None, 'session_sticky_proxy': None,
    'screenshots': None, 'screenshot_flags': None, 'webhook': None, 'timeout': None, 'js_scenario': None, 'extract':
    None, 'lang': None, 'os': None, 'auto_scroll': None, 'cost_budget': None, 'browser_brand': None
}

COOKIES_RESTORED_TWICE = {
    'url': 'https://web-scraping.dev/products', 'retry': True, 'method': 'GET', 'country': None, 'render_js': False,
    'cache': False, 'cache_clear': False, 'ssl': False, 'dns': False, 'asp': False, 'debug': False,
    'raise_on_upstream_error': True, 'cache_ttl': None, 'proxy_pool': None, 'session': None, 'tags': [], 'format':
    None, 'format_options': None, 'extraction_template': None, 'extraction_ephemeral_template': None,
    'extraction_prompt': None, 'extraction_model': None, 'correlation_id': None, 'cookies':
    CaseInsensitiveDict({'a': 'b', 'c': 'd'}), 'body': None, 'data': None, 'headers': CaseInsensitiveDict({'cookie':
    'a=b; c=d;a=b; c=d;a=b; c=d'}), 'js': None, 'rendering_wait': None, 'wait_for_selector': None,
    'session_sticky_proxy': None, 'screenshots': None, 'screenshot_flags': None, 'webhook': None, 'timeout': None,
    'js_scenario': None, 'extract': None, 'lang': None, 'os': None, 'auto_scroll': None, 'cost_budget': None,
    'browser_brand': None
}

PARTIAL = {
    'url': 'https://web-scraping.dev/products', 'retry': False, 'method': 'GET', 'country': None, 'render_js': True,
    'cache': False, 'cache_clear': False, 'ssl': False, 'dns': False, 'asp': False, 'debug': False,
    'raise_on_upstream_error': True, 'cache_ttl': None, 'proxy_pool': None, 'session': None, 'tags': [], 'format':
    None, 'format_options': None, 'extraction_template': None, 'extraction_ephemeral_template': None,
    'extraction_prompt': None, 'extraction_model': None, 'correlation_id': None, 'cookies': CaseInsensitiveDict({}),
    'body': None, 'data': None, 'headers': CaseInsensitiveDict({}), 'js': None, 'rendering_wait': None,
    'wait_for_selector': None, 'session_sticky_proxy': None, 'screenshots': [], 'screenshot_flags': None, 'webhook':
    None, 'timeout': None, 'js_scenario': None, 'extract': None, 'lang': None, 'os': None, 'auto_scroll': None,
    'cost_budget': None, 'browser_brand': None
}
