import json
import os
import runpy
import sys
import textwrap
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from checkin import check_in_account
from utils.config import AccountConfig, AppConfig, ProviderConfig, load_accounts_config
from utils.newapi import execute_new_api_checkin

FAKE_TOKEN = 'nap_placeholder_for_offline_test'
CHECKIN_URL = 'https://anyrouter.top/api/user/checkin'


def _status(checked):
	return httpx.Response(200, json={'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': checked}}})


def _run_checkin(responses):
	requests = []

	def serve(request):
		requests.append(request.method)
		assert str(request.url) == CHECKIN_URL
		assert request.headers['Authorization'] == f'Bearer {FAKE_TOKEN}'
		response = responses[len(requests) - 1]
		if isinstance(response, Exception):
			raise response
		return response

	with httpx.Client(transport=httpx.MockTransport(serve)) as client:
		result = execute_new_api_checkin(client, CHECKIN_URL, {'Authorization': f'Bearer {FAKE_TOKEN}'})
	return result, requests


def test_pat_success_uses_server_award_and_one_post():
	award = httpx.Response(200, json={
		'success': True, 'data': {'checkin_date': '2026-12-29', 'quota_awarded': 12500000},
	})
	(success, message), requests = _run_checkin([_status(False), award])
	assert success is True
	assert requests == ['GET', 'POST']
	assert '2026-12-29' in message and '12500000' in message
	assert '$' not in message


def test_pat_already_checked_does_not_post():
	(success, message), requests = _run_checkin([_status(True)])
	assert success is True
	assert '已签到' in message
	assert requests == ['GET']


@pytest.mark.parametrize('status', [401, 403, 404, 429])
@pytest.mark.parametrize('stage', ['precheck', 'submit'])
def test_pat_explicit_rejection_does_not_retry_or_echo_payload(status, stage, capsys):
	denied = httpx.Response(status, json={'success': False, 'message': f'private {FAKE_TOKEN}'})
	responses = [denied] if stage == 'precheck' else [_status(False), denied]
	(success, message), requests = _run_checkin(responses)
	assert success is False
	assert str(status) in message
	assert requests == (['GET'] if stage == 'precheck' else ['GET', 'POST'])
	assert FAKE_TOKEN not in message + capsys.readouterr().out


@pytest.mark.parametrize('checked, expected', [(True, True), (False, False), (None, None)])
@pytest.mark.parametrize('failure', ['timeout', 'missing_award'])
def test_pat_uncertain_submit_reconciles_once_without_reposting(checked, expected, failure, capsys):
	response = (
		httpx.ReadTimeout(f'private {FAKE_TOKEN}')
		if failure == 'timeout'
		else httpx.Response(200, json={'success': True, 'data': {}, 'message': f'private {FAKE_TOKEN}'})
	)
	verification = _status(checked) if checked is not None else httpx.Response(503, text=f'private {FAKE_TOKEN}')
	(success, message), requests = _run_checkin([_status(False), response, verification])
	assert success is expected
	assert requests == ['GET', 'POST', 'GET']
	if checked is True:
		assert '无法确认本次提交是否发放奖励' in message
	assert FAKE_TOKEN not in message + capsys.readouterr().out


@pytest.mark.parametrize('payload', [
	{'success': True, 'data': {'enabled': True}},
	{'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': 'false'}}},
	{'success': True, 'data': {'enabled': False}},
])
def test_pat_invalid_precheck_never_submits(payload):
	(success, _), requests = _run_checkin([httpx.Response(200, json=payload)])
	assert success is False
	assert requests == ['GET']


def test_pat_turnstile_rejection_does_not_retry_or_echo_payload(capsys):
	response = httpx.Response(200, json={'success': False, 'message': f'Turnstile required {FAKE_TOKEN}'})
	(success, message), requests = _run_checkin([_status(False), response])
	assert success is False
	assert requests == ['GET', 'POST']
	assert 'Turnstile' in message
	assert FAKE_TOKEN not in message + capsys.readouterr().out


@pytest.mark.parametrize('token', [FAKE_TOKEN, 'pat_placeholder', 'other_valid_placeholder'])
def test_pat_config_accepts_token_without_cookies_or_api_user(monkeypatch, token):
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'provider': 'anyrouter', 'token': token}]))
	accounts = load_accounts_config()
	assert accounts is not None and len(accounts) == 1
	assert accounts[0].token == token
	assert accounts[0].has_access_token()
	assert accounts[0].api_user is None
	assert accounts[0].cookies is None


@pytest.mark.parametrize('token', ['', '  ', 7, {}, [], None, 'nap_test\nextra', 'nap_test\rextra'])
def test_pat_config_rejects_invalid_token_without_logging_it(monkeypatch, token, capsys):
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'provider': 'anyrouter', 'token': token}]))
	assert load_accounts_config() is None
	assert 'nap_test' not in capsys.readouterr().out


