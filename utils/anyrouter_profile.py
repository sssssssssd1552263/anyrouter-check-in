"""AnyRouter 每日签到，通过已登录的个人资料页面操作。"""

from __future__ import annotations

import asyncio
import os.path
import re
import shutil
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from playwright.async_api import Error, Page, Response, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout

from utils.config import AccountConfig, ProviderConfig
from utils.proxy import get_playwright_proxy

ORIGIN = 'https://anyrouter.top'
PROFILE = ORIGIN + '/profile'
TRANSIENT_ERRORS = {
	'ERR_CONNECTION_CLOSED',
	'ERR_CONNECTION_RESET',
	'ERR_CONNECTION_TIMED_OUT',
	'ERR_EMPTY_RESPONSE',
	'ERR_INTERNET_DISCONNECTED',
	'ERR_NETWORK_CHANGED',
	'ERR_PROXY_CONNECTION_FAILED',
	'ERR_SOCKS_CONNECTION_FAILED',
	'ERR_TIMED_OUT',
	'ERR_TUNNEL_CONNECTION_FAILED',
}
TRANSIENT_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}
TITLE = re.compile(r'^(每日签到|Daily check[ -]?in)$', re.I)
PENDING = re.compile(r'^(立即签到|签到|签到领取|今日签到|Check[ -]?in(?: now| today)?)$', re.I)
DONE = re.compile(r'^(已签到|(?:今日|今天)已签到|(?:Already )?Checked[ -]in(?: today)?)$', re.I)
LOGIN = re.compile(r'^(登\s*录|Sign in|Log in|Login)$', re.I)
LOGIN_PATHS = ('/login', '/sign-in', '/signin', '/auth/login')
EMAIL_LOGIN = re.compile(
	r'^(?:使用)?(?:邮箱|邮箱密码|账号密码)登录$|^(?:Continue|Sign in|Log in) with (?:email|password)$', re.I
)
HUMAN = re.compile(
	r'人机验证|人机校验|验证您是真人|请完成.{0,5}验证|请输入.{0,5}验证码|双[重因素]+验证|'
	r'verify (?:that )?you are human|complete the (?:security check|captcha)|two.factor authentication|'
	r'enter (?:your |the )?(?:verification|authentication) code',
	re.I,
)


def _official(url: str) -> bool:
	parts = urlsplit(url)
	return parts.scheme == 'https' and parts.netloc.lower() in ('anyrouter.top', 'anyrouter.top:443')


def browser_error_code(exc: Error) -> str:
	"""Never log the browser's call log, URLs, or form values."""
	match = re.search(r'\bnet::(ERR_[A-Z0-9_]{1,60})\b', str(exc))
	return match[1] if match else type(exc).__name__


async def open_profile(page: Page, *, timeout_ms: int) -> Response | None:
	"""Retry one transient failure during the initial GET, before any interaction."""
	for attempt in range(2):
		try:
			response = await page.goto(PROFILE, wait_until='domcontentloaded', timeout=timeout_ms)
			if attempt == 0 and response is not None and response.status in TRANSIENT_HTTP_STATUSES:
				print(f'[WARN] 个人资料页首次返回 HTTP {response.status}，重试一次')
				await asyncio.sleep(2)
				continue
			return response
		except Error as exc:
			code = browser_error_code(exc)
			transient = isinstance(exc, PlaywrightTimeout) or code in TRANSIENT_ERRORS
			if attempt == 1 or not transient or page.is_closed():
				raise
			print(f'[WARN] 个人资料页首次连接失败（{code}），重试一次')
			await asyncio.sleep(2)


def _challenge(page: Page):
	interactive = page.locator(
		'input[autocomplete="one-time-code"], iframe[src*="recaptcha"][src*="/anchor"], '
		'iframe[src*="hcaptcha.com"][src*="checkbox"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile, '
		'iframe[title*="security challenge" i], iframe[title*="安全质询"]'
	)
	return page.get_by_text(HUMAN).or_(interactive).filter(visible=True).first


