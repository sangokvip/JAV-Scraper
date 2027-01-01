"""刮削访问失败与正常无匹配结果分开处理。"""
from bs4 import BeautifulSoup


class ScrapeError(RuntimeError):
    pass


class RegionBlockedError(ScrapeError):
    pass


class VerificationRequiredError(ScrapeError):
    pass


class PageStructureError(ScrapeError):
    pass


def validate_page(response, platform, check_status=True):
    """即使 HTTP 200，也可能是地区封锁、登录或人机验证页面。"""
    soup = BeautifulSoup(response.text, 'lxml')
    text = soup.get_text(' ', strip=True).lower()
    url = str(getattr(response, 'url', '')).lower()
    if any(s in text for s in (
        'due to copyright restrictions', '禁止了你的網路所在國家',
        '禁止了你的网络所在国家', 'not available in your country',
    )):
        raise RegionBlockedError(f'{platform}: 地区封锁，请更换代理出口')
    title = soup.title.get_text(' ', strip=True).lower() if soup.title else ''
    if (any(s in url for s in ('driver-verify', '/users/sign_in', '/login', '/verify'))
            or soup.select_one('#challenge-form, .cf-turnstile, .g-recaptcha, input[name="captcha"]')
            or any(s in title for s in ('just a moment', 'attention required', 'verify you are human'))
            or 'cf-chl-' in response.text
            or soup.select_one('input[type="password"]')):
        raise VerificationRequiredError(f'{platform}: 需要站点验证或登录，请在浏览器完成验证')
    if check_status and response.status_code not in (200, 404):
        raise ScrapeError(f'{platform}: HTTP {response.status_code}，站点访问失败')
    return soup
