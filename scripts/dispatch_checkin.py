#!/usr/bin/env python3
"""Trigger the full AnyRouter and AgentRouter check-in workflow from a local scheduler."""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime

import requests

REPO = 'sssssssssd1552263/anyrouter-check-in'
WORKFLOW = 'checkin.yml'


def main() -> int:
	token = os.getenv('CHECKIN_DISPATCH_TOKEN', '').strip()
	if not token:
		print('[FAILED] CHECKIN_DISPATCH_TOKEN is missing', flush=True)
		return 2

	headers = {
		'Accept': 'application/vnd.github+json',
		'Authorization': f'Bearer {token}',
		'X-GitHub-Api-Version': '2022-11-28',
		'User-Agent': 'ccswitch-checkin-scheduler',
	}
	url = f'https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches'
	body = {'ref': 'main', 'inputs': {'any_only': False, 'debug': False}}

	for attempt in range(1, 4):
		now = datetime.now().astimezone().isoformat(timespec='seconds')
		try:
			response = requests.post(url, headers=headers, json=body, timeout=(10, 45))
			if response.status_code == 204:
				print(f'[{now}] [SUCCESS] Full check-in workflow dispatched (attempt {attempt})', flush=True)
				return 0
			print(f'[{now}] [FAILED] GitHub API HTTP {response.status_code} (attempt {attempt})', flush=True)
		except requests.RequestException as exc:
			print(f'[{now}] [FAILED] {type(exc).__name__} (attempt {attempt})', flush=True)
		if attempt < 3:
			time.sleep(10)
	return 1


if __name__ == '__main__':
	raise SystemExit(main())