async def _page_stage(page: Page) -> str:
	"""Only report fixed labels, never the actual title, URL query, form data or page text."""
	if not _official(page.url):
		return '浏览器错误页' if page.url.startswith(('chrome-error:', 'about:')) else '站外页面'
	path = urlsplit(page.url).path.rstrip('/')
	stage = (
		'登录页'
		if path in LOGIN_PATHS
		else {'/profile': '资料页', '/dashboard': '看板', '/console': '看板'}.get(path, '其他页面')
	)
	signals = (
		('签到标题', page.get_by_text(TITLE)),
		('密码输入框', page.locator('input[type=password]')),
		('人工验证提示', _challenge(page)),
		(
			'验证组件',
			page.locator('iframe[title*="security challenge" i],iframe[title*="安全质询"],iframe[src*="captcha" i]'),
		),
		(
			'访问错误提示',
			page.get_by_text(re.compile(r'Access denied|Bad gateway|无法访问此网站|拒绝访问|服务不可用', re.I)),
		),
	)
	visible = [label for label, locator in signals if await locator.filter(visible=True).count()]
	return f'{stage}，可见{"、".join(visible) or "控件未识别"}'


def _result(account_name, success, message):
	level = 'SUCCESS' if success is True else 'FAILED' if success is False else 'UNVERIFIED'
	print(f'[{level}] {account_name}: {message}')
	return success, None, None if success is True else {'success': False, 'error': message}


async def _controls(page: Page):
	title = page.get_by_text(TITLE).filter(visible=True)
	boundary = title.locator(
		'xpath=ancestor::*[self::header or self::section or self::article or @role="region" or @data-slot="card" '
		'or @data-slot="card-header" or contains(concat(" ", @class, " "), " card ") '
		'or contains(concat(" ", @class, " "), " semi-card ")][1]'
	)
	# Dates may be buttons with the accessible name "已签到" too.
	header_button = page.locator(
		':is(button,[role="button"]):not(table *,[role="grid"] *,[role="gridcell"],[role="gridcell"] *,'
		'[data-day],[data-date],[data-history] *,[class*="calendar" i] *,[class*="history" i] *,'
		'[data-slot*="calendar" i] *,[aria-label*="历史"] *,[aria-label*="日历"] *)'
	)
	# In the compact layout the foldout title and the check-in button are siblings in a plain flex row.
	if not await boundary.count():
		parents = title.locator(
			'xpath=ancestor::*[position() <= 7 and self::div and not(@id="root") and not(@id="app")]'
		)
		button = page.get_by_role('button', name=PENDING).or_(page.get_by_role('button', name=DONE))
		other_heading = page.get_by_role('heading').filter(has_not_text=TITLE)
		boundary = parents.filter(has=button.and_(header_button), has_not=other_heading).last
	pending = boundary.get_by_role('button', name=PENDING).and_(header_button)
	done = boundary.get_by_role('button', name=DONE).and_(header_button)
	badge = title.locator('xpath=following-sibling::*[1][self::span or @data-slot="badge" or @role="status"]')
	return pending, done.or_(badge.filter(has_text=DONE, visible=True)).first


LOGIN_ERROR = re.compile(
	r'密码.{0,8}(?:错误|不正确|不对|无效)|用户名.{0,8}(?:错误|不存在|封禁|禁用)|'
	r'账号.{0,8}(?:错误|不存在|封禁|禁用|锁定|异常)|邮箱.{0,8}(?:错误|不存在|未注册|未验证|格式)|'
	r'(?:登录|验证)失败|验证码.{0,8}(?:错误|不正确|无效|过期|必填|为空)|请输入.{0,8}验证码|'
	r'人机验证|安全验证|请完成.{0,5}验证|尝试次数|操作频繁|请求频繁|稍后再试|暂时无法|'
	r'incorrect|invalid password|login failed|banned|locked|too many|verification code|captcha|disabled|not found|not exist|'
	r'legal terms|agree to|user agreement|privacy policy|同意.{0,10}(?:协议|条款)|隐私政策|'
	r'human check|human verification|turnstile|security check|wait a moment|initializ|人机|安全校验',
	re.I,
)
EMAIL_PATTERN = re.compile(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}')
TOKEN_PATTERN = re.compile(r'(?<![A-Za-z0-9])[A-Za-z0-9_+/=-]{28,}(?![A-Za-z0-9])')


