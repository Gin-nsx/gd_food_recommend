"""移动端 / 桌面端页面渲染与横向溢出检查（基于 Playwright + 本机 Edge/Chrome 无头模式）。

用法（先启动服务，例如 python serve.py）：
    pip install playwright          # 仅开发机需要，不会下载浏览器，复用本机 Edge
    python tests/check_responsive.py [base_url]
默认 base_url = http://127.0.0.1:5000
检查内容：
  1. 390×844（手机）与 1440×900（桌面）两档视口下，页面是否出现横向滚动条；
  2. 列出造成横向溢出的元素（选择器/宽度/右边界），方便定位；
  3. 收集控制台报错与 JS 运行时异常；
  4. 保存关键页面手机端截图到 _tmp/responsive/。
"""
import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = (sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:5000').rstrip('/')
OUT_DIR = Path(__file__).resolve().parent.parent / '_tmp' / 'responsive'
OUT_DIR.mkdir(parents=True, exist_ok=True)

PAGES = {
    'anonymous': [('login', '/login'), ('register', '/register')],
    'user': [('index', '/'), ('recommend', '/recommend'), ('food_detail', '/food/1'),
             ('user_dashboard', '/user/dashboard'), ('user_favorites', '/user/favorites'),
             ('history', '/history'), ('messages', '/messages')],
    'merchant': [('merchant_dashboard', '/merchant/dashboard'),
                 ('merchant_add_food', '/merchant/food/add')],
    'admin': [('admin_dashboard', '/admin/dashboard'), ('admin_users', '/admin/users'),
              ('admin_reports', '/admin/reports'), ('recommend_eval', '/recommend/evaluate')],
}
ACCOUNTS = {'user': ('user1', '123456'), 'merchant': ('陈记肠粉店', '123456'),
            'admin': ('admin', '123456')}

OVERFLOW_JS = r"""
() => {
  const vw = window.innerWidth;
  const doc = document.documentElement;
  const bad = [];
  for (const el of document.querySelectorAll('body *')) {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    if (r.right > vw + 1) {
      // 忽略位于可横向滚动容器内的元素
      let p = el.parentElement, scrollable = false;
      while (p) {
        const ps = getComputedStyle(p);
        if (/(auto|scroll)/.test(ps.overflowX) && p.scrollWidth > p.clientWidth + 1) { scrollable = true; break; }
        p = p.parentElement;
      }
      if (scrollable) continue;
      let sel = el.tagName.toLowerCase();
      if (el.id) sel += '#' + el.id;
      if (el.className && typeof el.className === 'string') {
        sel += '.' + el.className.trim().split(/\s+/).slice(0, 3).join('.');
      }
      bad.push({ sel, right: Math.round(r.right - vw), width: Math.round(r.width) });
    }
  }
  bad.sort((a, b) => b.right - a.right);
  return { docScroll: doc.scrollWidth, vw, overflow: Math.max(0, doc.scrollWidth - vw), items: bad.slice(0, 6) };
}
"""


def login(context, username, password):
    page = context.new_page()
    page.goto(f'{BASE}/login', wait_until='domcontentloaded')
    page.fill('input[name="username"]', username)
    page.fill('input[name="password"]', password)
    with page.expect_navigation():
        page.click('button[type="submit"]')
    page.wait_for_load_state('domcontentloaded')
    assert '/login' not in page.url, f'{username} 登录失败：{page.url}'
    page.close()


def check_viewport(browser, width, height, label, pages, screenshots=False):
    results = {}
    for role, items in pages.items():
        # 每个角色独立上下文：避免上一个角色已登录导致换号登录受影响
        ctx = browser.new_context(viewport={'width': width, 'height': height},
                                  device_scale_factor=1, is_mobile=(width < 500))
        ctx.set_default_timeout(15000)
        if role in ACCOUNTS:
            login(ctx, *ACCOUNTS[role])
        page = ctx.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(f'JS: {e}'))
        page.on('console', lambda m: errors.append(f'console: {m.text}') if m.type == 'error' else None)
        for name, path in items:
            errors.clear()
            try:
                resp = page.goto(BASE + path, wait_until='domcontentloaded')
                page.wait_for_timeout(500)
                info = page.evaluate(OVERFLOW_JS)
                status = resp.status if resp else 0
                results[name] = {'status': status, 'overflow': info['overflow'],
                                 'items': info['items'], 'errors': list(errors)}
                if screenshots and width < 500:
                    page.screenshot(path=str(OUT_DIR / f'{name}.png'), full_page=True)
            except Exception as exc:
                results[name] = {'status': 0, 'overflow': -1, 'items': [], 'errors': [str(exc)]}
        page.close()
        ctx.close()
    return results

def main():
    with sync_playwright() as p:
        # 复用本机 Edge，不额外下载浏览器
        browser = p.chromium.launch(channel='msedge', headless=True)
        mobile = check_viewport(browser, 390, 844, 'mobile', PAGES, screenshots=True)
        desktop = check_viewport(browser, 1440, 900, 'desktop', PAGES)
        browser.close()

    problems = 0
    for name in mobile:
        m, d = mobile[name], desktop[name]
        flag = ''
        if m['status'] != 200 or d['status'] != 200:
            flag += ' [HTTP]'
        if m['overflow'] > 2:
            flag += f" [mobile overflow {m['overflow']}px]"
        if d['overflow'] > 2:
            flag += f" [desktop overflow {d['overflow']}px]"
        if m['errors'] or d['errors']:
            flag += ' [JS error]'
        if flag:
            problems += 1
        print(f"{'OK  ' if not flag else 'WARN'} {name:20s} 手机: {m['status']} {m['overflow']:>4}px  "
              f"桌面: {d['status']} {d['overflow']:>4}px{flag}")
        for it in m['items'][:3]:
            print(f"       └ 手机溢出元素: {it['sel']}  超出 {it['right']}px (宽 {it['width']})")
        for e in (m['errors'] + d['errors'])[:3]:
            print(f"       └ 错误: {e[:160]}")
    (OUT_DIR / 'report.json').write_text(json.dumps({'mobile': mobile, 'desktop': desktop},
                                                      ensure_ascii=False, indent=1), encoding='utf-8')
    print(f"\n共检查 {len(mobile)} 个页面（两档视口），异常 {problems} 个；截图见 {OUT_DIR}")
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
