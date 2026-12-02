import os

import structlog
from prometheus_client import start_http_server as start_prometheus_http_server

from vk_channelify import run_manage_worker, run_repost_worker
from vk_channelify.logging_utils import configure_logging
from vk_channelify.models import make_session_maker

logger = structlog.get_logger(__name__)


def required_env(name: str) -> str:
    value = os.getenv(name)
    if value is None:
        raise RuntimeError(f'{name} is not configured')
    return value


def main() -> None:
    telegram_token = required_env('TELEGRAM_TOKEN')
    vk_token = required_env('VK_TOKEN')
    db_url = required_env('DATABASE_URL')
    use_webhook = bool(int(os.getenv('USE_WEBHOOK', '0')))
    webhook_domain = os.getenv('WEBHOOK_DOMAIN', '127.0.0.1')
    webhook_port = int(os.getenv('WEBHOOK_PORT', os.getenv('PORT', 80)))
    vk_thread_delay = int(os.getenv('REPOST_DELAY', 15 * 60))  # 15 minutes
    vk_api_timeout_seconds = int(os.getenv('VK_API_TIMEOUT_SECONDS', 30))
    vk_wall_page_size = int(os.getenv('VK_WALL_PAGE_SIZE', 10))
    telegram_api_timeout_seconds = int(os.getenv('TELEGRAM_API_TIMEOUT_SECONDS', 5))
    metrics_port = int(os.getenv('METRICS_PORT', 9090))

    configure_logging(secrets=(telegram_token, vk_token))

    try:
        start_prometheus_http_server(port=metrics_port)
        logger.info('Metrics server started', port=metrics_port)
    except Exception:
        logger.warning('Failed to start metrics server', port=metrics_port, exc_info=True)

    db_session_maker = make_session_maker(url=db_url)
    run_repost_worker(
        iteration_delay=vk_thread_delay,
        vk_api_timeout_seconds=vk_api_timeout_seconds,
        vk_wall_page_size=vk_wall_page_size,
        vk_service_code=vk_token,
        telegram_api_timeout_seconds=telegram_api_timeout_seconds,
        telegram_token=telegram_token,
        db_session_maker=db_session_maker,
    )
    run_manage_worker(
        telegram_token=telegram_token,
        db_session_maker=db_session_maker,
        use_webhook=use_webhook,
        webhook_domain=webhook_domain,
        webhook_port=webhook_port,
    )


if __name__ == '__main__':
    main()
