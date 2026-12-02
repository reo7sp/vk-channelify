import os
from unittest.mock import Mock, patch

import pytest

import app


def test_required_env_rejects_missing_value() -> None:
    with patch.dict(os.environ, {}, clear=True):
        with pytest.raises(RuntimeError, match='TEST_TOKEN is not configured'):
            app.required_env('TEST_TOKEN')


@patch('app.run_manage_worker')
@patch('app.run_repost_worker')
@patch('app.make_session_maker')
@patch('app.start_prometheus_http_server')
def test_main_starts_metrics_and_workers(
    mock_start_prometheus_http_server: Mock,
    mock_make_session_maker: Mock,
    mock_run_repost_worker: Mock,
    mock_run_manage_worker: Mock,
) -> None:
    env = {
        'TELEGRAM_TOKEN': 'telegram-token',
        'VK_TOKEN': 'vk-token',
        'DATABASE_URL': 'postgresql://database',
        'USE_WEBHOOK': '1',
        'WEBHOOK_DOMAIN': 'bot.example.com',
        'WEBHOOK_PORT': '8443',
        'REPOST_DELAY': '60',
        'VK_API_TIMEOUT_SECONDS': '45',
        'VK_WALL_PAGE_SIZE': '25',
        'TELEGRAM_API_TIMEOUT_SECONDS': '7',
        'METRICS_PORT': '9091',
    }
    session_maker = Mock()
    mock_make_session_maker.return_value = session_maker

    with (
        patch.dict(os.environ, env, clear=True),
        patch('app.configure_logging') as mock_configure_logging,
        patch('app.logger'),
    ):
        app.main()

    mock_configure_logging.assert_called_once_with(secrets=('telegram-token', 'vk-token'))
    mock_start_prometheus_http_server.assert_called_once_with(port=9091)
    mock_make_session_maker.assert_called_once_with(url='postgresql://database')
    mock_run_repost_worker.assert_called_once_with(
        iteration_delay=60,
        vk_api_timeout_seconds=45,
        vk_wall_page_size=25,
        vk_service_code='vk-token',
        telegram_api_timeout_seconds=7,
        telegram_token='telegram-token',
        db_session_maker=session_maker,
    )
    mock_run_manage_worker.assert_called_once_with(
        telegram_token='telegram-token',
        db_session_maker=session_maker,
        use_webhook=True,
        webhook_domain='bot.example.com',
        webhook_port=8443,
    )