def _safe_error_text(text: str) -> str:
	text = EMAIL_PATTERN.sub('<email>', text)
	text = TOKEN_PATTERN.sub('<redacted>', text)
	return re.sub(r'\s+', ' ', text).strip()[:160]


def _masked_email(email: str | None) -> str:
	if not email:
		return ''
	if '@' not in email:
		return f'{email[:2]}***'
	local, domain = email.split('@', 1)
	return f'{local[:2]}***@{domain}'


async def _visible_alerts(page: Page) -> list[str]:
	locator = page.locator(
		'[role="alert"], [data-sonner-toast], [aria-live="assertive"], [aria-live="polite"], [data-slot="form-message"]'
	).filter(visible=True)
	results: list[str] = []
	try:
		for text in await locator.all_inner_texts():
			cleaned = _safe_error_text(text)
			if cleaned and cleaned not in results:
				results.append(cleaned)
	except Error:
		return []
	return results


async def _visible_login_error(page: Page) -> str:
	for cleaned in await _visible_alerts(page):
		if LOGIN_ERROR.search(cleaned):
			return cleaned
	try:
		body = await page.locator('body').inner_text()
	except Error:
		return ''
	for line in body.splitlines():
		cleaned = _safe_error_text(line)
		if cleaned and len(cleaned) <= 200 and LOGIN_ERROR.search(cleaned):
			return cleaned
	return ''


async def _logout_session(page: Page, sid: str | None) -> None:
	"""Revoke the password-login session after check-in so repeated runs never hit AUTH_SESSION_LIMIT."""
	if page.is_closed() or not _official(page.url):
		return
	try:
		await page.evaluate(
			"""async (sid) => {
				try {
					const postLogout = (s) => fetch('/api/user/auth/logout', {
						method: 'POST',
						credentials: 'include',
						headers: s ? {'X-Auth-Session': s} : {},
					});
					let res = await postLogout(sid || '');
					if (res.status === 409) {
						const ref = await fetch('/api/user/auth/refresh', {method: 'POST', credentials: 'include'});
						const data = await ref.json().catch(() => null);
						const freshSid = data?.data?.session?.sid || '';
						if (freshSid) {
							res = await postLogout(freshSid);
						}
					}
					return res.status;
				} catch {
					return 0;
				}
			}""",
			sid or '',
		)
	except Error:
		pass


