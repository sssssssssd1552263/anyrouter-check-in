#!/usr/bin/env python3
"""Probe the AgentRouter OAuth identity for one GitHub session without printing secrets."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils.browser import (
	_github_browser_cookies,
	_first_visible_locator,
	load_browser_login_settings,
	launch_login_context,
	prepare_browser_page,
	wait_for_waf_ready,
)
from utils.config import ProviderConfig

LOGIN_URL = 'https://agentrouter.org/login'


async def probe(github_cookie: str) -> dict:
	cookies = _github_browser_cookies(github_cookie)
	if not any(cookie['name'] == 'user_session' and cookie['value'].strip() for cookie in cookies):
		raise ValueError('GitHub user_session is missing')

	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org', use_proxy=True)
	settings = load_browser_login_settings('AgentRouter probe', provider.name, persist_profile=False)
	received = asyncio.get_running_loop().create_future()
	context = None
	try:
		async with asyncio.timeout(settings.wait_timeout_ms / 1000):
			context = await launch_login_context(settings, use_proxy=True)
			await context.add_cookies(cookies)
			page = await context.new_page()
			await prepare_browser_page(page)
			await page.goto(LOGIN_URL, wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
			await wait_for_waf_ready(page, settings.wait_timeout_ms)

			async def on_response(response):
				location = urlsplit(response.url)
				if received.done() or location.hostname != 'agentrouter.org' or location.path != '/api/oauth/github':
					return
				if response.status != 200 or 'application/json' not in response.headers.get('content-type', '').lower():
					received.set_result({'error': f'OAuth HTTP {response.status}'})
					return
				try:
					payload = await response.json()
					data = payload.get('data') if isinstance(payload, dict) else None
					if not isinstance(payload, dict) or payload.get('success') is not True or not isinstance(data, dict):
						received.set_result({'error': 'OAuth response rejected'})
						return
					received.set_result({
						'api_user': str(data.get('id')) if data.get('id') is not None else None,
						'checked_in': data.get('checked_in'),
					})
				except Exception as exc:
					received.set_result({'error': type(exc).__name__})

			context.on('response', on_response)
			button = await _first_visible_locator(page, (
				'button:has(.semi-icon-github)', 'button:has([aria-label*="github" i])',
			))
			if button is None:
				button = page.get_by_role('button', name=re.compile('github', re.I)).first
			await button.click(timeout=min(settings.wait_timeout_ms, 15_000))
			result = await received
			if result.get('api_user'):
				result['api_user'] = str(result['api_user'])
			return result
	finally:
		if context is not None:
			await context.close()


def main() -> int:
	raw = os.getenv('AGENTROUTER_PROBE_GITHUB_COOKIES', '').strip()
	if not raw:
		print('[FAILED] AgentRouter probe GitHub Cookie is missing', file=sys.stderr)
		return 1
	try:
		result = asyncio.run(probe(raw))
	except Exception as exc:
		print(f'[FAILED] AgentRouter probe failed ({type(exc).__name__})', file=sys.stderr)
		return 1
	if result.get('error'):
		print(f"[FAILED] {result['error']}", file=sys.stderr)
		return 1
	print(json.dumps(result, ensure_ascii=False, sort_keys=True))
	return 0


if __name__ == '__main__':
	raise SystemExit(main())
