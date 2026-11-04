"""Save and restore the site's authentication storage without logging values."""

import json


def session_storage_path(saved):
    return saved.with_name(saved.stem + ".session.json")


def restore_session_storage(context, saved):
    extra = session_storage_path(saved)
    if not extra.exists():
        return
    data = json.loads(extra.read_text(encoding="utf-8"))
    if data.get("origin") != "https://www.zhipin.com" or not isinstance(data.get("storage"), dict):
        raise ValueError("Invalid site session storage")
    # Same-origin authentication restore, following Playwright's documented recipe.
    context.add_init_script("""(data => {
        if (window.location.origin !== data.origin) return;
        for (const [key, value] of Object.entries(data.storage)) {
            if (typeof value === 'string') window.sessionStorage.setItem(key, value);
        }
    })(""" + json.dumps(data, ensure_ascii=True) + ");")


def save_session(context, page, saved):
    saved.parent.mkdir(parents=True, exist_ok=True)
    context.storage_state(path=str(saved), indexed_db=True)
    data = page.evaluate("() => ({origin: location.origin, storage: Object.fromEntries(Object.entries(sessionStorage))})")
    if data.get("origin") == "https://www.zhipin.com":
        session_storage_path(saved).write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