@pytest.mark.parametrize('token', [None, FAKE_TOKEN])
async def test_official_anyrouter_routes_only_token_accounts_to_pat(monkeypatch, token):
	account = AccountConfig(cookies={'session': 'old-placeholder'}, provider='anyrouter', name='Any test', token=token)
	provider = ProviderConfig(name='anyrouter', domain='https://anyrouter.top/')
	pat = AsyncMock(return_value=(True, None, None))
	profile = AsyncMock(return_value=(True, None, None))
	monkeypatch.setattr('checkin.check_in_with_anyrouter_token', pat)
	monkeypatch.setattr('checkin.check_in_on_profile', profile)
	assert await check_in_account(account, 0, AppConfig(providers={'anyrouter': provider})) == (True, None, None)
	chosen, other = (pat, profile) if token else (profile, pat)
	chosen.assert_awaited_once_with(account, 'Any test', provider)
	other.assert_not_awaited()


@pytest.mark.parametrize('provider_name', ['anyrouter', 'agentrouter'])
async def test_nonofficial_anyrouter_and_agentrouter_keep_existing_routes(monkeypatch, provider_name):
	account = AccountConfig(cookies={'session': 'old-placeholder'}, api_user='42', provider=provider_name, token=FAKE_TOKEN)
	provider = ProviderConfig(name=provider_name, domain='https://provider.test')
	pat = AsyncMock()
	profile = AsyncMock()
	prepare = AsyncMock(return_value={'session': 'old-placeholder'})
	run = Mock(return_value=(True, None, None))
	monkeypatch.setattr('checkin.check_in_with_anyrouter_token', pat)
	monkeypatch.setattr('checkin.check_in_on_profile', profile)
	monkeypatch.setattr('checkin.prepare_cookies', prepare)
	monkeypatch.setattr('checkin.run_check_in_requests', run)
	monkeypatch.setenv('AGENTROUTER_GITHUB_COOKIES', '{}')
	monkeypatch.delenv('AGENTROUTER_GITHUB_COOKIES_42', raising=False)
	assert await check_in_account(account, 0, AppConfig(providers={provider_name: provider})) == (True, None, None)
	pat.assert_not_awaited()
	profile.assert_not_awaited()
	run.assert_called_once()


def _run_workflow_account_setup(monkeypatch, extra, any_only=False):
	workflow = (PROJECT_ROOT / '.github/workflows/checkin.yml').read_text(encoding='utf-8')
	assert 'ANYROUTER_EXTRA_ACCOUNTS: ${{ secrets.ANYROUTER_EXTRA_ACCOUNTS }}' in workflow
	script = workflow.split("<<'PY'\n", 1)[1].split('\n        PY', 1)[0]
	original = [
		{'name': 'Any-old', 'provider': 'anyrouter', 'email': 'placeholder', 'password': 'placeholder'},
		{'name': 'Agent-old', 'provider': 'agentrouter', 'api_user': '41', 'cookies': {'session': 'placeholder'}},
	]
	agent_extra = {'name': 'Agent-extra', 'provider': 'agentrouter', 'api_user': '42', 'cookies': {'session': 'placeholder'}}
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps(original))
	monkeypatch.setenv('ANYROUTER_EXTRA_ACCOUNTS', json.dumps(extra))
	monkeypatch.setenv('AGENTROUTER_EXTRA_ACCOUNTS', json.dumps([agent_extra]))
	monkeypatch.setenv('AGENTROUTER_GITHUB_COOKIES', '{}')
	monkeypatch.setenv('AGENTROUTER_GITHUB_COOKIES_EXTRA', '{}')
	monkeypatch.setenv('ANY_ONLY', 'true' if any_only else 'false')
	calls = []
	monkeypatch.setattr(runpy, 'run_path', lambda *args, **kwargs: calls.append(json.loads(os.environ['ANYROUTER_ACCOUNTS'])))
	exec(compile(textwrap.dedent(script), '<workflow-account-setup>', 'exec'), {})
	assert len(calls) == 1
	return calls[0]


@pytest.mark.parametrize('as_list', [False, True])
@pytest.mark.parametrize('any_only', [False, True])
def test_workflow_any_extra_keeps_existing_any_and_agent_accounts(monkeypatch, as_list, any_only):
	new = {'name': 'Any-new', 'token': FAKE_TOKEN}
	accounts = _run_workflow_account_setup(monkeypatch, [new] if as_list else new, any_only)
	by_name = {account['name']: account for account in accounts}
	expected_names = {'Any-old', 'Any-new'} if any_only else {'Any-old', 'Any-new', 'Agent-old', 'Agent-extra'}
	assert set(by_name) == expected_names
	assert by_name['Any-new']['token'] == FAKE_TOKEN
	assert by_name['Any-old']['email'] == 'placeholder'


@pytest.mark.parametrize('extra', [
	{'name': 'wrong-provider', 'provider': 'agentrouter', 'token': FAKE_TOKEN},
	'not-an-object',
	[42],
])
def test_workflow_any_extra_rejects_other_providers_and_invalid_shapes(monkeypatch, extra):
	with pytest.raises(ValueError):
		_run_workflow_account_setup(monkeypatch, extra)
