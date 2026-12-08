"""Regression tests for all 4 frontend sign-in wiring fixes."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _read(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


class TestSidebarSigninBubbling:
    """Fix 1: Left sidebar Sign in button must bubble to document delegation."""

    def test_sidebar_does_not_stop_propagation(self):
        js = _read("static/map/map-init.js")
        assert "sidebarEl.addEventListener('click', (e) => e.stopPropagation())" not in js
        assert not re.search(
            r"getElementById\(['\"]sidebar-nav['\"]\)[\s\S]{0,120}stopPropagation",
            js,
        )

    def test_sidebar_is_sibling_of_main_and_contains_google_signin_button(self):
        html = _read("templates/index.html")
        nav_match = re.search(
            r'<nav\b[^>]*id="sidebar-nav"[^>]*>([\s\S]*?)</nav>',
            html,
        )
        assert nav_match is not None
        nav_body = nav_match.group(1)
        assert 'id="guest-sidebar-signin"' in nav_body
        assert 'data-action="google-signin"' in nav_body
        # #sidebar-nav closes before <div class="main" opens (DOM siblings)
        main_pos = html.index('<div class="main"')
        assert nav_match.end() < main_pos


class TestLandingLoginDeepLink:
    """Fix 2: Landing Login CTA and footer Workspace / Login open login panel via /app?login=1."""

    def test_landing_template_links_to_app_login_query(self):
        html = _read("templates/landing.html")
        assert re.search(
            r'<a\s+href="/app\?login=1"[^>]*data-track-name="login"[^>]*>Login</a>',
            html,
        )
        assert '<a href="/app?login=1">Workspace / Login</a>' in html

    def test_auth_js_opens_login_panel_and_strips_query_param(self):
        js = _read("static/auth.js")
        assert 'params.get("login") === "1"' in js
        assert 'showLoginPanel("default")' in js
        assert 'params.delete("login")' in js
        assert "window.history.replaceState" in js
        # Both !auth fallback and !user branch invoke _enterPreviewMode -> _maybeOpenLoginFromQuery
        enter_match = re.search(r"function _enterPreviewMode\(\) \{([\s\S]*?)\n\}", js)
        assert enter_match is not None
        enter_body = enter_match.group(1)
        assert "new Event('preview-ready')" in enter_body
        assert "showUserBar(null)" in enter_body
        assert "_maybeOpenLoginFromQuery()" in enter_body


class TestAuthJsRaceNullGuardAndLock:
    """Fix 3: Immediate #auth-google-btn binding, null-auth guard, double-click lock."""

    def test_auth_google_btn_bound_in_init_before_check_dev_mode(self):
        js = _read("static/auth.js")
        init_match = re.search(r"function init\(\) \{([\s\S]*?)\n\}", js)
        assert init_match is not None
        init_body = init_match.group(1)
        btn_pos = init_body.index('document.getElementById("auth-google-btn")')
        dev_pos = init_body.index("_checkDevMode().then(")
        assert btn_pos < dev_pos
        assert 'addEventListener("click", doSignIn)' in init_body

    def test_dead_auth_google_btn_bottom_removed(self):
        js = _read("static/auth.js")
        assert "auth-google-btn-bottom" not in js

    def test_init_firebase_guards_null_auth_before_on_auth_state_changed(self):
        js = _read("static/auth.js")
        fn_match = re.search(r"function _initFirebase\(\) \{([\s\S]*?)\n\}", js)
        assert fn_match is not None
        body = fn_match.group(1)
        guard_pos = body.index("if (!auth)")
        listener_pos = body.index("onAuthStateChanged(auth,")
        assert guard_pos < listener_pos
        assert "_enterPreviewMode()" in body[guard_pos:listener_pos]
        assert "_enterPreviewMode()" in body[listener_pos:]

    def test_do_signin_has_reentrancy_lock_released_in_finally(self):
        js = _read("static/auth.js")
        assert "let _signingIn = false;" in js
        fn_match = re.search(r"async function doSignIn\(\) \{([\s\S]*?)\n\}", js)
        assert fn_match is not None
        body = fn_match.group(1)
        assert "if (_signingIn) return;" in body
        assert "_signingIn = true;" in body
        assert re.search(r"finally\s*\{\s*_signingIn = false;\s*\}", body)

    def test_auth_current_user_checks_are_null_safe(self):
        js = _read("static/auth.js")
        assert "typeof auth !== 'undefined' && auth.currentUser" not in js
        assert "if (auth && auth.currentUser)" in js


class TestAppJsAuthFallbackFeedback:
    """Fix 4: Delegated sign-in buttons show warning toast if auth.js is unavailable."""

    def test_google_and_guest_signin_have_toast_fallback(self):
        js = _read("static/app.js")
        google_block = re.search(
            r"const googleBtn = event\.target\.closest\('\[data-action=\"google-signin\"\]'\);([\s\S]*?)return;",
            js,
        )
        assert google_block is not None
        assert "typeof window.toast === 'function'" in google_block.group(1)
        assert "Sign-in is still loading or unavailable. Please refresh and try again." in google_block.group(1)

        guest_block = re.search(
            r"const signin = event\.target\.closest\('\[data-action=\"guest-signin\"\]'\);([\s\S]*?)\}\);",
            js,
        )
        assert guest_block is not None
        assert "typeof window.toast === 'function'" in guest_block.group(1)
        assert "Sign-in is still loading or unavailable. Please refresh and try again." in guest_block.group(1)