async def _login(page: Page, account: AccountConfig, timeout_ms: int) -> tuple[bool, str, str | None]:
	"""Submit one first-party password form. Interactive verification is handled by the account holder."""
	password = page.locator('input[type=password]:visible')
	if not await password.count():
		entry = page.get_by_role('button', name=EMAIL_LOGIN)
		if await entry.count() != 1:
			return False, '未找到邮箱登录入口', None
		await entry.click()
		try:
			await password.wait_for(timeout=timeout_ms)
		except PlaywrightTimeout:
			return False, '点击邮箱登录后密码框未出现', None
	if not _official(page.url) or await _challenge(page).is_visible():
		return False, '登录页状态异常或需要人工验证', None
	form = password.locator('xpath=ancestor::form[1]')
	scope = form if await form.count() else page
	identifier = scope.locator(
		'input:is([type=email],[name=username],[name=email],[name=identifier],[name=account],'
		'[autocomplete=username],[autocomplete=email],[placeholder*="邮箱"],[placeholder*="用户名"]):visible'
	)
	if not await identifier.count() and await form.count():
		identifier = form.locator('input:is([type=text],:not([type])):visible')
	submit = scope.get_by_role('button', name=LOGIN)
	if await identifier.count() != 1 or await submit.count() != 1:
		return False, '未找到唯一的邮箱输入框或登录按钮', None
	target = await submit.evaluate(
		'el => el.getAttribute("formaction") ? el.formAction : el.form?.action || location.href'
	)
	if not _official(target) or not _official(page.url):
		return False, '登录表单提交目标不是官方站点', None
	await identifier.fill(account.email)
	if not _official(page.url):
		return False, '填写邮箱后页面离开官方站点', None
	await password.fill(account.password)
	if not _official(page.url) or await _challenge(page).is_visible():
		return False, '填写密码后页面状态异常或需要人工验证', None
	consent = page.locator('#legal-consent:visible')
	if await consent.count() == 1:
		try:
			checked = await consent.is_checked()
		except Error:
			checked = (await consent.get_attribute('aria-checked')) == 'true'
		if not checked:
			await consent.click()

	login_state: dict[str, object] = {'sent': False, 'error': '', 'status': None, 'summary': '', 'sid': None}
	tasks: set[asyncio.Task] = set()

	def _is_login_api(url: str) -> bool:
		parts = urlsplit(url)
		return _official(url) and parts.path.rstrip('/') == '/api/user/login'

	def _on_request(req):
		if req.method == 'POST' and _is_login_api(req.url):
			login_state['sent'] = True

	def _on_request_failed(req):
		if req.method == 'POST' and _is_login_api(req.url):
			login_state['sent'] = True
			failure = _safe_error_text(str(req.failure or 'requestfailed'))
			login_state['error'] = f'登录请求失败（{failure}）'

	async def _inspect_response(resp: Response):
		if resp.request.method != 'POST' or not _is_login_api(resp.url):
			return
		login_state['sent'] = True
		login_state['status'] = resp.status
		ctype = (resp.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
		try:
			body = await resp.text()
		except Error:
			body = ''
		if 'json' in ctype:
			import json as _json
			try:
				data = _json.loads(body)
			except ValueError:
				login_state['error'] = f'登录接口返回无效JSON（HTTP {resp.status}）'
				return
			success = data.get('success') is True
			code = _safe_error_text(str(data.get('code') or ''))
			msg = _safe_error_text(str(data.get('message') or data.get('msg') or ''))
			payload = data.get('data')
			if isinstance(payload, dict):
				sess = payload.get('session')
				if isinstance(sess, dict) and isinstance(sess.get('sid'), str) and sess['sid']:
					login_state['sid'] = sess['sid']
			login_state['summary'] = f'HTTP {resp.status}, success={success}, code={code}, msg={msg}'
			if code == 'AUTH_SESSION_LIMIT':
				login_state['error'] = (
					'活跃登录会话已达上限（AUTH_SESSION_LIMIT），请在已登录浏览器中打开「登录会话 / Login sessions」点击「退出其他会话 / Sign out other sessions」'
				)
			elif code == 'AUTH_SESSION_ISSUANCE_LIMIT':
				login_state['error'] = '近期新建登录会话过于频繁（AUTH_SESSION_ISSUANCE_LIMIT），请等待滚动窗口过后再试'
			elif not success or resp.status >= 400:
				detail = ' / '.join(p for p in (f'HTTP {resp.status}', code, msg) if p)
				login_state['error'] = f'登录接口拒绝（{detail}）'
		else:
			waf = 'WAF验证页(acw_sc__v2)' if ('acw_sc__v2' in body or 'arg1=' in body) else f'非JSON({ctype or "unknown"}, {len(body)}B)'
			login_state['summary'] = f'HTTP {resp.status}, {waf}'
			login_state['error'] = f'登录接口异常响应（HTTP {resp.status}，{waf}）'

	def _on_response(resp: Response):
		if resp.request.method == 'POST' and _is_login_api(resp.url):
			task = asyncio.create_task(_inspect_response(resp))
			tasks.add(task)
			task.add_done_callback(tasks.discard)

	page.on('request', _on_request)
	page.on('requestfailed', _on_request_failed)
	page.on('response', _on_response)
	try:
		await submit.click()
		loop = asyncio.get_running_loop()
		start = loop.time()
		deadline = start + timeout_ms / 1000
		no_req_deadline = start + min(20.0, timeout_ms / 1000)
		while True:
			if not await password.is_visible():
				break
			error = await _visible_login_error(page)
			if error:
				return False, f'登录页提示：{error}', None
			if login_state['error']:
				await asyncio.sleep(0.5)
				if not await password.is_visible():
					break
				return False, str(login_state['error']), None
			now = loop.time()
			if not login_state['sent'] and now >= no_req_deadline:
				alerts = await _visible_alerts(page)
				extra = f'，页面提示：{" | ".join(alerts[:3])}' if alerts else ''
				return False, f'点击登录后未发出登录请求{extra}', None
			if now >= deadline:
				alerts = await _visible_alerts(page)
				parts = [f'提交后等待页面跳转超时（{timeout_ms // 1000}秒）']
				if login_state['summary']:
					parts.append(f'接口：{login_state["summary"]}')
				elif login_state['sent']:
					parts.append('接口：已发送但无响应')
				if alerts:
					parts.append(f'页面提示：{" | ".join(alerts[:3])}')
				return False, '，'.join(parts), None
			await asyncio.sleep(0.5)
	finally:
		page.remove_listener('request', _on_request)
		page.remove_listener('requestfailed', _on_request_failed)
		page.remove_listener('response', _on_response)
		if tasks:
			await asyncio.gather(*tasks, return_exceptions=True)
	sid = login_state['sid'] if isinstance(login_state['sid'], str) else None
	if not _official(page.url) or await _challenge(page).is_visible():
		return False, '登录后页面状态异常或需要人工验证', sid
	return True, '', sid


async def check_profile_page(page: Page, account: AccountConfig, account_name: str, *, timeout_ms: int = 30_000):
	page.set_default_timeout(timeout_ms)
	title = page.get_by_text(TITLE).filter(visible=True)
	challenge = _challenge(page)
	missing = '个人资料页加载失败'
	logged_in_via_password = False
	login_sid: str | None = None
	try:
		response = await open_profile(page, timeout_ms=timeout_ms)
		if response is not None and response.status >= 400:
			return _result(account_name, None, f'{missing}（HTTP {response.status}）')
		missing = '个人资料页面未显示每日签到卡片'
		password = page.locator('input[type=password]:visible')
		entry = page.get_by_role('button', name=EMAIL_LOGIN)
		await title.or_(password).or_(entry).or_(challenge).first.wait_for()
		if not _official(page.url):
			return _result(account_name, None, '个人资料页面跳转到了其他站点')
		if await challenge.is_visible():
			return _result(account_name, None, 'AnyRouter 需要人工验证')
		path = urlsplit(page.url).path.rstrip('/')
		inline_login = (
			page.locator('form, [role="dialog"]')
			.filter(has=password)
			.filter(has=page.get_by_role('button', name=LOGIN))
		)
		if path in LOGIN_PATHS or (
			path == '/profile' and not await title.is_visible() and await inline_login.count() == 1
		):
			if not account.has_login_credentials():
				return _result(account_name, False, '会话已失效，AnyRouter 要求重新登录')
			missing = '普通邮箱登录未完成，请检查账号登录页面'
			ok, login_detail, login_sid = await _login(page, account, timeout_ms)
			if not ok:
				if await challenge.is_visible():
					return _result(account_name, None, 'AnyRouter 登录需要人工验证')
				context = '，'.join(part for part in (_masked_email(account.email), await _page_stage(page), login_detail) if part)
				return _result(account_name, False, f'{missing}（{context}）')
			logged_in_via_password = True
			await page.goto(PROFILE, wait_until='domcontentloaded', timeout=timeout_ms)
		missing = '个人资料页面未显示每日签到卡片'
		await title.or_(challenge).first.wait_for()
		if await challenge.is_visible():
			return _result(account_name, None, 'AnyRouter 需要人工验证')
		if not _official(page.url) or urlsplit(page.url).path.rstrip('/') != '/profile' or await title.count() != 1:
			return _result(account_name, None, missing)

		pending, done = await _controls(page)
		missing = '每日签到卡片未提供可确认的当日状态'
		await pending.or_(done).or_(challenge).first.wait_for()
		if await challenge.is_visible():
			return _result(account_name, None, 'AnyRouter 签到需要人工验证')
		clicked = await done.count() == 0
		if clicked:
			if await pending.count() != 1 or not await pending.is_enabled():
				return _result(account_name, None, missing)
			missing = '点击签到后未能确认当日签到状态'
			await pending.click()
			try:
				await done.or_(challenge).first.wait_for(timeout=min(timeout_ms, 10_000))
			except PlaywrightTimeout:
				pass  # The request may have committed even if its in-page update was lost.
		elif await done.count() != 1 or await pending.count():
			return _result(account_name, None, missing)
		if await challenge.is_visible():
			return _result(account_name, None, 'AnyRouter 签到需要人工验证')

		missing = '刷新个人资料后未确认今日已签到'
		await page.reload(wait_until='domcontentloaded', timeout=timeout_ms)
		await title.or_(challenge).first.wait_for()
		if await challenge.is_visible():
			return _result(account_name, None, 'AnyRouter 签到需要人工验证')
		if _official(page.url) and urlsplit(page.url).path.rstrip('/') == '/profile' and await title.count() == 1:
			pending, done = await _controls(page)
			await done.or_(challenge).first.wait_for()
			if await challenge.is_visible():
				return _result(account_name, None, 'AnyRouter 签到需要人工验证')
			if await done.count() == 1 and not await pending.count():
				label = '已点击签到，刷新后确认今日已签到' if clicked else '此前已签到，刷新后已确认'
				return _result(account_name, True, label)
	except Error as exc:
		try:
			if await challenge.is_visible():
				return _result(account_name, None, 'AnyRouter 需要人工验证')
			missing += f'（{await _page_stage(page)}，{browser_error_code(exc)}）'
		except Error:
			missing += f'（浏览器页面状态不可用，{browser_error_code(exc)}）'
	finally:
		if logged_in_via_password:
			await _logout_session(page, login_sid)
	return _result(account_name, None, missing)


async def check_in_on_profile(account: AccountConfig, account_name: str, provider_config: ProviderConfig):
	if provider_config.domain.rstrip('/') != ORIGIN:
		return _result(account_name, False, '此签到页面仅适用于 anyrouter.top')
	try:
		async with async_playwright() as playwright:
			chrome = shutil.which('google-chrome')
			channel = (
				'chrome'
				if not chrome and not await asyncio.to_thread(os.path.isfile, playwright.chromium.executable_path)
				else None
			)
			browser = await playwright.chromium.launch(
				executable_path=chrome,
				channel=channel,
				proxy=get_playwright_proxy(use_proxy=provider_config.use_proxy),
			)
			try:
				context = await browser.new_context(locale='zh-CN')
				cookies = account.cookies
				if isinstance(cookies, str):
					jar = SimpleCookie()
					jar.load(cookies)
					cookies = {key: value.value for key, value in jar.items()}
				session = cookies.get('session') if isinstance(cookies, dict) else None
				if isinstance(session, str) and session:
					await context.add_cookies([{'name': 'session', 'value': session, 'url': ORIGIN}])
				elif not account.has_login_credentials():
					return _result(account_name, False, '缺少 AnyRouter 登录会话')
				page = await context.new_page()
				timeout_ms = int(os.getenv('CHECKIN_WAIT_TIMEOUT_MS', '30000'))
				return await check_profile_page(page, account, account_name, timeout_ms=timeout_ms)
			finally:
				await browser.close()
	except (CookieError, Error, OSError, ValueError) as exc:
		return _result(account_name, False, f'无法打开个人资料页面（{type(exc).__name__}）')
