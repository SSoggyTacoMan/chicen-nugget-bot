import pytest


@pytest.fixture(autouse=True)
def _clear_slack_api_caches():
    """TTL caches in bot.slack_api are module-global; fake clients in tests all
    share the default test token, so without this a cached users.info /
    conversations_info from one test would leak into the next."""
    from bot import slack_api

    slack_api._display_cache.clear()
    slack_api._info_cache.clear()
    slack_api._scope_cache.clear()
    slack_api._app_id_cache.clear()
    slack_api._users_cache.clear()
    yield
    slack_api._display_cache.clear()
    slack_api._info_cache.clear()
    slack_api._scope_cache.clear()
    slack_api._app_id_cache.clear()
    slack_api._users_cache.clear()
