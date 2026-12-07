"""One-time login: open the GT form in the persistent Chrome profile.

Run `python login.py`, sign in with your Nasher Miles Google account in the
window that opens, and wait until the script reports success. The session is
stored in output/browser_profile and reused by `python main.py` afterwards.
"""

from __future__ import annotations

import sys

from automation import form_filler as ff


def main() -> int:
    ff.LOGIN_WAIT_SECONDS = 600
    browser = ff._open_browser()
    tab = ff._acquire_tab(browser)
    print(f"Profile: {ff.PROFILE_DIR}")
    print("Opening the GT Sales Order Form. Sign in if asked (up to 10 minutes)...")
    try:
        ff._wait_for_form(tab)
    except ff.FormFillError as exc:
        print(f"Login not completed: {exc}")
        browser.quit()
        return 1
    print("Success: the form loaded and the session is saved for future runs.")
    browser.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
